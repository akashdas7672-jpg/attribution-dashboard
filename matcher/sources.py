"""Provider seams for the matcher core — thumbnails, embeddings, hook signals.

THE INTERFACE SEAM (read this before wiring the matcher to live data)
---------------------------------------------------------------------
The matcher core (matcher/core.py) is pure pipeline logic; everything that
touches media or a model goes through the three small interfaces below. Item 3
ships exactly ONE implementation of each, all backed by the recon-pilot
fixtures under tests/fixtures/pilot/ — the matcher is validated end-to-end
against real FounderHQ media without any platform API.

* ThumbnailSource — yields local image paths for a candidate post's thumbnail(s).
  The production source for main-handle IG candidates is INTENTIONALLY ABSENT:
  retrieving published-post media is a deferred platform-API decision. When that
  decision lands, implement `thumbnails_for` (fetch -> cache to disk -> return
  paths) and nothing in core.py changes.
* EmbeddingProvider — image -> vector for the cosine layer. The fixture provider
  replays the pilot's multimodalembedding@001 (1408-dim) cache; the LIVE provider
  (VertexRestEmbeddingProvider) calls the SAME model over raw REST :predict —
  deliberately: the 2026-06-24 deadline is the old vertexai SDK module's, not the
  model's (@001 retires 2027-04-01), and the designated successor
  gemini-embedding-2-preview REGRESSED on the pilot (5/9 vs 7/9, losing the
  reel/crop recoveries — see docs/REPILOT-EMBEDDING2.md). Re-evaluate the
  successor at GA, with task instructions, well before April 2027.
* HookSignalProvider — per-candidate "does this candidate show the orphan's
  creative/hook" signal. The fixture provider replays the pilot's Gemini
  adjudication (recorded in ground_truth.json); a live provider would be the
  Gemini OCR/transcript layer sized in the recon.
"""
from __future__ import annotations

import json
import os
from abc import ABC, abstractmethod
from pathlib import Path
from typing import Dict, Optional, Sequence, Tuple

import numpy as np


class ThumbnailSource(ABC):
    """Resolves a candidate id to zero or more local thumbnail image paths."""

    @abstractmethod
    def thumbnails_for(self, candidate_id: str) -> Tuple[Path, ...]:
        """Local image paths for the candidate; empty tuple when unavailable."""


class EmbeddingProvider(ABC):
    """Resolves an image path to an embedding vector (None when unavailable)."""

    @abstractmethod
    def embed(self, path: Path) -> Optional[np.ndarray]:
        """Embedding vector for the image, or None if no vector can be produced."""


class HookSignalProvider(ABC):
    """Per-candidate hook/creative hit signal for one orphan."""

    @abstractmethod
    def hits(self, orphan_id: str, candidate_ids: Sequence[str]) -> Dict[str, bool]:
        """candidate_id -> hit for the candidates this provider has a signal on.
        Candidates absent from the mapping have no signal (evidence stays None)."""


class FixtureThumbnailSource(ThumbnailSource):
    """Pilot-fixture thumbnails: candidate id -> tests/fixtures/pilot/img/<id>.jpg."""

    def __init__(self, image_dir: Path):
        self._dir = Path(image_dir)

    def thumbnails_for(self, candidate_id: str) -> Tuple[Path, ...]:
        p = self._dir / f"{candidate_id}.jpg"
        return (p,) if p.is_file() else ()


class NpzEmbeddingProvider(EmbeddingProvider):
    """Pilot embedding cache: vectors keyed by image filename stem in emb.npz."""

    def __init__(self, npz_path: Path):
        self._vectors: Dict[str, np.ndarray] = {}
        with np.load(npz_path) as z:
            for key in z.files:
                self._vectors[key] = z[key]

    def embed(self, path: Path) -> Optional[np.ndarray]:
        return self._vectors.get(Path(path).stem)


class VertexRestEmbeddingProvider(EmbeddingProvider):
    """Live multimodalembedding@001 over raw Vertex REST :predict (no vertexai SDK).

    Verified 2026-06-10: the REST vector is IDENTICAL to the pilot's SDK-era cache
    (cosine 1.000000), so the recorded baseline numbers carry over exactly. Auth is
    the existing service-account key (GOOGLE_APPLICATION_CREDENTIALS, falling back
    to the local drive-credentials.json). Same graceful contract as everything
    else in the matcher: embed() returns None on ANY failure — missing creds,
    missing libs, HTTP errors — so the cosine layer silently has no signal rather
    than crashing a match run. Vectors are memoized per path (live matching scores
    the same thumbnails against many orphans).
    """

    MODEL_URL = ("https://us-central1-aiplatform.googleapis.com/v1/projects/{project}/"
                 "locations/us-central1/publishers/google/models/multimodalembedding@001:predict")
    DIMENSION = 1408  # must match the pilot space (tests/fixtures/pilot/emb.npz)

    def __init__(self, project: str = "founderhq-attribution",
                 credentials_path: Optional[str] = None, timeout: int = 60):
        self._url = self.MODEL_URL.format(project=project)
        self._credentials_path = credentials_path
        self._timeout = timeout
        self._creds = None
        self._cache: Dict[str, Optional[np.ndarray]] = {}

    def _token(self) -> Optional[str]:
        try:
            if self._creds is None:
                from google.oauth2 import service_account  # optional dep, lazy

                path = (self._credentials_path
                        or os.environ.get("GOOGLE_APPLICATION_CREDENTIALS")
                        or "drive-credentials.json")
                self._creds = service_account.Credentials.from_service_account_file(
                    path, scopes=["https://www.googleapis.com/auth/cloud-platform"])
            if not self._creds.valid:
                from google.auth.transport.requests import Request

                self._creds.refresh(Request())
            return self._creds.token
        except Exception:  # noqa: BLE001 — no creds/libs => provider has no signal
            return None

    def embed(self, path: Path) -> Optional[np.ndarray]:
        key = str(path)
        if key in self._cache:
            return self._cache[key]
        vector: Optional[np.ndarray] = None
        token = self._token()
        if token is not None:
            try:
                import base64

                import requests

                payload = {
                    "instances": [{"image": {
                        "bytesBase64Encoded": base64.b64encode(Path(path).read_bytes()).decode()}}],
                    "parameters": {"dimension": self.DIMENSION},
                }
                resp = requests.post(self._url, json=payload, timeout=self._timeout,
                                     headers={"Authorization": f"Bearer {token}"})
                if resp.status_code == 200:
                    values = (resp.json().get("predictions") or [{}])[0].get("imageEmbedding")
                    if values:
                        vector = np.array(values, dtype=np.float64)
            except Exception:  # noqa: BLE001 — network/parse failure => no signal
                vector = None
        self._cache[key] = vector
        return vector


class RecordedHookSignals(HookSignalProvider):
    """Replays the pilot's Gemini adjudication from ground_truth.json.

    For each recorded query the pilot adjudicated a small shortlist; the pick
    maps to True, the rest of the shortlist to False, everything else to no
    signal. Unknown orphan ids have no signal at all.
    """

    def __init__(self, ground_truth_path: Path):
        gt = json.loads(Path(ground_truth_path).read_text())
        self._by_query: Dict[str, Dict[str, bool]] = {}
        for q in gt.get("queries", []):
            pick = q.get("gemini_pick")
            shortlist = q.get("gemini_shortlist") or []
            if shortlist:
                self._by_query[q["query"]] = {c: (c == pick) for c in shortlist}

    def hits(self, orphan_id: str, candidate_ids: Sequence[str]) -> Dict[str, bool]:
        recorded = self._by_query.get(orphan_id, {})
        return {c: recorded[c] for c in candidate_ids if c in recorded}

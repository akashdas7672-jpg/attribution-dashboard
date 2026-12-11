"""GeminiVisionAdjudicator — the L3 hook signal for the ABSTAIN RESIDUE.

Built 2026-06-10 after the live pilot (docs/PILOT-LIVE.md) showed the caption
TEXT ranker contributes nothing on the post-pHash residue (captions there are
generic CTAs). This provider adjudicates with PIXELS instead: the orphan's
representative image against a small candidate shortlist, gemini-2.5-flash over
raw Vertex REST :generateContent (no vertexai SDK), temperature 0, thinking off,
strict JSON.

Scope discipline (why this is residue-only, enforced by the CALLER):
  * The shortlist the caller passes is the embedding layer's top-K — so this
    signal is NOT independent of L2 and must NEVER be an acceptance tier by
    itself. It renders as corroborating evidence; the agreement gate (emb top-1
    == vision pick) yields at most a medium-confidence proposal for the review
    queue. Suggest-never-auto-write stands.
  * Candidates are deterministically SHUFFLED per orphan before being shown, so
    the model cannot learn "index 0 is the embedding favourite" (the fixture
    pilot's truth-at-index-0 artifact, inverted).

Same graceful contract as every provider: {} on any failure (no signal, the
gate simply cannot fire). Replies are disk-cached by a key that covers the
orphan, the shortlist, and the prompt build — re-runs are free and offline.
Measured on the labeled abstain residue BEFORE rendering as evidence; see
docs/PILOT-LIVE.md for the recorded precision.
"""
from __future__ import annotations

import base64
import hashlib
import json
import random
import sys
from pathlib import Path
from typing import Dict, Optional, Sequence

from matcher.sources import HookSignalProvider, ThumbnailSource, VertexRestEmbeddingProvider

MODEL_URL = ("https://us-central1-aiplatform.googleapis.com/v1/projects/{project}/"
             "locations/us-central1/publishers/google/models/gemini-2.5-flash:generateContent")

PROMPT_HEADER = (
    "You are matching a production asset to the Instagram post it became.\n"
    "The first image is the QUERY (the team's source asset: a designed cover, "
    "still, or video frame). Each numbered image after it is one CANDIDATE "
    "post's thumbnail.\n\n"
    "Pick the candidate that shows the SAME creative — same artwork, same shot, "
    "or an obvious crop/re-render of it. Similar style, same person, or the "
    "same text theme is NOT enough; these are all posts from one creator and "
    "look alike by design. Only pick if the imagery itself matches.\n\n"
    "Return STRICT JSON only:\n"
    '{"pick": <candidate number, or -1 if none truly matches>, '
    '"confidence": "high|med|low", "reason": "one short line"}'
)


class GeminiVisionAdjudicator(HookSignalProvider):
    def __init__(self, orphan_images: Dict[str, Path], thumbnails: ThumbnailSource,
                 cache_path: Path, project: str = "founderhq-attribution", timeout: int = 120):
        self._orphan_images = orphan_images          # orphan_id -> representative image path
        self._thumbnails = thumbnails                # cached source; offline at adjudication time
        self._cache_path = Path(cache_path)
        self._cache: Dict[str, dict] = {}
        if self._cache_path.is_file():
            try:
                self._cache = json.loads(self._cache_path.read_text())
            except (OSError, json.JSONDecodeError):
                self._cache = {}
        self._url = MODEL_URL.format(project=project)
        self._timeout = timeout
        self._auth = VertexRestEmbeddingProvider(project=project)  # reused for its SA token path
        self.last_reply: Dict[str, dict] = {}  # orphan_id -> full parsed reply (confidence, reason)

    # ---------------- HookSignalProvider ----------------
    def hits(self, orphan_id: str, candidate_ids: Sequence[str]) -> Dict[str, bool]:
        """Adjudicate the given shortlist. The caller passes the embedding top-K
        for one abstained orphan — NOT the full window."""
        orphan_img = self._orphan_images.get(orphan_id)
        if not orphan_img or not Path(orphan_img).is_file() or not candidate_ids:
            return {}
        shown = []  # (candidate_id, thumb_path) in the shuffled, shown order
        for cid in self._shuffled(orphan_id, candidate_ids):
            thumbs = self._thumbnails.thumbnails_for(cid)
            if thumbs:
                shown.append((cid, thumbs[0]))
        if not shown:
            return {}
        parsed = self._adjudicate(orphan_id, Path(orphan_img), shown)
        if parsed is None:
            return {}
        self.last_reply[orphan_id] = parsed
        pick = parsed.get("pick")
        picked_id = shown[pick - 1][0] if isinstance(pick, int) and 1 <= pick <= len(shown) else None
        # pick == -1 (or junk): an explicit "none" -> every shown candidate is False.
        return {cid: (cid == picked_id) for cid, _ in shown}

    # ---------------- internals ----------------
    @staticmethod
    def _shuffled(orphan_id: str, candidate_ids: Sequence[str]) -> list:
        ids = sorted(candidate_ids)
        random.Random(hashlib.sha1(orphan_id.encode()).hexdigest()).shuffle(ids)
        return ids

    def _key(self, orphan_id: str, shown_ids: Sequence[str]) -> str:
        raw = orphan_id + "||" + ",".join(shown_ids) + "||" + PROMPT_HEADER
        return hashlib.sha1(raw.encode()).hexdigest()

    def _adjudicate(self, orphan_id: str, orphan_img: Path, shown) -> Optional[dict]:
        key = self._key(orphan_id, [cid for cid, _ in shown])
        if key in self._cache:
            return self._cache[key]
        token = self._auth._token()  # noqa: SLF001 — same SA auth path as the embedding layer
        if token is None:
            return None
        try:
            parts = [{"text": PROMPT_HEADER}, {"text": "QUERY image:"},
                     _image_part(orphan_img)]
            for i, (_cid, thumb) in enumerate(shown, 1):
                parts.append({"text": f"CANDIDATE {i}:"})
                parts.append(_image_part(thumb))
            payload = {
                "contents": [{"role": "user", "parts": parts}],
                "generationConfig": {"temperature": 0, "maxOutputTokens": 512,
                                     "responseMimeType": "application/json",
                                     "thinkingConfig": {"thinkingBudget": 0}},
            }
            import requests  # noqa: PLC0415

            resp = requests.post(self._url, json=payload, timeout=self._timeout,
                                 headers={"Authorization": f"Bearer {token}"})
            if resp.status_code != 200:
                print(f"[vision] HTTP {resp.status_code}: {resp.text[:120]}", file=sys.stderr)
                return None
            text = "".join(p.get("text", "") for p in
                           (resp.json().get("candidates") or [{}])[0]
                           .get("content", {}).get("parts", []))
            parsed = json.loads(text)
        except Exception as exc:  # noqa: BLE001 — no signal beats a crashed run
            print(f"[vision] {exc!r}", file=sys.stderr)
            return None
        self._cache[key] = parsed
        try:
            self._cache_path.parent.mkdir(parents=True, exist_ok=True)
            self._cache_path.write_text(json.dumps(self._cache, indent=1))
        except OSError:
            pass  # cache write failure must not lose the reply
        return parsed


def _image_part(path: Path) -> dict:
    return {"inlineData": {"mimeType": "image/jpeg",
                           "data": base64.b64encode(Path(path).read_bytes()).decode()}}

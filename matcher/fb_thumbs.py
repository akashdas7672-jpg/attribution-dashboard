"""FBGraphThumbnailSource — live candidate thumbnails from the Facebook Graph API.

The Facebook analogue of matcher/thumbs.py's GraphThumbnailSource. `candidate_id`
IS the FB native id (`{page_id}_{post_id}` — `posts.native_post_id` from Sprout);
callers map posts to ids. The FB-direct media path was proven fetchable in
web/analyze.py (per-page token mint -> Graph attachments); this wires the same
retrieval into the matcher's candidate-thumbnail seam.

Field strategy — the visual layer wants the cover FRAME, never the MP4:
  video / reel    -> attachments[0].media.image.src (the cover)
  single photo    -> attachments[0].media.image.src
  multi-photo     -> subattachments[].media.image.src (per tile)

CRITICAL — id guard: FB native ids are `{digits}_{digits}`. The IG source guards
with `str.isdigit()` (igmed ids are pure numeric); reusing that here would reject
EVERY FB candidate. This source guards on the underscore instead.

FB Page reads need a PAGE token, not the system-user token: a page token is minted
per `{page_id}` (the native-id prefix) from META_SYSTEM_USER_TOKEN and cached
in-process. CDN srcs are signed/expiring — never stored; bytes cache to
`<cache_dir>/<native_id>/<nn>.jpg` and serve from disk forever after (a cache hit
makes zero HTTP calls). Ids PROVEN media-less (an empty 200 with no image, or a
permanent 4xx like a reel's code-10) are remembered in an in-process negative-cache
so they are skipped on later calls within a run instead of being re-fetched per
orphan; transient failures are NOT remembered, so a real thumbnail is never
suppressed. Same graceful contract as every provider: any failure -> () (the
candidate is simply unscoreable), never an exception.
"""
from __future__ import annotations

import os
import threading
import time
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import requests

from matcher.sources import ThumbnailSource

GRAPH_BASE = "https://graph.facebook.com/v23.0"
# Cover image + album tiles; never the mp4 (media.source). Mirrors the field set
# web/analyze.py uses for FB media retrieval.
ATTACH_FIELDS = "attachments{media_type,media,subattachments{media,media_type}}"


class FBGraphThumbnailSource(ThumbnailSource):
    def __init__(self, cache_dir: Path, token: Optional[str] = None, timeout=(5, 30),
                 max_retries: int = 2):
        # timeout is a (connect, read) tuple — fast-fail a connect stall (5s) while allowing
        # a slow read (30s); paired with retry-then-skip in _get/_fetch_bytes so a single bad
        # candidate can never hang the hydrate (the hardened-probe contract).
        self._cache_dir = Path(cache_dir)
        self._token = token if token is not None else os.environ.get("META_SYSTEM_USER_TOKEN")
        self._timeout = timeout
        self._max_retries = max_retries
        self._page_tokens: Dict[str, str] = {}  # page_id -> Page token (in-process cache)
        self._empty: set = set()  # native ids PROVEN media-less (empty 200 / 4xx) -> skip re-fetch
        # The deck's parallel performer-image fetch (web/deck_images.resolve_post_images) can call
        # thumbnails_for concurrently for several posts of the SAME page — serialize the page-token
        # mint so they don't each re-mint it (one Graph call, not N). Uncontended for the single-
        # threaded matcher ingest, so ~0 overhead there.
        self._token_lock = threading.Lock()

    # ---------------- public seam ----------------
    def thumbnails_for(self, candidate_id: str) -> Tuple[Path, ...]:
        """Local cached thumbnail paths for one FB native id; () when unavailable.

        Guard is UNDERSCORE-aware ({page_id}_{post_id}) — NOT isdigit(), which the IG
        source uses and which would reject every FB candidate."""
        cid = str(candidate_id or "")
        if "_" not in cid:
            return ()  # not an FB native id ({page_id}_{post_id})
        cached = self._cached(cid)
        if cached:
            return cached
        if cid in self._empty:
            return ()  # proven media-less earlier this run -> skip the redundant FB re-fetch
        if not self._token:
            return ()
        try:
            paths, media_less = self._hydrate(cid)
        except Exception:  # noqa: BLE001 — a failed candidate is unscoreable, not fatal
            return ()  # transient/unexpected -> do NOT negative-cache (never suppress a real thumb)
        if media_less and not paths:
            self._empty.add(cid)  # only PROVEN-empty ids (empty 200 / permanent 4xx)
        return paths

    # ---------------- internals ----------------
    def _cached(self, native_id: str) -> Tuple[Path, ...]:
        d = self._cache_dir / native_id
        return tuple(sorted(d.glob("*.jpg"))) if d.is_dir() else ()

    def _page_token(self, page_id: str) -> Optional[str]:
        """Mint (+cache) a Page token from the system-user token — FB Page reads need
        a page token. None on any failure (the candidate is simply unscoreable).

        The whole check-mint-store is ONE critical section so concurrent fetches for posts of the
        same page mint the token once, not once-per-thread (the mint is one-time + cached, so this
        only serializes cold mints; the heavy attachment/image fetches in _hydrate run after this
        returns, outside the lock, and stay parallel)."""
        with self._token_lock:
            cached = self._page_tokens.get(page_id)
            if cached:
                return cached
            _status, body = self._get(f"/{page_id}", {"fields": "access_token",
                                                      "access_token": self._token})
            token = (body or {}).get("access_token")
            if token:
                self._page_tokens[page_id] = token
            return token

    def _get(self, path: str, params: dict) -> Tuple[Optional[int], Optional[dict]]:
        """(status, body): (200, json) on success; (4xx, None) on a permanent error
        (no retries burned); (None, None) on a transient/exhausted failure. The status
        lets the caller tell a PROVEN-empty id (negative-cacheable) from a transient one."""
        for attempt in range(self._max_retries + 1):
            try:
                resp = requests.get(f"{GRAPH_BASE}{path}", params=params, timeout=self._timeout)
                if resp.status_code == 200:
                    return 200, resp.json()
                if resp.status_code in (400, 403, 404):
                    return resp.status_code, None  # permanent for this id — don't burn retries
            except requests.RequestException:
                pass
            if attempt < self._max_retries:
                time.sleep(2 * (attempt + 1))
        return None, None  # transient / exhausted

    def _fetch_bytes(self, url: str) -> Optional[bytes]:
        for attempt in range(self._max_retries + 1):
            try:
                resp = requests.get(url, timeout=self._timeout)
                if resp.status_code == 200 and resp.content:
                    return resp.content
            except requests.RequestException:
                pass
            if attempt < self._max_retries:
                time.sleep(2 * (attempt + 1))
        return None

    @staticmethod
    def _image_urls(envelope: dict) -> List[str]:
        """Cover/tile image srcs from an FB attachments envelope — mirrors the
        extraction in web/analyze.py's _facebook_media_parts (cover for video/photo,
        per-tile for albums)."""
        atts = (envelope.get("attachments") or {}).get("data") or []
        if not atts:
            return []
        a = atts[0]
        subs = (a.get("subattachments") or {}).get("data") or []
        if len(subs) > 1:  # multi-photo album -> per-tile covers
            return [s for s in
                    (((x.get("media") or {}).get("image") or {}).get("src") for x in subs) if s]
        src = ((a.get("media") or {}).get("image") or {}).get("src")  # video cover / single photo
        return [src] if src else []

    def _hydrate(self, native_id: str) -> Tuple[Tuple[Path, ...], bool]:
        """Returns (paths, media_less). media_less=True ONLY when the id is PROVEN to have
        no fetchable media — an empty 200 (no image in the envelope) or a permanent 4xx
        (e.g. a reel's code-10 on the attachments edge). Transient failures (page-token
        miss, timeout/5xx, CDN byte-fetch miss) return media_less=False so the id is retried
        rather than negative-cached — never suppress a thumbnail that might appear next time."""
        page_token = self._page_token(native_id.split("_")[0])
        if not page_token:
            return (), False  # page-level (possibly transient) — not proven media-less
        status, envelope = self._get(f"/{native_id}", {"fields": ATTACH_FIELDS, "access_token": page_token})
        if envelope is None:
            return (), status in (400, 403, 404)  # permanent 4xx -> proven unfetchable
        urls = self._image_urls(envelope)
        if not urls:
            return (), True  # empty 200 -> proven media-less (the 290 text posts)
        out_dir = self._cache_dir / native_id
        out_dir.mkdir(parents=True, exist_ok=True)
        written = []
        for i, url in enumerate(urls):
            blob = self._fetch_bytes(url)
            if blob:
                p = out_dir / f"{i:02d}.jpg"
                p.write_bytes(blob)
                written.append(p)
        if not written:  # urls existed but bytes unfetchable: drop dir, treat as TRANSIENT (CDN)
            try:
                out_dir.rmdir()
            except OSError:
                pass
            return (), False
        return tuple(written), False

"""GraphThumbnailSource — live candidate thumbnails from the Instagram Graph API.

THE seam implementation that was intentionally absent until 2026-06-10 (recon
proved kliper's system-user token sees the @founderhq IG business account and that
igmed media ids — our `posts.native_post_id` from Sprout — resolve thumbnails
directly). candidate_id IS the IG media id; callers map posts to ids.

Field strategy per media_type (verified live in the recon):
  VIDEO / REEL      -> thumbnail_url (reliable; media_url can be omitted on
                       copyrighted-audio reels and is megabytes of mp4 anyway)
  IMAGE             -> media_url (the image itself)
  CAROUSEL_ALBUM    -> /children: per tile, thumbnail_url (video tiles) or
                       media_url (image tiles)

CDN URLs are signed and expiring — NEVER stored. Bytes are cached to
`<cache_dir>/<media_id>/<nn>.jpg` once and served from disk forever after; a
cache hit makes zero HTTP calls. Misses (deleted media, permission gaps) are
not negative-cached — they return () and may retry next run.

Rate awareness: Meta's x-business-use-case-usage call_count is a PERCENTAGE of
the rolling window. The source records the max seen (`last_usage_pct`) and
sleeps `throttle_sleep` seconds whenever it crosses `throttle_at` — a politeness
brake for bulk hydration; bulk callers should also dedupe ids and chunk runs.

Same graceful contract as every provider: any failure -> () (the candidate is
simply unscoreable), never an exception. Token: META_SYSTEM_USER_TOKEN env
(local .env today; a Railway var only when hosted matching lands). Scope note:
nothing here is handle-specific — the @founderhq-only scope is enforced by which
ids the caller feeds (stage-2 harness: main-handle candidate windows only).
"""
from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path
from typing import Optional, Tuple

import requests

from matcher.sources import ThumbnailSource

GRAPH_BASE = "https://graph.facebook.com/v23.0"
MEDIA_FIELDS = "media_type,media_url,thumbnail_url,permalink"
CHILD_FIELDS = "media_type,media_url,thumbnail_url"


class GraphThumbnailSource(ThumbnailSource):
    def __init__(self, cache_dir: Path, token: Optional[str] = None, timeout: int = 30,
                 max_retries: int = 2, throttle_at: float = 80.0, throttle_sleep: float = 30.0):
        self._cache_dir = Path(cache_dir)
        self._token = token if token is not None else os.environ.get("META_SYSTEM_USER_TOKEN")
        self._timeout = timeout
        self._max_retries = max_retries
        self._throttle_at = throttle_at
        self._throttle_sleep = throttle_sleep
        self.last_usage_pct: float = 0.0

    # ---------------- public seam ----------------
    def thumbnails_for(self, candidate_id: str) -> Tuple[Path, ...]:
        """Local cached thumbnail paths for one IG media id; () when unavailable."""
        if not candidate_id or not str(candidate_id).isdigit():
            return ()  # igmed ids are numeric; anything else isn't ours
        cached = self._cached(candidate_id)
        if cached:
            return cached
        if not self._token:
            return ()
        try:
            return self._hydrate(str(candidate_id))
        except Exception:  # noqa: BLE001 — a failed candidate is unscoreable, not fatal
            return ()

    # ---------------- internals ----------------
    def _cached(self, media_id: str) -> Tuple[Path, ...]:
        d = self._cache_dir / str(media_id)
        return tuple(sorted(d.glob("*.jpg"))) if d.is_dir() else ()

    def _note_usage(self, resp) -> None:
        raw = resp.headers.get("x-business-use-case-usage") or resp.headers.get("x-app-usage")
        if not raw:
            return
        try:
            data = json.loads(raw)
            counts = [e.get("call_count", 0) for v in data.values() for e in v] \
                if isinstance(data, dict) and all(isinstance(v, list) for v in data.values()) \
                else [data.get("call_count", 0)]
            self.last_usage_pct = max([self.last_usage_pct] + [float(c) for c in counts])
            if self.last_usage_pct >= self._throttle_at:
                print(f"[thumbs] usage {self.last_usage_pct:.0f}% >= {self._throttle_at:.0f}% — "
                      f"sleeping {self._throttle_sleep:.0f}s", file=sys.stderr)
                time.sleep(self._throttle_sleep)
                self.last_usage_pct = 0.0
        except Exception:  # noqa: BLE001 — usage parsing must never break hydration
            pass

    def _get(self, path: str, params: dict):
        params = dict(params)
        params["access_token"] = self._token
        last = None
        for attempt in range(self._max_retries + 1):
            try:
                resp = requests.get(f"{GRAPH_BASE}{path}", params=params, timeout=self._timeout)
                self._note_usage(resp)
                if resp.status_code == 200:
                    return resp.json()
                last = f"HTTP {resp.status_code}: {resp.text[:120]}"
                if resp.status_code in (400, 403, 404):
                    break  # permanent for this id — don't burn retries
            except requests.RequestException as exc:
                last = repr(exc)[:120]
            if attempt < self._max_retries:
                time.sleep(2 * (attempt + 1))
        print(f"[thumbs] giving up on {path}: {last}", file=sys.stderr)
        return None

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
    def _pick_url(node: dict) -> Optional[str]:
        if (node.get("media_type") or "").upper() == "VIDEO":
            return node.get("thumbnail_url") or node.get("media_url")
        return node.get("media_url") or node.get("thumbnail_url")

    def _hydrate(self, media_id: str) -> Tuple[Path, ...]:
        meta = self._get(f"/{media_id}", {"fields": MEDIA_FIELDS})
        if not meta:
            return ()
        if (meta.get("media_type") or "").upper() == "CAROUSEL_ALBUM":
            kids = self._get(f"/{media_id}/children", {"fields": CHILD_FIELDS})
            nodes = (kids or {}).get("data") or []
            # The album cover (media_url on the album node) still matters if
            # children are unreadable; fall back to it.
            if not nodes:
                nodes = [meta]
        else:
            nodes = [meta]
        urls = [u for u in (self._pick_url(n) for n in nodes) if u]
        if not urls:
            return ()
        out_dir = self._cache_dir / media_id
        out_dir.mkdir(parents=True, exist_ok=True)
        written = []
        for i, url in enumerate(urls):
            blob = self._fetch_bytes(url)
            if blob:
                p = out_dir / f"{i:02d}.jpg"
                p.write_bytes(blob)
                written.append(p)
        if not written:  # nothing fetched: drop the empty dir so it's not a fake cache hit
            try:
                out_dir.rmdir()
            except OSError:
                pass
        return tuple(written)

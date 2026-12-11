"""Tests for FBGraphThumbnailSource (matcher/fb_thumbs.py) — offline, mocked HTTP.

Covers the per-page token mint, the FB attachment -> cover/tile extraction (video
cover, single photo, multi-photo album), byte caching keyed by native id (cache hit
= zero HTTP), and — the load-bearing one — the UNDERSCORE id guard: FB ids are
`{digits}_{digits}`, so the IG source's isdigit() guard would reject every FB
candidate; this source must accept them and reject bare/empty ids.

Run: ./.venv/bin/python tests/matcher/test_fb_thumbs.py
"""
from __future__ import annotations

import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

import requests as real_requests  # noqa: E402

from matcher import fb_thumbs  # noqa: E402

NATIVE = "55999999003_1499999999999034"   # {page_id}_{post_id}
PAGE = "55999999003"


class FakeResponse:
    def __init__(self, status_code=200, payload=None, content=b"", headers=None):
        self.status_code = status_code
        self._payload = payload or {}
        self.content = content
        self.headers = headers or {}
        self.text = str(payload)

    def json(self):
        return self._payload


def run_with(routes, fn, fail_first=0):
    """Patch requests.get with an ORDERED {url-substring: FakeResponse} router.

    Order matters: the native-id frag ({page}_{post}) must precede the page-id frag
    ({page}) because the page id is a prefix of the native id — first match wins."""
    calls = {"n": 0, "urls": []}

    def fake_get(url, params=None, timeout=None):
        calls["n"] += 1
        calls["urls"].append(url)
        if calls["n"] <= fail_first:
            return FakeResponse(500, {"error": "flaky"})
        for frag, resp in routes.items():
            if frag in url:
                return resp
        return FakeResponse(404, {"error": "no route"})

    orig = real_requests.get
    real_requests.get = fake_get
    fb_thumbs.requests.get = fake_get  # fb_thumbs imported requests at module load
    try:
        return fn(), calls
    finally:
        real_requests.get = orig
        fb_thumbs.requests.get = orig


def _src(tmp, **kw):
    return fb_thumbs.FBGraphThumbnailSource(Path(tmp) / "cache", token="su-token",
                                            max_retries=1, **kw)


def _video_routes(cover_bytes=b"FBCOVER"):
    # Native frag FIRST (it contains the page frag as a prefix), then page mint, then cdn.
    return {
        f"/{NATIVE}": FakeResponse(200, {"attachments": {"data": [
            {"media_type": "video", "media": {"image": {"src": "https://cdn/cover.jpg"},
                                              "source": "https://cdn/reel.mp4"}}]}}),
        f"/{PAGE}": FakeResponse(200, {"access_token": "PAGE-TOK"}),
        "cdn/cover.jpg": FakeResponse(200, content=cover_bytes),
    }


def test_underscore_guard_accepts_fb_ids_rejects_bare():
    tmp = tempfile.mkdtemp(prefix="fbthumbs_")
    src = _src(tmp)
    paths, calls = run_with(_video_routes(), lambda: src.thumbnails_for(NATIVE))
    assert len(paths) == 1 and paths[0].read_bytes() == b"FBCOVER", paths
    assert not any("reel.mp4" in u for u in calls["urls"]), "must fetch the cover, not the mp4"
    # Bare numeric (what IG's isdigit() would ACCEPT) and empty -> () via the underscore guard,
    # with ZERO HTTP (rejected before any call).
    bare, bcalls = run_with(_video_routes(), lambda: src.thumbnails_for("1499999999999034"))
    assert bare == () and bcalls["n"] == 0, (bare, bcalls)
    assert src.thumbnails_for("") == ()
    print("  ok: underscore guard accepts {page}_{post}, rejects bare-numeric/empty (no HTTP)")


def test_video_cover_cached_repeat_zero_http():
    tmp = tempfile.mkdtemp(prefix="fbthumbs_")
    src = _src(tmp)
    paths, _ = run_with(_video_routes(), lambda: src.thumbnails_for(NATIVE))
    assert len(paths) == 1
    paths2, calls2 = run_with({}, lambda: src.thumbnails_for(NATIVE))
    assert paths2 == paths and calls2["n"] == 0, "cache hit must make zero HTTP calls"
    print("  ok: video cover cached, repeat = zero HTTP")


def test_single_photo_uses_media_image_src():
    tmp = tempfile.mkdtemp(prefix="fbthumbs_")
    src = _src(tmp)
    routes = {
        f"/{NATIVE}": FakeResponse(200, {"attachments": {"data": [
            {"media_type": "photo", "media": {"image": {"src": "https://cdn/photo.jpg"}}}]}}),
        f"/{PAGE}": FakeResponse(200, {"access_token": "PAGE-TOK"}),
        "cdn/photo.jpg": FakeResponse(200, content=b"PHOTO"),
    }
    paths, _ = run_with(routes, lambda: src.thumbnails_for(NATIVE))
    assert len(paths) == 1 and paths[0].read_bytes() == b"PHOTO"
    print("  ok: single photo -> media.image.src")


def test_album_fetches_subattachment_tiles():
    tmp = tempfile.mkdtemp(prefix="fbthumbs_")
    src = _src(tmp)
    routes = {
        f"/{NATIVE}": FakeResponse(200, {"attachments": {"data": [{
            "media_type": "album",
            "media": {"image": {"src": "https://cdn/cover.jpg"}},
            "subattachments": {"data": [
                {"media": {"image": {"src": "https://cdn/t1.jpg"}}},
                {"media": {"image": {"src": "https://cdn/t2.jpg"}}},
            ]}}]}}),
        f"/{PAGE}": FakeResponse(200, {"access_token": "PAGE-TOK"}),
        "cdn/t1.jpg": FakeResponse(200, content=b"TILE1"),
        "cdn/t2.jpg": FakeResponse(200, content=b"TILE2"),
    }
    paths, _ = run_with(routes, lambda: src.thumbnails_for(NATIVE))
    assert [p.read_bytes() for p in paths] == [b"TILE1", b"TILE2"], paths
    print("  ok: multi-photo album -> per-tile subattachment covers")


def test_graceful_contract():
    tmp = tempfile.mkdtemp(prefix="fbthumbs_")
    no_token = fb_thumbs.FBGraphThumbnailSource(Path(tmp) / "c", token="")
    assert no_token.thumbnails_for(NATIVE) == ()
    # page-token mint fails -> () (never raises), and no media/cdn calls
    src = _src(tmp)
    out, _ = run_with({f"/{PAGE}": FakeResponse(400, {"error": "no page role"})},
                      lambda: src.thumbnails_for(NATIVE))
    assert out == ()
    # text/link-only post (no image src in the attachment) -> ()
    src2 = _src(tmp)
    out2, _ = run_with({f"/{NATIVE}": FakeResponse(200, {"attachments": {"data": [
                            {"media_type": "link", "media": {}}]}}),
                        f"/{PAGE}": FakeResponse(200, {"access_token": "PAGE-TOK"})},
                       lambda: src2.thumbnails_for(NATIVE))
    assert out2 == ()
    print("  ok: no token / page-mint failure / no-image post -> () (never raises)")


def test_negative_cache_empty_200_repeat_zero_http():
    # A mobile_status_update returns 200 with NO attachments (the 290 text posts). First
    # call proves it media-less; the SAME id again must short-circuit with ZERO HTTP
    # (no per-orphan re-fetch) — the whole point of the negative-cache.
    tmp = tempfile.mkdtemp(prefix="fbthumbs_")
    src = _src(tmp)
    routes = {f"/{NATIVE}": FakeResponse(200, {"id": NATIVE}),          # 200, no attachments
              f"/{PAGE}": FakeResponse(200, {"access_token": "PAGE-TOK"})}
    out1, calls1 = run_with(routes, lambda: src.thumbnails_for(NATIVE))
    assert out1 == () and calls1["n"] >= 1, (out1, calls1)
    out2, calls2 = run_with({}, lambda: src.thumbnails_for(NATIVE))     # no routes available
    assert out2 == () and calls2["n"] == 0, (out2, calls2)
    print("  ok: empty-200 media-less id negative-cached -> repeat = zero HTTP")


def test_negative_cache_permanent_4xx_repeat_zero_http():
    # A reel's attachments edge returns 400 code-10 (the 5 reels). Permanent for this id,
    # so it must be negative-cached too — repeat = zero HTTP.
    tmp = tempfile.mkdtemp(prefix="fbthumbs_")
    src = _src(tmp)
    routes = {f"/{NATIVE}": FakeResponse(400, {"error": {"code": 10, "message": "denied"}}),
              f"/{PAGE}": FakeResponse(200, {"access_token": "PAGE-TOK"})}
    out1, calls1 = run_with(routes, lambda: src.thumbnails_for(NATIVE))
    assert out1 == () and calls1["n"] >= 1, (out1, calls1)
    out2, calls2 = run_with({}, lambda: src.thumbnails_for(NATIVE))
    assert out2 == () and calls2["n"] == 0, (out2, calls2)
    print("  ok: permanent 4xx (reel code-10) negative-cached -> repeat = zero HTTP")


def test_transient_media_failure_not_cached_real_thumb_survives():
    # SAFETY: a transient 5xx on the media GET must NOT be negative-cached, so when the
    # media later succeeds the real cover is still fetched — never suppress a real thumbnail.
    tmp = tempfile.mkdtemp(prefix="fbthumbs_")
    src = _src(tmp)
    transient = {f"/{NATIVE}": FakeResponse(500, {"error": "flaky"}),   # 5xx (retries exhausted)
                 f"/{PAGE}": FakeResponse(200, {"access_token": "PAGE-TOK"})}
    out1, _ = run_with(transient, lambda: src.thumbnails_for(NATIVE))
    assert out1 == (), out1
    out2, _ = run_with(_video_routes(), lambda: src.thumbnails_for(NATIVE))  # media now available
    assert len(out2) == 1 and out2[0].read_bytes() == b"FBCOVER", out2
    print("  ok: transient media 5xx NOT cached -> real thumbnail still fetched on retry")


def test_concurrent_same_page_mints_token_once():
    # The deck's parallel performer-image fetch can call thumbnails_for concurrently for several
    # posts of the SAME page. The _token_lock must mint that page token ONCE, not once-per-thread
    # (without it this races to N redundant Graph mints). A sleep widens the race window so a
    # missing lock would double-mint deterministically.
    import threading
    import time
    tmp = tempfile.mkdtemp(prefix="fbthumbs_")
    src = _src(tmp)
    page = "777000"
    n1, n2 = f"{page}_111", f"{page}_222"
    mint = {"n": 0}
    clock = threading.Lock()

    def fake_get(url, params=None, timeout=None):
        p = params or {}
        if url.endswith(f"/{page}") and p.get("fields") == "access_token":
            with clock:
                mint["n"] += 1
            time.sleep(0.1)   # hold the would-be critical section open
            return FakeResponse(200, {"access_token": "PAGE-TOK"})
        if url.endswith(f"/{n1}") or url.endswith(f"/{n2}"):
            return FakeResponse(200, {"attachments": {"data": [
                {"media_type": "video", "media": {"image": {"src": "https://cdn/c.jpg"}}}]}})
        if "cdn/c.jpg" in url:
            return FakeResponse(200, content=b"COVER")
        return FakeResponse(404, {"error": "no route"})

    orig = real_requests.get
    real_requests.get = fake_get
    fb_thumbs.requests.get = fake_get
    try:
        out: dict = {}

        def fetch(nid):
            out[nid] = src.thumbnails_for(nid)

        threads = [threading.Thread(target=fetch, args=(n,)) for n in (n1, n2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
    finally:
        real_requests.get = orig
        fb_thumbs.requests.get = orig
    assert mint["n"] == 1, f"the page token must be minted ONCE under concurrency, got {mint['n']}"
    assert out[n1] and out[n2], f"both posts still resolve a cover: {out}"
    print("  ok: concurrent same-page fetches mint the page token once (the _token_lock dedupes)")


def main() -> int:
    tests = [
        test_underscore_guard_accepts_fb_ids_rejects_bare,
        test_video_cover_cached_repeat_zero_http,
        test_single_photo_uses_media_image_src,
        test_album_fetches_subattachment_tiles,
        test_graceful_contract,
        test_negative_cache_empty_200_repeat_zero_http,
        test_negative_cache_permanent_4xx_repeat_zero_http,
        test_transient_media_failure_not_cached_real_thumb_survives,
        test_concurrent_same_page_mints_token_once,
    ]
    failed = 0
    for fn in tests:
        try:
            fn()
        except AssertionError as exc:
            failed += 1
            print(f"  FAIL: {fn.__name__}: {exc}")
        except Exception as exc:  # noqa: BLE001
            failed += 1
            print(f"  ERROR: {fn.__name__}: {type(exc).__name__}: {exc}")
    print("\n" + "=" * 52)
    print("ALL PASSED" if not failed else f"{failed} TEST(S) FAILED")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())

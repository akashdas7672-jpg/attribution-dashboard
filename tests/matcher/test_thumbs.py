"""Tests for GraphThumbnailSource (matcher/thumbs.py) — offline, mocked HTTP.

Covers the per-media_type field strategy (VIDEO -> thumbnail_url, IMAGE ->
media_url, CAROUSEL_ALBUM -> children), byte caching keyed by media id (cache
hit = zero HTTP), retry-then-skip, and the never-raise/() contract.

Run: ./.venv/bin/python tests/matcher/test_thumbs.py
"""
from __future__ import annotations

import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

import requests as real_requests  # noqa: E402

from matcher import thumbs  # noqa: E402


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
    """Patch requests.get with a {url-substring: FakeResponse} router."""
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
    # thumbs.py imported requests at module load — patch its reference too.
    thumbs.requests.get = fake_get
    try:
        return fn(), calls
    finally:
        real_requests.get = orig
        thumbs.requests.get = orig


def _src(tmp, **kw):
    return thumbs.GraphThumbnailSource(Path(tmp) / "cache", token="test-token",
                                       max_retries=1, **kw)


def test_video_uses_thumbnail_url_and_caches():
    tmp = tempfile.mkdtemp(prefix="thumbs_")
    src = _src(tmp)
    routes = {
        "/13999999999999015": FakeResponse(200, {"media_type": "VIDEO", "media_url": "https://cdn/video.mp4",
                                                  "thumbnail_url": "https://cdn/thumb.jpg"}),
        "cdn/thumb.jpg": FakeResponse(200, content=b"JPEGBYTES-THUMB"),
    }
    paths, calls = run_with(routes, lambda: src.thumbnails_for("13999999999999015"))
    assert len(paths) == 1 and paths[0].read_bytes() == b"JPEGBYTES-THUMB", paths
    assert not any("video.mp4" in u for u in calls["urls"]), "must fetch the thumbnail, not the mp4"
    # Cache hit: zero HTTP.
    paths2, calls2 = run_with({}, lambda: src.thumbnails_for("13999999999999015"))
    assert paths2 == paths and calls2["n"] == 0
    print("  ok: VIDEO -> thumbnail_url, bytes cached, repeat = zero HTTP")


def test_image_uses_media_url():
    tmp = tempfile.mkdtemp(prefix="thumbs_")
    src = _src(tmp)
    routes = {
        "/111": FakeResponse(200, {"media_type": "IMAGE", "media_url": "https://cdn/img.jpg"}),
        "cdn/img.jpg": FakeResponse(200, content=b"IMGBYTES"),
    }
    paths, _ = run_with(routes, lambda: src.thumbnails_for("111"))
    assert len(paths) == 1 and paths[0].read_bytes() == b"IMGBYTES"
    print("  ok: IMAGE -> media_url")


def test_carousel_fetches_children_tiles():
    tmp = tempfile.mkdtemp(prefix="thumbs_")
    src = _src(tmp)
    routes = {
        "/222/children": FakeResponse(200, {"data": [
            {"media_type": "IMAGE", "media_url": "https://cdn/t1.jpg"},
            {"media_type": "VIDEO", "thumbnail_url": "https://cdn/t2.jpg"},
        ]}),
        "/222": FakeResponse(200, {"media_type": "CAROUSEL_ALBUM", "media_url": "https://cdn/cover.jpg"}),
        "cdn/t1.jpg": FakeResponse(200, content=b"TILE1"),
        "cdn/t2.jpg": FakeResponse(200, content=b"TILE2"),
    }
    paths, _ = run_with(routes, lambda: src.thumbnails_for("222"))
    assert [p.read_bytes() for p in paths] == [b"TILE1", b"TILE2"], paths
    print("  ok: CAROUSEL_ALBUM -> children tiles (image media_url + video thumbnail_url)")


def test_retry_then_recover_and_permanent_errors():
    tmp = tempfile.mkdtemp(prefix="thumbs_")
    src = _src(tmp)
    routes = {
        "/333": FakeResponse(200, {"media_type": "IMAGE", "media_url": "https://cdn/x.jpg"}),
        "cdn/x.jpg": FakeResponse(200, content=b"X"),
    }
    paths, calls = run_with(routes, lambda: src.thumbnails_for("333"), fail_first=1)
    assert len(paths) == 1, "one 500 then success must recover"
    # Permanent 404: no thumbnails, and no retry burn (single meta call).
    src2 = _src(tmp)
    paths2, calls2 = run_with({"/444": FakeResponse(404, {"error": "gone"})},
                              lambda: src2.thumbnails_for("444"))
    assert paths2 == () and calls2["n"] == 1, (paths2, calls2)
    print("  ok: transient 500 retried; permanent 404 gives () without retry burn")


def test_graceful_contract():
    tmp = tempfile.mkdtemp(prefix="thumbs_")
    no_token = thumbs.GraphThumbnailSource(Path(tmp) / "c", token="")
    assert no_token.thumbnails_for("555") == ()
    src = _src(tmp)
    assert src.thumbnails_for("not-numeric") == ()
    assert src.thumbnails_for("") == ()
    print("  ok: no token / non-igmed ids -> () (never raises)")


def main() -> int:
    tests = [
        test_video_uses_thumbnail_url_and_caches, test_image_uses_media_url,
        test_carousel_fetches_children_tiles, test_retry_then_recover_and_permanent_errors,
        test_graceful_contract,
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

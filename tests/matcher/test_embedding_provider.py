"""Tests for VertexRestEmbeddingProvider (matcher/sources.py) — offline.

requests.post and the token are monkeypatched: asserts the exact REST request
shape (@001 :predict, dimension 1408, base64 image payload), the memoization,
and the never-raise contract (HTTP error / no creds -> None). No network.

Run: ./.venv/bin/python tests/matcher/test_embedding_provider.py
"""
from __future__ import annotations

import base64
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

import numpy as np  # noqa: E402

from matcher import sources  # noqa: E402

IMG = Path(tempfile.mkdtemp(prefix="embprov_")) / "tile.jpg"
IMG.write_bytes(b"\xff\xd8\xff\xe0fakejpegbytes")


class FakeResponse:
    def __init__(self, status_code, payload):
        self.status_code = status_code
        self._payload = payload

    def json(self):
        return self._payload


def test_request_shape_and_vector():
    import requests as real_requests

    captured = {}

    def fake_post(url, json=None, timeout=None, headers=None):
        captured.update(url=url, body=json, headers=headers)
        return FakeResponse(200, {"predictions": [{"imageEmbedding": [0.1, 0.2, 0.3]}]})

    orig = real_requests.post
    real_requests.post = fake_post
    try:
        p = sources.VertexRestEmbeddingProvider(project="test-project")
        p._token = lambda: "fake-token"
        v = p.embed(IMG)
    finally:
        real_requests.post = orig
    assert isinstance(v, np.ndarray) and v.dtype == np.float64 and list(v) == [0.1, 0.2, 0.3]
    assert "multimodalembedding@001:predict" in captured["url"], captured["url"]
    assert "projects/test-project/locations/us-central1" in captured["url"]
    assert captured["headers"]["Authorization"] == "Bearer fake-token"
    inst = captured["body"]["instances"][0]
    assert inst["image"]["bytesBase64Encoded"] == base64.b64encode(IMG.read_bytes()).decode()
    assert captured["body"]["parameters"] == {"dimension": 1408}
    print("  ok: REST shape (@001 :predict, dim 1408, b64 image) and float64 vector")


def test_memoizes_per_path():
    import requests as real_requests

    count = {"n": 0}

    def fake_post(url, json=None, timeout=None, headers=None):
        count["n"] += 1
        return FakeResponse(200, {"predictions": [{"imageEmbedding": [1.0]}]})

    orig = real_requests.post
    real_requests.post = fake_post
    try:
        p = sources.VertexRestEmbeddingProvider()
        p._token = lambda: "t"
        a, b = p.embed(IMG), p.embed(IMG)
    finally:
        real_requests.post = orig
    assert count["n"] == 1 and a is b is not None
    print("  ok: vectors memoized per path (one HTTP call for repeat embeds)")


def test_never_raises():
    import requests as real_requests

    def fake_post(url, json=None, timeout=None, headers=None):
        return FakeResponse(403, {"error": "denied"})

    orig = real_requests.post
    real_requests.post = fake_post
    try:
        p = sources.VertexRestEmbeddingProvider()
        p._token = lambda: "t"
        assert p.embed(IMG) is None  # HTTP error -> no signal
        p2 = sources.VertexRestEmbeddingProvider(credentials_path="/nonexistent/sa.json")
        assert p2.embed(IMG) is None  # no creds -> no signal
        assert p2.embed(Path("/nonexistent/img.jpg")) is None  # cached None, still no raise
    finally:
        real_requests.post = orig
    print("  ok: never-raise contract — errors and missing creds return None")


def main() -> int:
    failed = 0
    for fn in (test_request_shape_and_vector, test_memoizes_per_path, test_never_raises):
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

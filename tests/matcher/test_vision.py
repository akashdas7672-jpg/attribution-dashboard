"""Tests for GeminiVisionAdjudicator (matcher/vision.py) — offline, mocked HTTP.

Covers the request shape (gemini-2.5-flash :generateContent, temperature 0,
thinking off, JSON mime, one inline image per shown candidate + the query),
the deterministic shuffle + pick mapping, the explicit-none (-1) reply, the
disk cache (repeat = zero HTTP), and the never-raise/{} contract.

Run: ./.venv/bin/python tests/matcher/test_vision.py
"""
from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

from matcher import vision  # noqa: E402
from matcher.sources import ThumbnailSource  # noqa: E402


class TileSource(ThumbnailSource):
    def __init__(self, tiles):
        self._tiles = tiles  # candidate_id -> Path

    def thumbnails_for(self, candidate_id):
        p = self._tiles.get(candidate_id)
        return (p,) if p else ()


def _setup(tmp, reply, token="tok"):
    """An adjudicator over 3 fake candidates with a scripted Gemini reply."""
    tmp = Path(tmp)
    orphan = tmp / "orphan.jpg"
    orphan.write_bytes(b"ORPHANJPEG")
    tiles = {}
    for cid in ("111", "222", "333"):
        p = tmp / f"{cid}.jpg"
        p.write_bytes(f"TILE{cid}".encode())
        tiles[cid] = p
    adj = vision.GeminiVisionAdjudicator({"orphanA": orphan}, TileSource(tiles),
                                         cache_path=tmp / "cache.json")
    adj._auth._token = lambda: token  # bypass SA auth in tests
    calls = {"n": 0, "payloads": []}

    class FakeResp:
        status_code = 200

        @staticmethod
        def json():
            return {"candidates": [{"content": {"parts": [{"text": json.dumps(reply)}]}}]}

    import requests as real_requests

    def fake_post(url, json=None, timeout=None, headers=None):  # noqa: A002
        calls["n"] += 1
        calls["payloads"].append((url, json, headers))
        return FakeResp()

    real_requests.post = fake_post
    return adj, calls


def test_request_shape_and_pick_mapping():
    tmp = tempfile.mkdtemp(prefix="vision_")
    adj, calls = _setup(tmp, {"pick": 2, "confidence": "high", "reason": "same cover"})
    hits = adj.hits("orphanA", ["111", "222", "333"])
    url, payload, headers = calls["payloads"][0]
    assert "gemini-2.5-flash:generateContent" in url
    assert headers["Authorization"] == "Bearer tok"
    gc = payload["generationConfig"]
    assert gc["temperature"] == 0 and gc["responseMimeType"] == "application/json"
    assert gc["thinkingConfig"]["thinkingBudget"] == 0
    parts = payload["contents"][0]["parts"]
    images = [p for p in parts if "inlineData" in p]
    assert len(images) == 4, "query + 3 candidate tiles"
    # pick=2 maps to the SECOND shown (shuffled) candidate; exactly one True.
    shown = adj._shuffled("orphanA", ["111", "222", "333"])
    assert hits == {cid: (cid == shown[1]) for cid in shown}, (hits, shown)
    assert sum(hits.values()) == 1
    assert adj.last_reply["orphanA"]["confidence"] == "high"
    print("  ok: request shape (temp0/thinking0/json, 4 images), pick -> shuffled candidate")


def test_shuffle_is_deterministic_and_orphan_specific():
    tmp = tempfile.mkdtemp(prefix="vision_")
    adj, _ = _setup(tmp, {"pick": -1})
    a1 = adj._shuffled("orphanA", ["111", "222", "333"])
    a2 = adj._shuffled("orphanA", ["333", "111", "222"])  # input order must not matter
    assert a1 == a2
    b = adj._shuffled("orphanB", ["111", "222", "333"])
    assert sorted(b) == sorted(a1)
    print("  ok: shuffle deterministic per orphan, input-order independent")


def test_explicit_none_marks_all_false():
    tmp = tempfile.mkdtemp(prefix="vision_")
    adj, _ = _setup(tmp, {"pick": -1, "confidence": "high", "reason": "none match"})
    hits = adj.hits("orphanA", ["111", "222", "333"])
    assert hits and not any(hits.values()), hits
    print("  ok: pick=-1 -> every shown candidate explicitly False (no unique pick)")


def test_cache_hit_zero_http():
    tmp = tempfile.mkdtemp(prefix="vision_")
    adj, calls = _setup(tmp, {"pick": 1, "confidence": "med"})
    h1 = adj.hits("orphanA", ["111", "222", "333"])
    assert calls["n"] == 1
    h2 = adj.hits("orphanA", ["111", "222", "333"])
    assert h2 == h1 and calls["n"] == 1, "second call must come from the disk cache"
    # A fresh instance reads the same disk cache.
    adj2 = vision.GeminiVisionAdjudicator(adj._orphan_images, adj._thumbnails,
                                          cache_path=adj._cache_path)
    adj2._auth._token = lambda: "tok"
    assert adj2.hits("orphanA", ["111", "222", "333"]) == h1 and calls["n"] == 1
    print("  ok: disk cache — repeats and fresh instances make zero HTTP calls")


def test_graceful_contract():
    tmp = tempfile.mkdtemp(prefix="vision_")
    adj, calls = _setup(tmp, {"pick": 1}, token=None)  # no SA token resolvable
    assert adj.hits("orphanA", ["111"]) == {} and calls["n"] == 0
    adj2, calls2 = _setup(tempfile.mkdtemp(prefix="vision_"), {"pick": 1})
    assert adj2.hits("unknown-orphan", ["111"]) == {}, "missing orphan image -> no signal"
    assert adj2.hits("orphanA", []) == {}, "empty shortlist -> no signal"
    assert calls2["n"] == 0
    print("  ok: no token / no orphan image / empty shortlist -> {} (never raises)")


def main() -> int:
    tests = [
        test_request_shape_and_pick_mapping, test_shuffle_is_deterministic_and_orphan_specific,
        test_explicit_none_marks_all_false, test_cache_hit_zero_http, test_graceful_contract,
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

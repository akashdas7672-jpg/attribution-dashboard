"""pHash layer regression against the recon-pilot fixtures (tests/fixtures/pilot/).

Recomputes every recorded distance from the committed image bytes, so any change
to the hash implementation (resize filter, DCT, threshold) or to the fixture
files fails loudly here. No DB, no network.

Run: ./.venv/bin/python tests/matcher/test_phash.py
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

from matcher.phash import PHASH_TAU, hamming, phash_file  # noqa: E402

FIX = ROOT / "tests" / "fixtures" / "pilot"
GT = json.loads((FIX / "ground_truth.json").read_text())
HASHES = {}  # path stem -> hash, computed once across tests


def _h(name, sub="img"):
    key = (sub, name)
    if key not in HASHES:
        HASHES[key] = phash_file(FIX / sub / f"{name}.jpg")
    return HASHES[key]


def test_phash_self_distance_zero():
    assert hamming(_h("S1_cover"), _h("S1_cover")) == 0
    print("  ok: identical image hashes to distance 0")


def test_query_distances_match_ground_truth():
    """Exact regression: true-pair distance and best-distractor distance per query."""
    for q in GT["queries"]:
        qh = _h(q["query"])
        true_d = hamming(qh, _h(q["true"]))
        assert true_d == q["phash_true"], (q["query"], true_d, q["phash_true"])
        floor = min(hamming(qh, _h(c)) for c in GT["candidate_field"] if c != q["true"])
        assert floor == q["phash_best_distractor"], (q["query"], floor, q["phash_best_distractor"])
    print(f"  ok: {len(GT['queries'])} query distances + distractor floors reproduce exactly")


def test_static_family_separation():
    """The pilot table: true statics/crops 0-6 vs false floor >= 18 (margin >= tau)."""
    passing = [q for q in GT["queries"] if q["phash_true"] <= PHASH_TAU]
    assert len(passing) == GT["aggregates"]["phash_pass_count"] == 5, passing
    for q in passing:
        assert q["phash_true"] <= 6, q
        assert q["phash_best_distractor"] >= 18, q
        assert q["phash_margin"] >= PHASH_TAU, q
    print("  ok: 5 static/crop pairs at 0-6 vs floors >= 18 (margin >= tau)")


def test_reel_frames_stay_above_tau():
    """Reel keyframe -> designed cover never pHash-matches (single frame)."""
    reels = [q for q in GT["queries"] if q["phash_true"] > PHASH_TAU]
    assert len(reels) == 4, [q["query"] for q in reels]
    for q in reels:
        assert q["phash_true"] >= 30, q
    print("  ok: 4 reel/crop frame queries stay >= 30 (abstain territory)")


def test_cover_abstain_floors():
    """True-absent fields: every cover vs the 40 Publer distractors stays above tau."""
    pubs = [c for c in GT["candidate_field"] if c.startswith("PUB_")]
    assert len(pubs) == 40, len(pubs)
    for cover, recorded in GT["abstain_floors"].items():
        floor = min(hamming(_h(cover), _h(p)) for p in pubs)
        assert floor == recorded, (cover, floor, recorded)
        assert floor > PHASH_TAU, (cover, floor)
    assert min(GT["abstain_floors"].values()) == GT["aggregates"]["abstain_floor_min"] == 22
    print(f"  ok: {len(GT['abstain_floors'])} cover-vs-distractor floors reproduce (min 22 > tau)")


def test_multiframe_never_crosses_tau():
    """9-frame sampling does not rescue reels: best frame distance stays above tau,
    against the true cover AND against every candidate (no false accept either)."""
    for case, m in GT["multiframe"].items():
        fhashes = [phash_file(FIX / "frames" / f) for f in m["frame_files"]]
        to_true = sorted(hamming(fh, _h(m["true"])) for fh in fhashes)
        assert to_true == m["to_true_sorted"], (case, to_true[:3], m["to_true_sorted"][:3])
        best_any = min(min(hamming(fh, _h(c)) for c in GT["candidate_field"]) for fh in fhashes)
        assert best_any == m["best_to_any_candidate"], (case, best_any)
        assert m["best_to_true"] > PHASH_TAU and best_any > PHASH_TAU, (case, m["best_to_true"], best_any)
    print(f"  ok: {len(GT['multiframe'])} multiframe cases reproduce; nothing crosses tau")


def main() -> int:
    tests = [
        test_phash_self_distance_zero, test_query_distances_match_ground_truth,
        test_static_family_separation, test_reel_frames_stay_above_tau,
        test_cover_abstain_floors, test_multiframe_never_crosses_tau,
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

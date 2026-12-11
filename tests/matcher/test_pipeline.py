"""End-to-end matcher pipeline against the recon-pilot fixtures.

Runs match_orphan() with the three fixture providers (FixtureThumbnailSource,
NpzEmbeddingProvider, RecordedHookSignals) and asserts the pilot outcomes:
pHash accepts the 5 static/crop pairs, the agreement gate (embedding top-1 ==
recorded Gemini pick) recovers them at precision 1.0 / coverage 0.556 when
pHash is taken away, and everything else lands in an explicit abstain.
No DB, no network.

Run: ./.venv/bin/python tests/matcher/test_pipeline.py
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

from matcher import (  # noqa: E402
    ABSTAIN_NO_ASSET, ABSTAIN_NO_CANDIDATES, ABSTAIN_NO_CONFIDENT_LAYER,
    ABSTAIN_NO_THUMBNAILS, ACCEPTED_BY_AGREEMENT, ACCEPTED_BY_PHASH,
    DECISION_ABSTAIN, DECISION_MATCH, PHASH_TAU,
    FixtureThumbnailSource, NpzEmbeddingProvider, RecordedHookSignals, match_orphan,
)

FIX = ROOT / "tests" / "fixtures" / "pilot"
GT = json.loads((FIX / "ground_truth.json").read_text())
CANDS = GT["candidate_field"]
THUMBS = FixtureThumbnailSource(FIX / "img")
EMB = NpzEmbeddingProvider(FIX / "emb.npz")
HOOKS = RecordedHookSignals(FIX / "ground_truth.json")


def _run(query, **kw):
    args = dict(orphan_images=[FIX / "img" / f"{query}.jpg"], candidate_ids=CANDS,
                thumbnails=THUMBS, embeddings=EMB, hooks=HOOKS)
    args.update(kw)
    return match_orphan(query, **args)


def test_pilot_outcomes_full_cascade():
    """Statics match via pHash (high); reel frames abstain — pilot table, end to end."""
    matches, abstains = 0, 0
    for q in GT["queries"]:
        r = _run(q["query"])
        if q["phash_true"] <= PHASH_TAU:
            assert r.decision == DECISION_MATCH and r.accepted_by == ACCEPTED_BY_PHASH, (q["query"], r)
            assert r.matched_candidate_id == q["true"], (q["query"], r.matched_candidate_id)
            assert r.confidence == "high"
            matches += 1
        else:
            assert r.decision == DECISION_ABSTAIN, (q["query"], r.decision)
            assert r.abstain_reason == ABSTAIN_NO_CONFIDENT_LAYER, r.abstain_reason
            assert r.proposals[0].evidence.phash_distance > PHASH_TAU
            abstains += 1
    assert matches == 5 and abstains == 4, (matches, abstains)
    print("  ok: full cascade -> 5 pHash matches (all true) + 4 explicit abstains")


def test_agreement_gate_recovers_when_phash_unavailable():
    """tau=-1 removes L1; the emb-top1 == gemini-pick gate must reproduce the pilot
    aggregates: coverage 0.556, precision 1.0; everything else abstains."""
    agree_matches, correct = [], 0
    for q in GT["queries"]:
        r = _run(q["query"], tau=-1)
        if r.decision == DECISION_MATCH:
            assert r.accepted_by == ACCEPTED_BY_AGREEMENT and r.confidence == "medium", r
            agree_matches.append(q["query"])
            correct += int(r.matched_candidate_id == q["true"])
        else:
            assert r.abstain_reason == ABSTAIN_NO_CONFIDENT_LAYER, r
    n = len(GT["queries"])
    coverage = round(len(agree_matches) / n, 3)
    precision = round(correct / len(agree_matches), 3)
    assert coverage == GT["aggregates"]["agreement_coverage"] == 0.556, coverage
    assert precision == GT["aggregates"]["agreement_precision"] == 1.0, precision
    print(f"  ok: agreement gate -> coverage {coverage}, precision {precision} (pilot numbers)")


def test_evidence_fields_populated():
    r = _run("S1_igre")
    top = r.proposals[0]
    assert top.candidate_id == "S1_cover"
    ev = top.evidence
    assert ev.phash_distance == 0, ev
    truth = next(q for q in GT["queries"] if q["query"] == "S1_igre")
    assert ev.cosine is not None and abs(ev.cosine - truth["emb_true_cos"]) < 1e-3, ev.cosine
    assert ev.hook_hit is True, ev
    pub = next(p for p in r.proposals if p.candidate_id.startswith("PUB_"))
    assert pub.evidence.hook_hit is None or pub.evidence.hook_hit is False
    print("  ok: per-layer evidence (pHash distance, cosine, hook hit) carried on proposals")


def test_abstains_when_true_is_absent():
    """A cover vs the 40 distractors only (true not in window) must abstain."""
    pubs = [c for c in CANDS if c.startswith("PUB_")]
    for cover, floor in GT["abstain_floors"].items():
        r = match_orphan(cover, [FIX / "img" / f"{cover}.jpg"], pubs,
                         thumbnails=THUMBS, embeddings=EMB, hooks=HOOKS)
        assert r.decision == DECISION_ABSTAIN and r.abstain_reason == ABSTAIN_NO_CONFIDENT_LAYER, (cover, r)
        assert r.proposals[0].evidence.phash_distance == floor, (cover, r.proposals[0])
    print(f"  ok: {len(GT['abstain_floors'])} true-absent fields abstain (no false accepts)")


def test_multiframe_orphan_still_abstains():
    """9 sampled frames as the orphan side: still no pHash accept, no embedding
    vectors for frames -> explicit abstain (reels are the embedding layer's job)."""
    m = GT["multiframe"]["R1_vidframe"]
    frames = [FIX / "frames" / f for f in m["frame_files"]]
    r = match_orphan("R1_multiframe", frames, CANDS,
                     thumbnails=THUMBS, embeddings=EMB, hooks=HOOKS)
    assert r.decision == DECISION_ABSTAIN and r.abstain_reason == ABSTAIN_NO_CONFIDENT_LAYER, r
    assert r.proposals[0].evidence.phash_distance == m["best_to_any_candidate"] > PHASH_TAU, r.proposals[0]
    print("  ok: multiframe orphan abstains; best distance == recorded best_to_any")


def test_structural_abstains():
    r = match_orphan("x", [], CANDS, thumbnails=THUMBS)
    assert r.decision == DECISION_ABSTAIN and r.abstain_reason == ABSTAIN_NO_ASSET
    r = match_orphan("x", [FIX / "img" / "S1_igre.jpg"], [], thumbnails=THUMBS)
    assert r.abstain_reason == ABSTAIN_NO_CANDIDATES
    r = match_orphan("x", [FIX / "img" / "S1_igre.jpg"], ["not_a_fixture"], thumbnails=THUMBS)
    assert r.abstain_reason == ABSTAIN_NO_THUMBNAILS
    r = match_orphan("x", [FIX / "does_not_exist.jpg"], CANDS, thumbnails=THUMBS)
    assert r.abstain_reason == ABSTAIN_NO_ASSET
    print("  ok: no-asset / no-candidates / no-thumbnails abstain reasons")


def main() -> int:
    tests = [
        test_pilot_outcomes_full_cascade, test_agreement_gate_recovers_when_phash_unavailable,
        test_evidence_fields_populated, test_abstains_when_true_is_absent,
        test_multiframe_orphan_still_abstains, test_structural_abstains,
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

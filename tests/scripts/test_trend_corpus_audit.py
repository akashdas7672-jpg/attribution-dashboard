"""Tests for scripts/trend_corpus_audit.py — the audit gate math + artifact (Slice 5).

Pins compute_gates() precision logic (Tier A >= 0.90, Tier B >= 0.80, gate holds only when
fully decided — no unsure/unlabelled), the abstention false-negative rate, the self-contained
labeling HTML (placeholders fully replaced), run_gold() card shape, and load_gold() merge.

No network. Run: ./.venv/bin/python tests/scripts/test_trend_corpus_audit.py
"""
from __future__ import annotations

import gzip
import json
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

from scripts.trend_corpus_audit import (  # noqa: E402
    build_labeling_html, compute_gates, load_gold, run_gold,
)

FAILURES = []


def check(name, got, want):
    if got != want:
        FAILURES.append(f"{name}: got {got!r}, want {want!r}")


def check_true(name, cond, note=""):
    if not cond:
        FAILURES.append(f"{name}: {note}")


CARDS = ([{"id": f"A{i}", "tier": "A"} for i in range(2)]
         + [{"id": f"B{i}", "tier": "B"} for i in range(3)]
         + [{"id": f"X{i}", "tier": "abstain", "anchors": [], "abstain_reason": "no_evidence",
             "trend_name": f"x{i}"} for i in range(4)])


# -- gates hold: A 2/2, B 3/3, fully decided ------------------------------- #
rep = compute_gates(CARDS, {"claims": {"A0": "accept", "A1": "accept",
                                       "B0": "accept", "B1": "accept", "B2": "accept"}})
check("hold: A precision", rep["tier_a"]["precision"], 1.0)
check("hold: A pass", rep["tier_a"]["pass"], True)
check("hold: B pass", rep["tier_b"]["pass"], True)
check("hold: gates_hold", rep["gates_hold"], True)

# -- B fails on precision (1/3 < 0.8) -------------------------------------- #
rep = compute_gates(CARDS, {"claims": {"A0": "accept", "A1": "accept",
                                       "B0": "accept", "B1": "reject", "B2": "reject"}})
check("bfail: B precision", round(rep["tier_b"]["precision"], 2), 0.33)
check("bfail: B pass", rep["tier_b"]["pass"], False)
check("bfail: gates_hold", rep["gates_hold"], False)

# -- A not fully decided (one unlabelled) -> A fails even at 100% ----------- #
rep = compute_gates(CARDS, {"claims": {"A0": "accept",
                                       "B0": "accept", "B1": "accept", "B2": "accept"}})
check("undec: A unlabelled", rep["tier_a"]["unlabelled"], 1)
check("undec: A precision 1.0 but not pass", rep["tier_a"]["precision"], 1.0)
check("undec: A pass False", rep["tier_a"]["pass"], False)

# -- unsure blocks the gate ------------------------------------------------ #
rep = compute_gates(CARDS, {"claims": {"A0": "accept", "A1": "unsure",
                                       "B0": "accept", "B1": "accept", "B2": "accept"}})
check("unsure: A unsure count", rep["tier_a"]["unsure"], 1)
check("unsure: A pass False", rep["tier_a"]["pass"], False)

# -- vacuous tier (no cards) passes ---------------------------------------- #
rep = compute_gates([{"id": "B0", "tier": "B"}], {"claims": {"B0": "accept"}})
check("vacuous: A n=0", rep["tier_a"]["n"], 0)
check("vacuous: A pass True", rep["tier_a"]["pass"], True)

# -- abstention false-negative rate ---------------------------------------- #
rep = compute_gates(CARDS, {"claims": {}, "abstention": {
    "X0": {"found_material": True}, "X1": {"found_material": False}}})
check("abst: checked", rep["abstention"]["checked"], 2)
check("abst: found", rep["abstention"]["found_material"], 1)
check("abst: fn_rate", rep["abstention"]["fn_rate"], 0.5)
check("abst: missed ids", rep["abstention"]["missed"], ["X0"])

# --------------------------------------------------------------------------- #
# labeling HTML is self-contained (placeholders replaced) + carries content
# --------------------------------------------------------------------------- #
demo = [{"id": "d1", "trend_name": "World Cup soccer", "category": "fixture", "source": "fixture",
         "tier": "A", "abstain_reason": None, "claim": "On Founder's channel ...",
         "anchors": [{"phrase": "world cup", "origin": "name", "alias_of": None}],
         "evidence": {"channel_material": [{"vid": "v1", "title": "WC", "year": "2022",
                      "archival": True, "watch_url": "https://y/v1", "excerpt": "x", "alias_of": None}],
                      "published_packaging": [], "sense_guard": None, "archival_only": True,
                      "coverage_through": "2026-03-31"}, "coverage_through": "2026-03-31"}]
html = build_labeling_html(demo)
check_true("html: CARDS placeholder replaced", "__CARDS_JSON__" not in html)
check_true("html: META placeholder replaced", "__META_JSON__" not in html)
check_true("html: has script", "<script>" in html)
check_true("html: embeds trend name", "World Cup soccer" in html)
check_true("html: theme tokens for dark", 'data-theme="dark"' in html)

# --------------------------------------------------------------------------- #
# run_gold on a synthetic index -> Tier A card
# --------------------------------------------------------------------------- #
from matcher.trend_corpus.corpus_index import CorpusIndex  # noqa: E402
from matcher.trend_corpus.anchors import load_alias_table  # noqa: E402

TMP = Path(tempfile.mkdtemp())
IDX = TMP / "idx"; IDX.mkdir()
with gzip.open(IDX / "videos.jsonl.gz", "wt") as f:
    f.write(json.dumps(["v1", "My World Cup Soccer Recap", "20221201"]) + "\n")
with gzip.open(IDX / "passages.jsonl.gz", "wt") as f:
    f.write(json.dumps(["v1", 5, "the world cup soccer final"]) + "\n")
(IDX / "index_meta.json").write_text(json.dumps({"index_version": 1}))
idx = CorpusIndex(index_dir=IDX, cache_path=TMP / "c.db").ensure()
cards = run_gold([{"id": "t1", "trend_name": "World Cup soccer", "category": "x", "source": "test"}],
                 idx, [], load_alias_table())
check("run_gold: one card", len(cards), 1)
check("run_gold: tier A", cards[0]["tier"], "A")
check_true("run_gold: card has evidence bundle", "channel_material" in cards[0]["evidence"])
idx.close()

# --------------------------------------------------------------------------- #
# load_gold merges the 9 fixtures + curated historical trends
# --------------------------------------------------------------------------- #
gold = load_gold()
ids = {g["id"] for g in gold}
check_true("load_gold: >= 40 trends", len(gold) >= 40)
check_true("load_gold: includes a fixture", "world-cup-soccer-2026" in ids)
check_true("load_gold: includes a historical", "g-bitcoin-etf" in ids)
check_true("load_gold: fixtures tagged", any(g["source"] == "fixture" for g in gold))
check_true("load_gold: historicals tagged", any(g["source"] == "historical" for g in gold))

if FAILURES:
    print(f"FAIL ({len(FAILURES)}):")
    for f in FAILURES:
        print("  -", f)
    sys.exit(1)
print("OK — gate math (A>=.9/B>=.8, fully-decided), abstention FN, self-contained HTML, run_gold, load_gold")

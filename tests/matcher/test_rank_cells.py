"""Rank-aware cells: banked across chunks, and they answer the floor question.

WHY THESE CELLS EXIST. Two gaps, both of which cost something real:

  * A STEPPED-TO CARD HAS NO HONEST NUMBER. Every (score, margin) cell was
    measured on rank-0 candidates only, so web/calibration.measured now returns
    None for rank > 0 rather than hand back a top-candidate rate (which was
    systematically optimistic, since a runner-up competes with its own rank-0
    sibling). These cells are the honest replacement.
  * A RETENTION FLOOR CANNOT BE CHOSEN WITHOUT THEM. Recall rose 6.5 points from
    K=8 to K=25 (matcher/suggest_links TOP_K), so the human's post DOES sit deep
    in the ranking — and nothing recorded what it SCORED when it did. A floor set
    without that number is a guess that silently deletes real matches. Attempting
    one is exactly what tests/matcher/test_suggest_links.py caught, under its own
    heading "THE LONG TAIL IS KEPT, NOT DELETED (the 46.4% -> 72.7% recall fix)".

WHAT THIS FILE PINS, in the order the bugs would bite:

  1. THE CHUNK DELTA SURVIVES THE NEW ACCUMULATOR. The banking code computes
     `vv - (b or 0)` for any non-dict value, so a list-valued accumulator throws
     TypeError. A first draft of this work used a list of truth scores and would
     have crashed every chunked run; `rank_cells` holds numeric-valued dicts
     only, and that is asserted here rather than remembered.
  2. IT IS IN BANKED_DICTS. `calibration_cells` was added to BANKED_COUNTERS-only
     banking on 2026-10-05 and a chunked run built the cells table from a quarter
     of the tickets. Same shape of bug, same guard.
  3. THE SUMMARY ANSWERS THE FLOOR QUESTION and does not round a real signal to
     zero.

    ./.venv/bin/python tests/matcher/test_rank_cells.py
"""
from __future__ import annotations

import copy
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

from matcher import backtest as BT  # noqa: E402

FAILED = 0


def check(name, got, want):
    global FAILED
    ok = got == want
    if not ok:
        FAILED += 1
    print(f"  {'ok' if ok else 'FAIL'}: {name}" + ("" if ok else f" — got {got!r}, want {want!r}"))


print("1. BANKED, so a chunked run cannot build these from one chunk:")
check("rank_cells is in BANKED_DICTS", "rank_cells" in BT.BANKED_DICTS, True)
check("...and NOT in BANKED_COUNTERS, which would try to subtract a dict",
      "rank_cells" in BT.BANKED_COUNTERS, False)

print()
print("2. THE CHUNK DELTA — the exact expression the banking code applies.")
print("   A list-valued accumulator throws here; numeric-valued dicts do not:")


def delta(before, after):
    """Verbatim shape of the banking delta (matcher/backtest.py ~line 213)."""
    out = {}
    for kk, vv in after.items():
        b = before.get(kk)
        out[kk] = ({m: vv[m] - (b or {}).get(m, 0) for m in vv}
                   if isinstance(vv, dict) else vv - (b or 0))
    return out


before = {"0|8": {"n": 10, "correct": 7}}
after = {"0|8": {"n": 14, "correct": 9}, "3|0": {"n": 5, "correct": 1}}
check("an existing cell deltas correctly", delta(before, after)["0|8"], {"n": 4, "correct": 2})
check("a NEW cell deltas against nothing", delta(before, after)["3|0"], {"n": 5, "correct": 1})
# the negative control: prove the expression really does break on a list, so
# assertion 1 above is guarding something that can actually happen
raised = False
try:
    delta({}, {"x": [0.1, 0.2]})
except TypeError:
    raised = True
check("...and the SAME expression raises TypeError on a list value — which is why "
      "the first draft's list of truth scores was removed", raised, True)

print()
print("3. THE REPORT — shape, ordering, and no silent drops:")
cells = {"0|9": {"n": 100, "correct": 90},
         "0|0": {"n": 50, "correct": 1},
         "2|0": {"n": 300, "correct": 3},
         "7|5": {"n": 20, "correct": 0},
         "1|8": {"n": 0, "correct": 0}}
rep = BT.rank_cells_report(cells)
check("empty cells are omitted", len(rep), 4)
check("ordered by rank then bucket", [(r["rank"], r["bucket"]) for r in rep],
      [(0, "0.0-0.1"), (0, "0.9-1.0"), (2, "0.0-0.1"), (7, "0.5-0.6")])
check("the rate is truths/n, not rounded away",
      [r["rate"] for r in rep], [0.02, 0.9, 0.01, 0.0])
check("a cell with n>0 and ZERO truths is REPORTED, not dropped — 'never the "
      "truth' is the most decision-relevant cell there is",
      {"rank": 7, "bucket": "0.5-0.6", "n": 20, "truths": 0, "rate": 0.0} in rep, True)

print()
print("4. THE SUMMARY — the floor decision, stated as a number:")
s = BT.rank_cells_summary(cells)
check("rank-0 cells are excluded from the tail verdict", s["tail_truths_by_decile"],
      {0: 3, 5: 0})
check("tail truths counted", s["tail_truths_total"], 3)
check("...of which under 0.10", s["tail_truths_under_0_1"], 3)
check("...as a share, so '3 truths' is not mistaken for 'negligible'",
      s["share_of_tail_truths_under_0_1"], 1.0)

print()
print("   AND THE CASE THAT WOULD LICENCE A FLOOR — truth deep but never low:")
s2 = BT.rank_cells_summary({"0|9": {"n": 100, "correct": 90},
                            "3|8": {"n": 40, "correct": 12},
                            "4|0": {"n": 900, "correct": 0}})
check("a tail whose truths are all ABOVE 0.10 reports 0 under it",
      s2["tail_truths_under_0_1"], 0)
check("...and a 0.0 share, which is what makes a 0.10 floor defensible",
      s2["share_of_tail_truths_under_0_1"], 0.0)
check("no tail truths at all -> None, not a divide-by-zero or a fake 0",
      BT.rank_cells_summary({"0|9": {"n": 5, "correct": 5}})
      ["share_of_tail_truths_under_0_1"], None)

print()
print("5. THE ACCUMULATOR IS DECLARED, so a fresh run starts from {} and not KeyError:")
import re  # noqa: E402

src = re.sub(r"^\s*#.*$", "", (ROOT / "matcher/backtest.py").read_text(), flags=re.M)
check('"rank_cells": {} is initialised in the result dict',
      bool(re.search(r'"rank_cells":\s*\{\}', src)), True)
check("the loop is capped at TOP_K rows, not the whole 200 A.I.R. returns",
      bool(re.search(r"ranked\[:25\]", src)), True)

print()
print("ALL PASSED" if not FAILED else f"{FAILED} CHECK(S) FAILED")
sys.exit(1 if FAILED else 0)

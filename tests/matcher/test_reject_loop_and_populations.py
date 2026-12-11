"""The reject half of the loop, and two populations reported separately.

OPERATOR, 2026-10-04: "relying on human approve/reject actions from queue to be
definitive, should be learning from these actions taken within tool thus far
too" / "no system created error or false misses/matches".

TWO THINGS.

1. THE LOOP WAS HALF-CLOSED. A confirmed link becomes a source='clickup' post,
   which _confirmed_pairs reads as ground truth, which refits the calibration
   curve — so approvals compound. A human REJECT was recorded, used to re-route
   the post, and read by NOTHING: a rejected 0.95 never lowered what 0.95
   claims. That matters more now the sub-bar tail is retained, because a reject
   is the ONLY signal separating a `considered` candidate that was right from
   one that was wrong.

2. A RATE OVER THE WRONG POPULATION IS A SYSTEM-CREATED ERROR. Retaining the
   tail took `scored` from 517 to 831 — 314 tickets that previously produced
   nothing. Absolute correctness ROSE (top1 340 -> 361, topk 386 -> 506) while
   top1_rate FELL 0.6576 -> 0.4344, purely from the denominator. Both are true;
   only one answers "did the reviewer's queue get better". So the claims
   population is reported beside the full one, never instead of it.

    ./.venv/bin/python tests/matcher/test_reject_loop_and_populations.py
"""
from __future__ import annotations

import os
import sqlite3
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

TMP = Path(tempfile.mkdtemp(prefix="rejloop_"))
os.environ["ATTRIBUTION_DB_PATH"] = str(TMP / "t.db")
os.environ["USAGE_DB_PATH"] = str(TMP / "usage.db")

import matcher.backtest as BT  # noqa: E402
from ingest import predicates as P  # noqa: E402

FAILED = 0


def check(name, got, want):
    global FAILED
    ok = got == want
    if not ok:
        FAILED += 1
    print(f"  {'ok' if ok else 'FAIL'}: {name}" + ("" if ok else f" — got {got!r}, want {want!r}"))


def db_with(rows):
    c = sqlite3.connect(":memory:")
    c.row_factory = sqlite3.Row
    c.execute("CREATE TABLE link_suggestions (content_id TEXT, post_id TEXT, score REAL, "
              "band TEXT, rank INTEGER, status TEXT, decided_by TEXT)")
    c.executemany("INSERT INTO link_suggestions VALUES (?,?,?,?,?,?,?)", rows)
    return c


print("1. merge_calibration is field-wise, additive and NON-MUTATING")
a = {"9": {"n": 10, "correct": 5, "sum_p": 9.3}}
b = {"9": {"n": 2, "correct": 0, "sum_p": 1.9}, "5": {"n": 1, "correct": 0, "sum_p": 0.55}}
m = BT.merge_calibration(a, b)
check("n sums", m["9"]["n"], 12)
check("correct sums", m["9"]["correct"], 5)
check("sum_p sums", round(m["9"]["sum_p"], 4), 11.2)
check("a bucket only in b survives", m["5"]["n"], 1)
check("🔴 the inputs are not mutated", a["9"]["n"], 10)
check("empty merges are safe", BT.merge_calibration({}, {}), {})

print("2. a human reject of a ticket's TOP candidate is a negative observation")
c = db_with([("t1", "p1", 0.95, "suggested", 0, "rejected", "joe@agency.com")])
obs = BT.human_reject_observations(c)
check("it lands in the score's bucket", sorted(obs), ["9"])
check("...counted", obs["9"]["n"], 1)
check("🔴 ...and NEVER as correct — that is the whole observation",
      obs["9"]["correct"], 0)
check("...carrying the score so predicted can be computed",
      round(obs["9"]["sum_p"], 2), 0.95)

print("3. 🔴 ONLY rank-0. The curve measures ONE thing.")
c = db_with([("t1", "p9", 0.95, "considered", 3, "rejected", "joe@agency.com")])
check("a rank-3 reject is NOT an observation about rank-0",
      BT.human_reject_observations(c), {})
# positive control: the same row at rank 0 IS counted, so the gate is the rank.
c = db_with([("t1", "p9", 0.95, "considered", 0, "rejected", "joe@agency.com")])
check("positive control: the same row at rank 0 counts",
      BT.human_reject_observations(c)["9"]["n"], 1)

print("4. HUMAN means an email — the rule the rest of this system uses")
c = db_with([("t1", "p1", 0.95, "suggested", 0, "rejected", "autodrain"),
             ("t2", "p2", 0.95, "suggested", 0, "rejected", None)])
check("an automated status change is not evidence", BT.human_reject_observations(c), {})

print("5. a ticket already in the confirmed pairs is NOT double counted")
c = db_with([("t1", "p1", 0.95, "suggested", 0, "rejected", "joe@agency.com"),
             ("t2", "p2", 0.85, "suggested", 0, "rejected", "joe@agency.com")])
obs = BT.human_reject_observations(c, known_tickets={"t1"})
check("the known ticket is skipped", sorted(obs), ["8"])
check("...and the unknown one is kept", obs["8"]["n"], 1)

print("6. only REJECTED rows — an affirm already arrives as a confirmed pair")
c = db_with([("t1", "p1", 0.95, "suggested", 0, "affirmed", "joe@agency.com"),
             ("t2", "p2", 0.95, "suggested", 0, "pending", None),
             ("t3", "p3", 0.95, "suggested", 0, "held", None)])
check("affirmed/pending/held contribute nothing here",
      BT.human_reject_observations(c), {})

print("7. ABSENT IS NOT ZERO, and is not swallowed either")
bare = sqlite3.connect(":memory:")
bare.row_factory = sqlite3.Row
check("a database with no table yields no observations",
      BT.human_reject_observations(bare), {})
check("...and SAYS so, rather than looking like a clean read",
      BT._REJECT_STATUS["state"], "no_table")
BT.human_reject_observations(db_with([]))
check("a real read records that it ran", BT._REJECT_STATUS["state"], "ok")

print("8. TWO POPULATIONS — the claims rate exists and is derived separately")
src = (ROOT / "matcher/backtest.py").read_text()
for k in ("scored_with_claim", "top1_on_claims", "top1_rate_on_claims"):
    check(f"{k} is accounted", k in src, True)
check("the claims population is defined by the VOUCHED-FOR bands",
      "_P.BANDS_DEFAULT_QUEUE" in src, True)
check("top1_rate is still reported too — the pair is the honest answer",
      'totals["top1_rate"]' in src, True)
check("the claims counters are BANKED per item, like every other counter",
      "scored_with_claim" in src.split("BANKED_COUNTERS = (")[1].split(")")[0]
      and "top1_on_claims" in src.split("BANKED_COUNTERS = (")[1].split(")")[0], True)
check("the reject read's provenance travels with the numbers",
      'totals["human_rejects_source"]' in src and 'totals["human_rejects_used"]' in src, True)

print("FAIL" if FAILED else "PASS")
sys.exit(1 if FAILED else 0)

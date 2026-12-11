"""A miss is classified by CAUSE, because the four causes need four fixes.

WHY. The backtest reported `missed: 343 of 907` (37.8%) as one number, and that
number cannot tell a corpus gap from a truncated pool — which are opposite
conclusions about where to spend effort. One says "A.I.R. does not have the
post, stop trying"; the other says "A.I.R. has it and ranked it below the cut,
so better ranking pays". Same symptom, same percentage, incompatible responses.

THE FOUR CAUSES, and what each would mean:
    no_pool        A.I.R. found nothing in scope      -> window / platform scope
    pool_truncated A.I.R. hit its per-request cap     -> ranking / retrieval
    none_admitted  scored, but its net admitted none  -> admission thresholds
    not_in_pool    whole pool seen, truth absent      -> corpus gap, unfixable here

The classifier is pure: it reads only fields scan_ticket already returns, so
this file exercises it directly against the scan shapes rather than needing a
scored run.

    ./.venv/bin/python tests/matcher/test_miss_anatomy.py
"""
from __future__ import annotations

import re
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


def classify(scan):
    """The classifier as it appears in the miss branch of backtest.run().
    Asserted against the source below so it cannot drift from what it models."""
    if not scan.get("candidates"):
        return "no_pool"
    if scan.get("truncated"):
        return "pool_truncated"
    if not scan.get("admitted"):
        return "none_admitted"
    return "not_in_pool"


print("THE FOUR CAUSES — each from the scan shape that produces it:")
check("no candidates at all -> no_pool",
      classify({"candidates": 0, "admitted": 0}), "no_pool")
check("a truncated pool -> pool_truncated, whatever else is true",
      classify({"candidates": 500, "admitted": 400, "truncated": True}), "pool_truncated")
check("scored but nothing admitted -> none_admitted",
      classify({"candidates": 80, "admitted": 0}), "none_admitted")
check("whole pool seen, truth absent -> not_in_pool",
      classify({"candidates": 80, "admitted": 60}), "not_in_pool")

print()
print("ORDERING MATTERS, and this is where a careless rewrite would break it:")
# truncated must beat not_in_pool: with a cut pool we CANNOT conclude the truth
# was absent, because we never saw the whole pool. Calling that `not_in_pool`
# would report a corpus gap that no evidence supports — the exact overstatement
# this whole workstream has been removing.
check("truncated WINS over not_in_pool — a cut pool proves nothing about absence",
      classify({"candidates": 300, "admitted": 250, "truncated": True}), "pool_truncated")
check("...and over none_admitted, for the same reason",
      classify({"candidates": 300, "admitted": 0, "truncated": True}), "pool_truncated")
check("no_pool wins over truncated — nothing in scope is not a cut pool",
      classify({"candidates": 0, "admitted": 0, "truncated": True}), "no_pool")

print()
print("A MISSING FIELD IS NOT AN EXCEPTION — a scan that predates a field must")
print("still classify, not raise:")
check("an empty scan", classify({}), "no_pool")
check("candidates present, admitted absent", classify({"candidates": 5}), "none_admitted")

print()
print("POOL-SIZE BUCKETS — a miss against 12 candidates and one against 2,000")
print("are different failures wearing the same label:")


def bucket(n):
    return ("0" if n == 0 else "1-24" if n < 25 else "25-99" if n < 100
            else "100-199" if n < 200 else "200+")


for n, want in ((0, "0"), (1, "1-24"), (24, "1-24"), (25, "25-99"), (99, "25-99"),
                (100, "100-199"), (199, "100-199"), (200, "200+"), (5000, "200+")):
    check("n=%-5d -> %s" % (n, want), bucket(n), want)

print()
print("THE SOURCE MATCHES THE MODEL ABOVE (comment-stripped — a check that")
print("matches its own prose proves nothing):")
src = re.sub(r"^\s*#.*$", "", (ROOT / "matcher/backtest.py").read_text(), flags=re.M)
check("the miss branch classifies before anything else consumes the scan",
      bool(re.search(r'if not scan\.get\("candidates"\):\s*\n\s*_why = "no_pool"', src)), True)
check("truncated is tested BEFORE not_in_pool in the source, not just here",
      src.index('_why = "pool_truncated"') < src.index('_why = "not_in_pool"'), True)
check("both accumulators are banked, so a chunked run cannot build them from "
      "one chunk", ("miss_anatomy" in BT.BANKED_DICTS
                    and "miss_pool_size" in BT.BANKED_DICTS), True)
check("...and neither is in BANKED_COUNTERS, which would subtract a dict",
      ("miss_anatomy" in BT.BANKED_COUNTERS
       or "miss_pool_size" in BT.BANKED_COUNTERS), False)
check("both are initialised, so a fresh run starts from {} and not KeyError",
      bool(re.search(r'"miss_anatomy":\s*\{\}', src))
      and bool(re.search(r'"miss_pool_size":\s*\{\}', src)), True)

print()
print("ALL PASSED" if not FAILED else f"{FAILED} CHECK(S) FAILED")
sys.exit(1 if FAILED else 0)

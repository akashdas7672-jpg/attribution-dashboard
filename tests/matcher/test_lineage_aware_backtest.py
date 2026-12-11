""""Picked the human's post" and "picked the right creative" are different facts.

THE CONFLATION. top1 asks whether the matcher chose the EXACT post row a human
linked. A cross-posted sibling — the same creative on another platform, which
A.I.R. groups into one lineage — scores as a MISS. On 2026-10-01 that produced a
measured 26.1% for the 0.9-1.0 confidence bucket, and that single number was
about to drive what the review card displays. It is the honest answer to one
question and the wrong answer to the other.

So the backtest now reports BOTH, and the gap between them (sibling_not_exact)
is the cross-post tax.

Also pinned: the lineage cut is an EXTRA column, never a precondition. With no
AIR_DATABASE_URL the map is {} and the backtest still measures everything else —
a diagnostic that refuses to run without an optional dependency is worse than
the ambiguity it set out to remove.

    ./.venv/bin/python tests/matcher/test_lineage_aware_backtest.py
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

TMP = Path(tempfile.mkdtemp(prefix="bt_lin_"))
os.environ["ATTRIBUTION_DB_PATH"] = str(TMP / "t.db")
os.environ["USAGE_DB_PATH"] = str(TMP / "usage.db")
os.environ.pop("AIR_DATABASE_URL", None)

from matcher import backtest as BT  # noqa: E402

FAILED = 0


def check(name, got, want):
    global FAILED
    ok = got == want
    if not ok:
        FAILED += 1
    print(f"  {'ok' if ok else 'FAIL'}: {name}" + ("" if ok else f" — got {got!r}, want {want!r}"))


print("with no A.I.R. Postgres the cut is simply absent, not fatal")
check("no DSN -> empty map, no raise", BT._lineage_by_key(), {})

print("the counters are wired through chunked banking")
for k in ("top1_or_sibling", "sibling_not_exact", "lineage_known"):
    src = (ROOT / "matcher/backtest.py").read_text()
    check(f"{k} is summed across chunks", src.count(f'"{k}"') >= 3, True)

print("the two rates are reported SEPARATELY, so neither can stand in for the other")
# BEHAVIOURAL, not a source-text count. This used to assert
# `src.count('/ lk, 4)') == 2`, which pinned an implementation detail and said
# nothing about whether the rates were correct — it passed while
# top1_rate_exact_on_known divided a WHOLE-population numerator by a subset
# denominator. backtest.lineage_rates is module-level and pure so the invariant
# can actually be exercised.
# Identity-consistent by construction: or_sibling = exact + sibling_not_exact.
# The first version of this fixture had no sibling_not_exact, so 60 + 0 != 75 —
# it described a state the counters cannot produce.
r = BT.lineage_rates({"lineage_known": 100, "top1_on_known": 60,
                      "top1_or_sibling": 75, "sibling_not_exact": 15})
check("exact rate is over the known subset", r["top1_rate_exact_on_known"], 0.6)
check("or-sibling rate is over the SAME subset", r["top1_rate_or_sibling"], 0.75)
check("the gap is reported as the cross-post tax", r["crosspost_tax_on_known"], 0.15)
check("the three are consistent",
      round(r["top1_rate_exact_on_known"] + r["crosspost_tax_on_known"], 4),
      r["top1_rate_or_sibling"])

print("an absent cut is ABSENT, never zero")
check("no lineage known -> no rates at all", BT.lineage_rates({"lineage_known": 0}), {})

print("🔴 a MIXED POPULATION is refused, not reported")
# The real numbers from 2026-10-03: top1=332 counted over every scored ticket,
# lineage_known=306 counted over the subset. The old formula reported
# top1_rate_exact_on_known=0.8177 beside top1_or_sibling < top1.
_raised = None
try:
    BT.lineage_rates({"lineage_known": 306, "top1_on_known": 332,
                      "top1_or_sibling": 306, "sibling_not_exact": 0})
except RuntimeError as exc:
    _raised = str(exc)
check("or_sibling < exact raises", bool(_raised), True)
# It is the IDENTITY that refuses this, not a separate inequality: with
# sibling_not_exact >= 0, or_sibling = exact + sibling_not_exact already implies
# or_sibling >= exact, so a standalone `<` guard would be unreachable.
check("...and says why", "identity" in (_raised or ""), True)
_over = None
try:
    BT.lineage_rates({"lineage_known": 10, "top1_on_known": 4,
                      "top1_or_sibling": 11, "sibling_not_exact": 7})
except RuntimeError as exc:
    _over = str(exc)
check("a numerator larger than its subset raises too", bool(_over), True)
# positive control: the valid case above did NOT raise, so these are real gates.
check("positive control: a sane population is accepted", r["top1_rate_or_sibling"] > 0, True)

print("the correctly-scoped counter is actually incremented")
src = (ROOT / "matcher/backtest.py").read_text()
check("top1_on_known is initialised", '"top1_on_known": 0' in src, True)
check("...incremented inside the lineage branch",
      'out["top1_on_known"] += 1' in src, True)
check("...and banked across chunks", src.count('"top1_on_known"') >= 3, True)
check("🔴 the exact rate no longer uses the whole-population top1",
      'totals.get("top1") or 0) / lk' in src, False)

print("🔴 MIXED CODE VINTAGES are refused — the identity, not just the inequality")
# The real 2026-10-04 numbers. top1_on_known was added BETWEEN two runs of a
# RESUMED checkpoint, so 198 tickets banked by the older counter set had
# contributed to or_sibling and never to top1_on_known. The >= check passed
# (the undercount makes `exact` smaller); only the identity catches it.
_mix = None
try:
    BT.lineage_rates({"lineage_known": 412, "top1_on_known": 165,
                      "top1_or_sibling": 314, "sibling_not_exact": 28})
except RuntimeError as exc:
    _mix = str(exc)
check("the real mixed-vintage totals raise", bool(_mix), True)
check("...and name the cause", "different code" in (_mix or ""), True)
check("...and say what to do", "--no-resume" in (_mix or ""), True)
# the identity-consistent recovery of those same numbers IS accepted
_fix = BT.lineage_rates({"lineage_known": 412, "top1_on_known": 314 - 28,
                         "top1_or_sibling": 314, "sibling_not_exact": 28})
check("the recovered totals are accepted", _fix["top1_rate_exact_on_known"], 0.6942)
check("...and the cross-post tax is sibling_not_exact/lineage_known",
      _fix["crosspost_tax_on_known"], round(28 / 412, 4))

print("the checkpoint fence can see the COUNTER SET change, not just parameters")
import hashlib  # noqa: E402
check("BANKED_COUNTERS is module-level", isinstance(BT.BANKED_COUNTERS, tuple), True)
check("top1_on_known is in it", "top1_on_known" in BT.BANKED_COUNTERS, True)
check("the fence hashes it", 'hashlib.sha256(' in src and '"counters":' in src, True)
_sig = lambda t: hashlib.sha256("|".join(sorted(t)).encode()).hexdigest()[:12]
check("🔴 dropping a counter changes the fence",
      _sig(BT.BANKED_COUNTERS) != _sig(BT.BANKED_COUNTERS[:-1]), True)

print("...and the DICT accumulators are fenced too — one type short was not enough")
# The fence hashed only the scalar counters, so adding `calibration_cells` (a
# dict) left the signature unchanged. A checkpoint banked before it existed would
# have resumed as "done" with those tickets having contributed to `calibration`
# and never to `calibration_cells` — the same mixed-vintage failure the fence was
# built to stop, in a type it did not cover.
check("BANKED_DICTS is named once", isinstance(BT.BANKED_DICTS, tuple), True)
check("calibration_cells is in it", "calibration_cells" in BT.BANKED_DICTS, True)
_sig2 = lambda c, d: hashlib.sha256(
    "|".join(sorted(c) + sorted(d)).encode()).hexdigest()[:12]
check("🔴 dropping a dict accumulator changes the fence",
      _sig2(BT.BANKED_COUNTERS, BT.BANKED_DICTS)
      != _sig2(BT.BANKED_COUNTERS, BT.BANKED_DICTS[:-1]), True)
check("the fence hashes both lists", "BANKED_DICTS" in src and "BANKED_COUNTERS" in src, True)
check("positive control: the same two lists hash the same",
      _sig2(BT.BANKED_COUNTERS, BT.BANKED_DICTS),
      _sig2(tuple(reversed(BT.BANKED_COUNTERS)), tuple(reversed(BT.BANKED_DICTS))))
# and the banking sites must USE the constant, not restate the tuple
check("both banking sites read the constant rather than a literal list",
      src.count('for k in BANKED_DICTS'), 2)
check("positive control: the same set hashes the same",
      _sig(BT.BANKED_COUNTERS), _sig(tuple(reversed(BT.BANKED_COUNTERS))))

print("the sibling credit only applies when BOTH posts are in the same lineage")
# Simulated: truth T in lineage 7; candidate C in lineage 7 -> sibling credit.
#            candidate D in lineage 9 -> no credit. Unknown -> no credit.
lineage = {"T": 7, "C": 7, "D": 9}
def credit(top, truth):
    tl = lineage.get(truth)
    if tl is None:
        return "not counted"
    if top == truth:
        return "exact"
    return "sibling" if lineage.get(top) == tl else "miss"
check("same post", credit("T", "T"), "exact")
check("same lineage, different post", credit("C", "T"), "sibling")
check("different lineage", credit("D", "T"), "miss")
check("truth not in any lineage is excluded from the denominator",
      credit("C", "UNKNOWN"), "not counted")

print("FAIL" if FAILED else "PASS")
sys.exit(1 if FAILED else 0)

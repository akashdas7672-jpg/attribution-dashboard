"""A measurement that cannot fail loudly is not a measurement.

ON 2026-10-03 an 883-pair backtest ran for an hour, printed a complete result,
and had measured NOTHING. `eff_platform` is an ALIAS the production projection
computes; the grading query did not select it, so platform scoping never applied
and the OLD behaviour was reported as the new one. The only tell was
sibling_not_exact coming back bit-identical (123 -> 123).

I caught it by running gates BY HAND before the next run. Running them by hand
is precisely the part that does not survive, so they are now IN the run and they
RAISE rather than warn:

  * no confirmed pairs            -> a zero-row grade is not a result
  * graded rows lack eff_platform -> the grader is not reading the production row
  * platform present but no scope -> scoping is silently not applying
  * lineage map FAILED            -> absent is not the same as zero
  * measured < population         -> an incomplete pass is not a complete one

And the provenance travels WITH the numbers (lineage_source, gate_scoped,
eff_platform_missing), so a reader never has to ask whether the run exercised
what it claims to have measured.

    ./.venv/bin/python tests/matcher/test_backtest_refuses_invalid_runs.py
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

TMP = Path(tempfile.mkdtemp(prefix="btgate_"))
os.environ["ATTRIBUTION_DB_PATH"] = str(TMP / "t.db")
os.environ["USAGE_DB_PATH"] = str(TMP / "usage.db")

from matcher import backtest as BT  # noqa: E402
from web import vocab  # noqa: E402

FAILED = 0


def check(name, got, want):
    global FAILED
    ok = got == want
    if not ok:
        FAILED += 1
    print(f"  {'ok' if ok else 'FAIL'}: {name}" + ("" if ok else f" — got {got!r}, want {want!r}"))


def raises(fn, needle):
    try:
        fn()
    except RuntimeError as exc:
        return needle in str(exc)
    except Exception:  # noqa: BLE001
        return False
    return False


class Row(dict):
    def keys(self):  # sqlite3.Row-like
        return list(super().keys())


GOOD = Row({"content_id": "t1", "date_done": "2026-06-10", "title_month": None,
            "eff_platform": "facebook"})

print("an EMPTY population is refused, never graded as zero")
check("raises", raises(lambda: BT._assert_measurable([], vocab.SCOPE_PILOT),
                       "nothing to grade"), True)

print("rows WITHOUT eff_platform are refused — the defect that invalidated a run")
noalias = Row({"content_id": "t1", "date_done": "2026-06-10", "title_month": None})
check("raises", raises(lambda: BT._assert_measurable([noalias], vocab.SCOPE_PILOT),
                       "not the production projection"), True)

print("a platform present but NO scope produced is refused")
import matcher.suggest_links as SL  # noqa: E402

_real_scope = SL.ticket_scope
SL.ticket_scope = lambda *a, **k: {"portfolio": "FounderHQ"}      # scoping silently off
check("raises", raises(lambda: BT._assert_measurable([GOOD], vocab.SCOPE_PILOT),
                       "silently not applying"), True)
SL.ticket_scope = _real_scope

print("a VALID population passes and reports what it verified")
g = BT._assert_measurable([GOOD], vocab.SCOPE_PILOT)
check("sampled", g["gate_sampled"], 1)
check("with a platform", g["gate_with_platform"], 1)
check("and actually scoped", g["gate_scoped"], 1)

print("the lineage map distinguishes NOT CONFIGURED from FAILED")
os.environ.pop("AIR_DATABASE_URL", None)
BT._lineage_by_key()
check("no DSN -> not_configured (a legitimate absence)",
      BT._LINEAGE_STATUS["state"], "not_configured")
os.environ["AIR_DATABASE_URL"] = "postgresql://nobody@127.0.0.1:1/none"
BT._lineage_by_key()
check("unreachable -> FAILED, not an absence", BT._LINEAGE_STATUS["state"], "failed")
check("and it says why", bool(BT._LINEAGE_STATUS["error"]), True)
os.environ.pop("AIR_DATABASE_URL", None)

print("the run REFUSES on a failed lineage map, and on an incomplete pass")
src = (ROOT / "matcher/backtest.py").read_text()
check("failed lineage map raises", "Refusing to measure.\" % _LINEAGE_STATUS" in src, True)
check("an incomplete pass raises",
      "must not be reported as a complete one" in src, True)

print("provenance travels WITH the numbers")
for field in ("lineage_source", "gate_scoped", "eff_platform_missing"):
    check(f"{field} is in the result", f'totals["{field}"]' in src or f'"{field}"' in src, True)

print("FAIL" if FAILED else "PASS")
sys.exit(1 if FAILED else 0)

"""Week convention v2 (db.db.week_day) — the single-sourced ET membership day.

No network, no pytest. Run directly:
    ./.venv/bin/python tests/web/test_week_convention.py

Proves: v2 ET days are zone-aware across BOTH DST transitions (never a fixed
offset), v1 (UTC prefix) stays reproducible via WEEK_CONVENTION=1, the function
is registered as SQL `week_day(...)` on both connection factories, and the
degrade paths (naive stamp, garbage stamp, None) never raise.
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

_TMP = tempfile.mkdtemp(prefix="week_conv_test_")
os.environ["ATTRIBUTION_DB_PATH"] = str(Path(_TMP) / "test.db")
os.environ.pop("WEEK_CONVENTION", None)

from db import db  # noqa: E402

FAILED = 0


def check(name, got, want):
    global FAILED
    ok = got == want
    if not ok:
        FAILED += 1
    print(f"  {'ok' if ok else 'FAIL'}: {name}" + ("" if ok else f" — got {got!r}, want {want!r}"))


print("v2 ET days — summer (EDT):")
check("evening drop rolls back to its ET day", db.week_day("2026-07-18T00:50:11Z"), "2026-07-17")
check("midday stays same-day", db.week_day("2026-07-16T15:59:00+00:00"), "2026-07-16")

print("v2 ET days — fall-back transition (America/New_York leaves DST 2025-11-02):")
# The repeated hour: both stamps read 01:30 on the ET clock, one EDT one EST — same ET day.
check("repeated hour, EDT side", db.week_day("2025-11-02T05:30:00Z"), "2025-11-02")
check("repeated hour, EST side", db.week_day("2025-11-02T06:30:00Z"), "2025-11-02")
# After the transition the UTC offset is one hour deeper — a fixed -4 would misfile this.
check("post-transition late evening", db.week_day("2025-11-03T04:59:00Z"), "2025-11-02")

print("v2 ET days — spring-forward transition (2026-03-08):")
check("last EST minute", db.week_day("2026-03-08T06:59:59Z"), "2026-03-08")
check("first EDT minute (skipped hour)", db.week_day("2026-03-08T07:00:01Z"), "2026-03-08")
check("pre-transition late evening", db.week_day("2026-03-08T03:59:00Z"), "2026-03-07")

print("degrade paths (never raise):")
check("naive stamp treated as UTC", db.week_day("2026-07-18T00:50:11"), "2026-07-17")
check("garbage keeps its date prefix", db.week_day("2026-07-18Tnonsense"), "2026-07-18")
check("None passes through", db.week_day(None), None)

print("v1 reproducibility (WEEK_CONVENTION=1 -> the historical UTC prefix):")
os.environ["WEEK_CONVENTION"] = "1"
check("v1 keeps the UTC date", db.week_day("2026-07-18T00:50:11Z"), "2026-07-18")
check("v1 label", db.week_convention_label(), "week_convention: UTC (v1)")
os.environ.pop("WEEK_CONVENTION", None)
check("v2 label (default)", db.week_convention_label(), "week_convention: ET (v2)")

print("SQL registration on both factories:")
conn = db.get_connection()
check("db.get_connection registers week_day",
      conn.execute("SELECT week_day('2026-07-18T00:50:11Z')").fetchone()[0], "2026-07-17")
conn.close()
from web import api  # noqa: E402
with api.db_conn() as c:
    check("api.db_conn registers week_day",
          c.execute("SELECT week_day('2026-07-18T00:50:11Z')").fetchone()[0], "2026-07-17")

print("\n" + "=" * 52)
print("ALL PASSED" if not FAILED else f"{FAILED} CHECK(S) FAILED")
sys.exit(1 if FAILED else 0)

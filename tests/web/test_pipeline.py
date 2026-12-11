"""Tests for /api/pipeline — View B (ClickUp production-pipeline HYGIENE).

No network, no pytest. Run directly:
    ./.venv/bin/python tests/web/test_pipeline.py

Verifies the counts-only panel (no metrics join):
  1. The funnel comes back in workflow order with per-status (tickets, with_link).
  2. The headline hygiene metric: % of COMPLETE tickets with a Live Link, the
     missing-link worklist size, and complete/with_link totals.
  3. pct rounding.
  4. An un-synced (empty) snapshot degrades gracefully — no crash, zeros.

Temp DB via ATTRIBUTION_DB_PATH (real attribution.db untouched).
"""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

_TMP = tempfile.mkdtemp(prefix="pipeline_test_")
os.environ["ATTRIBUTION_DB_PATH"] = str(Path(_TMP) / "test.db")

from db import db  # noqa: E402
from web import api  # noqa: E402


def reset_db():
    path = Path(os.environ["ATTRIBUTION_DB_PATH"])
    if path.exists():
        path.unlink()
    db.init_db()  # creates pipeline_funnel (CREATE TABLE IF NOT EXISTS)


def seed(rows):
    """rows: list of (status, ord, tickets, with_link)."""
    c = db.get_connection()
    for status, ord_, tickets, with_link in rows:
        c.execute(
            "INSERT INTO pipeline_funnel (status, ord, tickets, with_link, captured_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (status, ord_, tickets, with_link, "2026-06-07T00:00:00+00:00"),
        )
    c.commit()
    c.close()


FULL = [
    ("standby", 0, 258, 0),
    ("in progress", 1, 178, 0),
    ("ready to post", 2, 461, 0),
    ("complete", 3, 802, 145),
]


# --------------------------------------------------------------------------- #
def test_funnel_shape_and_order():
    reset_db(); seed(FULL)
    p = api.pipeline()
    assert [s["status"] for s in p["funnel"]] == ["standby", "in progress", "ready to post", "complete"], p["funnel"]
    assert [s["tickets"] for s in p["funnel"]] == [258, 178, 461, 802]
    assert p["funnel"][3]["with_link"] == 145
    assert p["funnel"][2]["label"] == "Ready To Post"
    assert p["total_tickets"] == 1699
    print("  ok: funnel in workflow order with tickets + with_link + label + total")


def test_hygiene_headline():
    reset_db(); seed(FULL)
    h = api.pipeline()["hygiene"]
    assert h["complete_tickets"] == 802, h
    assert h["with_link"] == 145, h
    assert h["missing_link"] == 657, h          # the worklist
    assert h["pct_with_link"] == 18, h          # round(145/802*100) = 18
    print("  ok: hygiene = 18% of 802 complete have a Live Link; 657 missing")


def test_pct_rounding():
    reset_db(); seed([("complete", 3, 3, 1)])   # 1/3 -> 33%
    assert api.pipeline()["hygiene"]["pct_with_link"] == 33
    reset_db(); seed([("complete", 3, 8, 1)])   # 1/8 = 12.5 -> 12
    assert api.pipeline()["hygiene"]["pct_with_link"] == 12
    print("  ok: pct_with_link rounds correctly (33, 12)")


def test_empty_snapshot_graceful():
    reset_db()  # table exists but no rows (no sync yet)
    p = api.pipeline()
    assert p["funnel"] == [], p
    assert p["total_tickets"] == 0
    assert p["hygiene"] == {"complete_tickets": 0, "with_link": 0, "missing_link": 0, "pct_with_link": 0}, p
    assert p["captured_at"] is None
    print("  ok: un-synced snapshot degrades to zeros, no crash")


def main() -> int:
    tests = [
        test_funnel_shape_and_order,
        test_hygiene_headline,
        test_pct_rounding,
        test_empty_snapshot_graceful,
    ]
    failed = 0
    for t in tests:
        print(f"\n{t.__name__}:")
        try:
            t()
        except AssertionError as exc:
            failed += 1
            print(f"  FAIL: {exc}")
        except Exception as exc:  # noqa: BLE001
            failed += 1
            print(f"  ERROR: {type(exc).__name__}: {exc}")
    print("\n" + "=" * 50)
    print("ALL PASSED" if not failed else f"{failed} TEST(S) FAILED")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())

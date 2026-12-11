"""Tests for ingest/sprout_profiles.py — Sprout daily follower snapshots -> profile_metrics.

No network, no pytest. Run directly:
    ./.venv/bin/python tests/ingest/test_sprout_profiles.py

Covers: the daily-record parser (incl. the YouTube null-net-growth path), the network->platform
mapping, and idempotent per-day upsert.
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

_TMP = tempfile.mkdtemp(prefix="sprout_profiles_test_")
os.environ["ATTRIBUTION_DB_PATH"] = str(Path(_TMP) / "test.db")

from db import db  # noqa: E402
from ingest import sprout_profiles as sp  # noqa: E402


def reset_db():
    path = Path(os.environ["ATTRIBUTION_DB_PATH"])
    for suffix in ("", "-wal", "-shm"):
        p = Path(str(path) + suffix)
        if p.exists():
            p.unlink()
    db.init_db()


def rec(pid, day, fc, ng):
    return {"dimensions": {"customer_profile_id": pid, "reporting_period.by(day)": day},
            "metrics": {"lifetime_snapshot.followers_count": fc, "net_follower_growth": ng}}


def test_build_row_parses_daily_and_maps_platform():
    row = sp.build_row(rec(7540728, "2026-06-08", 11682482, 3273),
                       {"id": "7540728", "network": "fb_instagram_account", "name": "Founder Pr-I-Me"})
    assert row["profile_id"] == "7540728" and row["captured_at"] == "2026-06-08", row
    assert row["platform"] == "instagram", row              # fb_instagram_account -> instagram
    assert row["followers_count"] == 11682482 and row["net_follower_growth"] == 3273, row
    assert row["source_system"] == "sprout" and row["handle"] == "Founder Pr-I-Me", row
    print("  ok: daily record parses; network maps to platform")


def test_build_row_youtube_null_net_growth():
    row = sp.build_row(rec(7540946, "2026-06-08", 4830000, None),
                       {"id": "7540946", "network": "youtube", "name": "FounderHQ"})
    assert row["followers_count"] == 4830000, row
    assert row["net_follower_growth"] is None, "YouTube reports no net growth -> NULL, not a crash"
    assert row["platform"] == "youtube", row
    print("  ok: YouTube null net_follower_growth -> None (followers_count still captured)")


def test_build_row_no_day_returns_none():
    assert sp.build_row({"dimensions": {}, "metrics": {}},
                        {"id": "1", "network": "twitter", "name": "x"}) is None
    print("  ok: a record with no reporting day is skipped (None)")


def test_upsert_is_idempotent_per_day():
    reset_db()
    conn = db.get_connection()
    try:
        r = sp.build_row(rec(7540728, "2026-06-08", 11682482, 3273),
                         {"id": "7540728", "network": "fb_instagram_account", "name": "IG"})
        sp._upsert(conn, r)
        # same day re-synced with a corrected value -> UPDATE, not a second row
        r2 = dict(r, followers_count=11682999, net_follower_growth=3300)
        sp._upsert(conn, r2)
        conn.commit()
        rows = conn.execute(
            "SELECT followers_count, net_follower_growth FROM profile_metrics "
            "WHERE profile_id='7540728' AND captured_at='2026-06-08'").fetchall()
        assert len(rows) == 1, f"one row per profile per day: {len(rows)}"
        assert rows[0]["followers_count"] == 11682999 and rows[0]["net_follower_growth"] == 3300, rows[0]
    finally:
        conn.close()
    print("  ok: per-day upsert is idempotent (re-run refreshes, never duplicates)")


def main() -> int:
    tests = [
        test_build_row_parses_daily_and_maps_platform,
        test_build_row_youtube_null_net_growth,
        test_build_row_no_day_returns_none,
        test_upsert_is_idempotent_per_day,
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

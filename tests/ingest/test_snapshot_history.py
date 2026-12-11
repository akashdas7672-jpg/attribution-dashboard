"""Tests for the incremental metric-snapshot foundation (momentum capture).

No network, no pytest. Run directly:
    ./.venv/bin/python tests/ingest/test_snapshot_history.py

Covers the three behaviours that make a metric time series accrue correctly:
  1. day_anchor() -> midnight-UTC ISO (the day-anchored captured_at / velocity axis),
     including conversion of a non-UTC datetime.
  2. build_plan() routes the day-anchored captured_at to post_metrics while keeping
     the exact wall-clock as posts.ingested_at (audit), and defaults ingested_at to
     captured_at when omitted (backwards-compatible 3-arg call).
  3. _insert_metrics() is DO UPDATE, not DO NOTHING: a same-day re-run REFRESHES that
     day's row (idempotent, no duplicate, latest value wins); a new day APPENDS.
  4. v_post_metrics_velocity is Δt-AWARE: a 2-day gap yields delta/2 per-day, never
     delta/1 — so a missed day lowers resolution, not correctness. Single-snapshot
     posts are absent (no velocity until >= 2 points).
"""

from __future__ import annotations

import os
import sys
import tempfile
from datetime import datetime, timezone, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

_TMP = tempfile.mkdtemp(prefix="snapshot_hist_test_")
os.environ["ATTRIBUTION_DB_PATH"] = str(Path(_TMP) / "test.db")
os.environ.setdefault("SPROUT_API_TOKEN", "test-token")
os.environ.setdefault("SPROUT_CUSTOMER_ID", "2829409")

from db import db  # noqa: E402
from ingest import sprout  # noqa: E402

PROFILE = {"id": "7539099", "network": "facebook", "name": "Alt FB", "link": ""}


def make_record(impr: int, views: int) -> dict:
    """One canned Sprout analytics record with controllable lifetime metrics."""
    return {
        "guid": "p:133191284_122112140001",
        "perma_link": "https://www.facebook.com/reel/339999999027/",
        "text": "#founderhq",
        "post_type": "FACEBOOK_REEL",
        "network": "FACEBOOK",
        "created_time": "2026-06-02T15:03:19Z",
        "metrics": {"lifetime.impressions": impr, "lifetime.video_views": views},
    }


def reset_db():
    path = Path(os.environ["ATTRIBUTION_DB_PATH"])
    if path.exists():
        path.unlink()
    db.init_db()


def fetch_one(query, params=()):
    conn = db.get_connection()
    try:
        row = conn.execute(query, params).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def count(query, params=()):
    conn = db.get_connection()
    try:
        return conn.execute(query, params).fetchone()[0]
    finally:
        conn.close()


# --------------------------------------------------------------------------- #
def test_day_anchor_midnight_utc():
    # Late-evening UTC -> same date at midnight.
    dt = datetime(2026, 6, 7, 23, 26, 5, 264415, tzinfo=timezone.utc)
    assert sprout.day_anchor(dt) == "2026-06-07T00:00:00+00:00", sprout.day_anchor(dt)
    # A non-UTC datetime is converted to UTC first, THEN anchored to its UTC date.
    est = timezone(timedelta(hours=-5))
    dt2 = datetime(2026, 6, 7, 22, 0, 0, tzinfo=est)  # = 2026-06-08T03:00Z
    assert sprout.day_anchor(dt2) == "2026-06-08T00:00:00+00:00", sprout.day_anchor(dt2)
    print("  ok: day_anchor -> midnight-UTC of the UTC date (tz-converted)")


def test_captured_at_and_ingested_at_separate():
    reset_db()
    cap = "2026-06-07T00:00:00+00:00"
    ing = "2026-06-07T04:00:01.5+00:00"
    plan = sprout.build_plan(make_record(100, 40), PROFILE, cap, ing)
    assert plan["metrics"]["captured_at"] == cap, "metrics use the day-anchored captured_at"
    assert plan["post"]["ingested_at"] == ing, "post records the exact wall-clock ingested_at"
    # 3-arg call (backwards-compatible): ingested_at defaults to captured_at.
    plan3 = sprout.build_plan(make_record(100, 40), PROFILE, cap)
    assert plan3["post"]["ingested_at"] == cap, "ingested_at defaults to captured_at when omitted"
    print("  ok: captured_at is day-anchored; ingested_at is the exact run time (defaults to captured_at)")


def test_same_day_rerun_refreshes_not_duplicates():
    reset_db()
    cap = "2026-06-07T00:00:00+00:00"
    conn = db.get_connection()
    try:
        # Morning run: impressions=100.
        sprout.write_plan(conn, sprout.build_plan(make_record(100, 40), PROFILE, cap))
        # Evening re-run, SAME day, higher lifetime numbers: impressions=160.
        sprout.write_plan(conn, sprout.build_plan(make_record(160, 70), PROFILE, cap))
        conn.commit()
        post_id = sprout.build_plan(make_record(160, 70), PROFILE, cap)["post_id"]
        rows = conn.execute(
            "SELECT impressions, views FROM post_metrics WHERE post_id=? AND captured_at=?",
            (post_id, cap),
        ).fetchall()
        assert len(rows) == 1, f"same day must hold exactly ONE row, got {len(rows)}"
        assert rows[0]["impressions"] == 160, "DO UPDATE must refresh to the latest value (160), not keep 100"
        assert rows[0]["views"] == 70, "all metric columns refresh on a same-day re-run"
    finally:
        conn.close()
    print("  ok: same-day re-run refreshes the day's row (DO UPDATE), no duplicate, latest wins")


def test_new_day_appends_snapshot():
    reset_db()
    conn = db.get_connection()
    try:
        sprout.write_plan(conn, sprout.build_plan(make_record(100, 40), PROFILE, "2026-06-07T00:00:00+00:00"))
        sprout.write_plan(conn, sprout.build_plan(make_record(160, 70), PROFILE, "2026-06-08T00:00:00+00:00"))
        conn.commit()
        post_id = sprout.build_plan(make_record(160, 70), PROFILE, "2026-06-08T00:00:00+00:00")["post_id"]
        assert count("SELECT COUNT(*) FROM post_metrics WHERE post_id=?", (post_id,)) == 2, \
            "a new day must APPEND a second snapshot (the time series grows)"
    finally:
        conn.close()
    print("  ok: a new day appends a second snapshot (history accrues)")


def test_velocity_view_is_dt_aware():
    reset_db()
    conn = db.get_connection()
    try:
        conn.execute("INSERT INTO content(content_id, origin) VALUES('c1','sprout')")
        conn.execute(
            "INSERT INTO posts(post_id, content_id, platform, handle_type, source) "
            "VALUES('yt:vid1','c1','youtube','alt','sprout')"
        )
        # Two snapshots TWO DAYS apart (a missed middle day): impressions 100->160,
        # views 40->70, reach 80->110. Correct per-day rate must divide by 2, not 1.
        conn.execute(
            "INSERT INTO post_metrics(post_id, captured_at, source_system, impressions, views, reach, engagements) "
            "VALUES('yt:vid1','2026-06-01T00:00:00+00:00','sprout',100,40,80,10)"
        )
        conn.execute(
            "INSERT INTO post_metrics(post_id, captured_at, source_system, impressions, views, reach, engagements) "
            "VALUES('yt:vid1','2026-06-03T00:00:00+00:00','sprout',160,70,110,25)"
        )
        # A second post with only ONE snapshot -> must NOT appear (no velocity yet).
        conn.execute("INSERT INTO content(content_id, origin) VALUES('c2','sprout')")
        conn.execute(
            "INSERT INTO posts(post_id, content_id, platform, handle_type, source) "
            "VALUES('yt:vid2','c2','youtube','alt','sprout')"
        )
        conn.execute(
            "INSERT INTO post_metrics(post_id, captured_at, source_system, impressions, views, reach) "
            "VALUES('yt:vid2','2026-06-03T00:00:00+00:00','sprout',500,200,400)"
        )
        conn.commit()

        v = fetch_one("SELECT * FROM v_post_metrics_velocity WHERE post_id='yt:vid1'")
        assert v is not None, "a post with 2 snapshots must appear in the velocity view"
        assert v["interval_days"] == 2.0, f"interval must be the ACTUAL 2 days: {v['interval_days']}"
        assert v["d_impressions"] == 60 and v["d_views"] == 30 and v["d_reach"] == 30, v
        # The Δt-aware crux: rate = delta / 2, NOT delta / 1.
        assert v["impressions_per_day"] == 30.0, f"impr/day must be 60/2=30, not 60: {v['impressions_per_day']}"
        assert v["views_per_day"] == 15.0, f"views/day must be 30/2=15, not 30: {v['views_per_day']}"
        assert v["reach_per_day"] == 15.0, v["reach_per_day"]

        assert fetch_one("SELECT * FROM v_post_metrics_velocity WHERE post_id='yt:vid2'") is None, \
            "a single-snapshot post must be absent (no velocity until >= 2 points)"
    finally:
        conn.close()
    print("  ok: velocity view is Δt-aware (rate=delta/elapsed-days); single-snapshot posts excluded")


def main() -> int:
    tests = [
        test_day_anchor_midnight_utc,
        test_captured_at_and_ingested_at_separate,
        test_same_day_rerun_refreshes_not_duplicates,
        test_new_day_appends_snapshot,
        test_velocity_view_is_dt_aware,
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

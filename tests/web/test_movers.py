"""Tests for /api/movers — the Overview "Live post highlights" tiles.

⚠️ REWRITTEN 2026-09-25. The tiles used to be "fastest climber" (biggest views
gain among VIDEO) and "sleeper climbing" (biggest impressions gain among
NON-video), both read from SPROUT snapshots. Two problems: the headline "what
moved" numbers could not be reconciled with any other figure on a dashboard that
had moved to A.I.R.; and once views and impressions became one metric the two
tiles were the same ranking over two format subsets, neither of them an anomaly
detector — "biggest absolute gain" is almost always the biggest account's newest
post.

Now: the series is A.I.R.'s own daily capture (`source_system='air'`), and each
post is measured against ITSELF.
  * BREAKING OUT   — post <= 7 days old, by absolute views gained.
  * RE-ACCELERATING — post >= 14 days old whose latest interval runs >= 3x its
    OWN prior daily average, over a 25,000-view floor, with >= 4 snapshots of
    history so "its own average" means something.

No network, no pytest. Run directly:
    ./.venv/bin/python tests/web/test_movers.py

Builds a synthetic 2-snapshot DB (temp via ATTRIBUTION_DB_PATH) and calls the REAL
web.api.movers() so the whole path runs: v_post_metrics_velocity -> Δt-aware rates ->
format-aware mover selection -> real 1M-crossing detection. Covers:
  1. interval/snapshot metadata (interval_days = ACTUAL elapsed days, not assumed 1).
  2. breaking-out ranked by real views growth; the biggest young climber wins.
  3. re-accelerating requires age + multiple + floor + history, all four.
  4. negative (revised-down) movement excluded.
  5. crossed_1m = posts that ACTUALLY passed 1M in-interval; a post already >1M both
     times is NOT a crossing.
  6. replies excluded by default, included with include_replies=True.
  7. platform filter scopes the cards.
  8. <2 snapshots -> empty movers + interval_days None (honest degrade, no fabrication).
"""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

_TMP = tempfile.mkdtemp(prefix="movers_test_")
os.environ["ATTRIBUTION_DB_PATH"] = str(Path(_TMP) / "test.db")

from db import db  # noqa: E402
from web import api  # noqa: E402

# RELATIVE to now, because /api/movers reads a TRAILING window
# (api.MOVERS_HISTORY_DAYS) — fixed calendar dates silently age out of it and the
# whole fixture goes empty, which is how this file first broke.
from datetime import datetime, timedelta, timezone  # noqa: E402


def _ago(days: float) -> str:
    return (datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
            - timedelta(days=days)).isoformat(timespec="seconds")


S2 = _ago(0)      # latest capture
S1 = _ago(3)      # 3 days before S2
YOUNG = _ago(3)   # 3 days old at S2  -> inside the BREAKOUT window
OLD = _ago(64)    # 64 days old at S2 -> eligible to RE-ACCELERATE


def reset_db():
    path = Path(os.environ["ATTRIBUTION_DB_PATH"])
    for suffix in ("", "-wal", "-shm"):
        p = Path(str(path) + suffix)
        if p.exists():
            p.unlink()
    db.init_db()


def add_post(conn, post_id, platform, fmt, published_at=None):
    # published_at is load-bearing now: both tiles gate on the post's AGE at the
    # latest capture. A row without one can never qualify for either.
    conn.execute(
        "INSERT INTO posts(post_id, content_id, platform, handle, handle_type, post_format, "
        "source, published_at) VALUES(?, NULL, ?, ?, 'alt', ?, 'air', ?)",
        (post_id, platform, f"@{post_id}", fmt, published_at or YOUNG),
    )


def add_metric(conn, post_id, cap, *, views=None, impressions=None):
    conn.execute(
        "INSERT INTO post_metrics(post_id, captured_at, source_system, views, impressions) "
        "VALUES(?, ?, 'air', ?, ?)",
        (post_id, cap, views, impressions),
    )


def seed_two_snapshots():
    reset_db()
    conn = db.get_connection()
    # video posts (ranked by views); static posts (ranked by impressions)
    add_post(conn, "A", "tiktok", "TIKTOK_VIDEO")        # top video mover: +1200 views
    add_post(conn, "B", "youtube", "YOUTUBE_SHORT")      # small video mover: +100
    add_post(conn, "C", "instagram", "INSTAGRAM_MEDIA")  # young static: views growth
    add_post(conn, "D", "threads", "THREADS_POST")       # FLAT: +0 -> excluded
    # R: OLD post, 4 snapshots of a slow baseline, then a surge -> RE-ACCELERATING
    add_post(conn, "R", "youtube", "YOUTUBE_VIDEO", published_at=OLD)
    # S: OLD and surging by MULTIPLE, but under the absolute floor -> excluded
    add_post(conn, "S", "youtube", "YOUTUBE_VIDEO", published_at=OLD)
    # T: OLD, big gain, but only a NORMAL multiple of its own baseline -> excluded
    add_post(conn, "T", "youtube", "YOUTUBE_VIDEO", published_at=OLD)
    add_post(conn, "E", "facebook", "FACEBOOK_REEL")     # crosses 1M: 900k -> 1.1M
    add_post(conn, "F", "tiktok", "TIKTOK_VIDEO")        # already >1M both -> NOT a crossing
    add_post(conn, "G", "instagram", "INSTAGRAM_REEL")   # NEGATIVE (revised down) -> excluded
    add_post(conn, "H", "x", "TWITTER_REPLY")            # reply: excluded by default

    # Deltas chosen so the top PURE mover (A, +790k, stays <1M) is DISTINCT from the
    # only real 1M crossing (E, 900k->1.1M, +200k) — lets us test ranking and crossing
    # detection independently.
    rows = [
        ("A", 10_000, 800_000),          # top video mover: +790k views, never crosses 1M
        ("B", 500, 600),                 # small video mover: +100
        ("E", 900_000, 1_100_000),       # crosses 1M (+200k)
        ("F", 2_000_000, 2_050_000),     # already >1M at both -> NOT a crossing
        ("G", 5000, 4000),               # NEGATIVE views delta -> excluded from movers
    ]
    for pid, v1, v2 in rows:
        add_metric(conn, pid, S1, views=v1)
        add_metric(conn, pid, S2, views=v2)
    for pid, i1, i2 in [("C", 1000, 7000), ("D", 200, 200), ("H", 100, 10000)]:
        add_metric(conn, pid, S1, views=i1)
        add_metric(conn, pid, S2, views=i2)

    # The re-acceleration fixtures need HISTORY: four captures, so "its own
    # average" is computed over the three intervals before the latest one.
    H0, H1, H2 = _ago(13), _ago(10), _ago(7)
    # R: baseline 1,000/day over 6 days, then +90,000 in 3 days = 30,000/day (30x, over floor)
    for cap, v in ((H0, 100_000), (H1, 103_000), (H2, 106_000), (S1, 106_000), (S2, 196_000)):
        add_metric(conn, "R", cap, views=v)
    # S: same 30x shape but tiny absolute numbers -> under REACCEL_MIN_GAIN
    for cap, v in ((H0, 100), (H1, 130), (H2, 160), (S1, 160), (S2, 1_060)):
        add_metric(conn, "S", cap, views=v)
    # T: a big +60,000 gain, but its baseline is already 20,000/day -> only ~1x
    for cap, v in ((H0, 100_000), (H1, 160_000), (H2, 220_000), (S1, 280_000), (S2, 340_000)):
        add_metric(conn, "T", cap, views=v)
    conn.commit()
    conn.close()


def ids(lst):
    return [m["post_id"] for m in lst]


# --------------------------------------------------------------------------- #
def test_interval_and_metadata():
    seed_two_snapshots()
    r = api.movers(platform=None, include_replies=False, limit=10)
    # 5 distinct capture times in the fixture (the re-acceleration history adds
    # three); the INTERVAL is still the gap between the latest two.
    assert r["snapshots"] == 5, r["snapshots"]
    assert r["interval_days"] == 3.0, f"interval must be the ACTUAL 3 days: {r['interval_days']}"
    assert r["as_of"] == S2 and r["prev_as_of"] == S1, r
    print("  ok: snapshots=2, interval_days=3.0 (real elapsed), as_of/prev_as_of correct")


def test_breaking_out_ranked_by_real_growth():
    seed_two_snapshots()
    r = api.movers(platform=None, include_replies=False, limit=10)
    v = r["movers_video"]
    assert ids(v)[0] == "A", f"biggest young climber (A, +790k) must rank first: {ids(v)}"
    top = v[0]
    assert top["prev"] == 10000 and top["cur"] == 800000 and top["delta"] == 790000, top
    assert top["per_day"] == 263333.33, f"per_day must be 790000/3=263333.33, not 790000: {top['per_day']}"
    assert "G" not in ids(v), "negative (revised-down) movement must be excluded"
    print("  ok: video movers ranked by real views growth; per_day Δt-aware; negatives excluded")


def test_reaccelerating_needs_age_multiple_floor_and_history():
    """All four gates, each proved by a fixture that fails exactly one of them."""
    seed_two_snapshots()
    r = api.movers(platform=None, include_replies=False, limit=10)
    got = ids(r["movers_static"])
    assert got == ["R"], f"only R re-accelerates: {got}"
    # S surges by the same MULTIPLE but gains ~900 views — under the floor.
    assert "S" not in got, "a 30x surge on tiny numbers must not win a dashboard tile"
    # T gains +60,000 but that IS its normal rate — big, not surprising.
    assert "T" not in got, "a big gain at the post's own usual rate is not an anomaly"
    # A young post is not a 'second wind' however fast it grows.
    assert "A" not in got, "a 3-day-old post cannot re-accelerate"
    top = r["movers_static"][0]
    assert top["delta"] == 90_000, top
    # baseline = (106,000 - 100,000) / 10 days of history = 600/day
    assert top["baseline_per_day"] == 600.0, f"its own prior average: {top}"
    # latest interval = 90,000 / 3 days = 30,000/day -> 50x that baseline
    assert top["multiple"] == 50.0, f"50x its own baseline: {top}"
    print("  ok: re-accelerating gates on age + multiple + absolute floor + history")


def test_breaking_out_is_young_posts_only():
    seed_two_snapshots()
    r = api.movers(platform=None, include_replies=False, limit=10)
    v = ids(r["movers_video"])
    assert "R" not in v and "T" not in v, f"old posts are not 'breaking out': {v}"
    assert "H" not in v, "reply must be excluded by default"
    r2 = api.movers(platform=None, include_replies=True, limit=10)
    assert "H" in ids(r2["movers_video"]), "reply appears when include_replies=True"
    print("  ok: breaking out is first-week posts only; replies respect the toggle")


def test_crossed_1m_is_real_in_interval():
    seed_two_snapshots()
    r = api.movers(platform=None, include_replies=False, limit=10)
    c = ids(r["crossed_1m"])
    assert "E" in c, "E (900k -> 1.1M) actually crossed 1M and must be present"
    assert "F" not in c, "F (already >1M at both snapshots) did NOT cross — must be absent"
    assert "A" not in c, "A (10k -> 800k) never reached 1M — must NOT be a crossing"
    assert r["crossed_1m_count"] == 1, f"exactly one real crossing: {r['crossed_1m_count']}"
    print("  ok: crossed_1m = real in-interval crossings only (E in, F out)")


def test_platform_filter_scopes_cards():
    seed_two_snapshots()
    r = api.movers(platform="tiktok", include_replies=False, limit=10)
    assert set(ids(r["movers_video"])) <= {"A", "F"}, ids(r["movers_video"])
    assert ids(r["movers_video"])[0] == "A", "A is the top tiktok video mover"
    assert r["movers_static"] == [], "no tiktok re-accelerators in this fixture"
    print("  ok: platform filter scopes movers to that platform")


def test_single_snapshot_degrades_without_fabricating():
    reset_db()
    conn = db.get_connection()
    add_post(conn, "A", "tiktok", "TIKTOK_VIDEO")
    add_metric(conn, "A", S1, views=100)   # ONLY one snapshot
    conn.commit(); conn.close()
    r = api.movers(platform=None, include_replies=False, limit=10)
    assert r["snapshots"] == 1, r["snapshots"]
    assert r["interval_days"] is None, "no interval with <2 snapshots"
    assert r["movers_video"] == [] and r["movers_static"] == [] and r["crossed_1m"] == [], r
    print("  ok: <2 snapshots -> empty movers + interval_days None (honest degrade)")


def main() -> int:
    tests = [
        test_interval_and_metadata,
        test_breaking_out_ranked_by_real_growth,
        test_breaking_out_is_young_posts_only,
        test_reaccelerating_needs_age_multiple_floor_and_history,
        test_crossed_1m_is_real_in_interval,
        test_platform_filter_scopes_cards,
        test_single_snapshot_degrades_without_fabricating,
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

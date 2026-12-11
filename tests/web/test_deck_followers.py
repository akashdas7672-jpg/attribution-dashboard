"""Tests for the deck's auto Followers (slide 1) + WoW Followers % (slide 8) — Part B.

No network, no pytest. Run directly:
    ./.venv/bin/python tests/web/test_deck_followers.py

Covers:
  1. snapshot-diff WoW % from the daily followers_count series (deck._followers).
  2. the YouTube path: works even though net_follower_growth is null (uses followers_count).
  3. at-or-before tolerance (a missing exact boundary day uses the latest earlier day).
  4. DEGRADE (the hard condition): /api/deck renders fine — never 500s — when profile_metrics
     is EMPTY or ABSENT (pre-ingest / pre-migration DB); manual ?followers= still works.
  5. All-Platforms returns None (aggregation deferred).
  6. build_token_values fills `followers` + `wow_followers` from the payload (manual override wins).
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

_TMP = tempfile.mkdtemp(prefix="deck_followers_test_")
os.environ["ATTRIBUTION_DB_PATH"] = str(Path(_TMP) / "test.db")

from fastapi.testclient import TestClient  # noqa: E402
from db import db  # noqa: E402
from web import api, deck  # noqa: E402
from web import deck_generate as gen  # noqa: E402

client = TestClient(api.app)

IG = "7540728"   # deck.MAIN_PROFILE_BY_PLATFORM["instagram"]
YT = "7540946"   # deck.MAIN_PROFILE_BY_PLATFORM["youtube"]


def reset_db():
    path = Path(os.environ["ATTRIBUTION_DB_PATH"])
    for suffix in ("", "-wal", "-shm"):
        p = Path(str(path) + suffix)
        if p.exists():
            p.unlink()
    db.init_db()


def add_day(conn, pid, day, fc, ng=None, platform="instagram", handle="main"):
    conn.execute(
        "INSERT INTO profile_metrics(profile_id, captured_at, source_system, platform, handle, "
        "followers_count, net_follower_growth) VALUES(?,?, 'sprout', ?,?,?,?)",
        (pid, day, platform, handle, fc, ng))


def add_min_post(conn):
    """One main-handle IG post so /api/deck assembles a real week (content_id NULL -> no FK)."""
    conn.execute(
        "INSERT INTO posts(post_id, content_id, platform, handle, handle_type, post_format, "
        "source, published_at) VALUES('p1',NULL,'instagram','FounderHQ','main','INSTAGRAM_MEDIA',"
        "'sprout','2026-06-21')")
    conn.execute("INSERT INTO post_metrics(post_id, captured_at, source_system, impressions, reach) "
                 "VALUES('p1','2026-06-22','sprout',1000,500)")


# --------------------------------------------------------------------------- #
def test_snapshot_diff_instagram():
    reset_db()
    conn = db.get_connection()
    try:
        add_day(conn, IG, "2026-06-14", 11_700_000)
        add_day(conn, IG, "2026-06-21", 11_730_000)
        conn.commit()
        fb = deck._followers(conn, "instagram", "2026-06-21", "2026-06-14")
        assert fb and fb["current"] == 11_730_000 and fb["prior"] == 11_700_000, fb
        # (11730000-11700000)/11700000*100 = 0.2564 -> 0.26
        assert fb["pct"] == 0.26, fb["pct"]
        assert fb["delta"] == 30_000 and fb["source"] == "sprout_profiles", fb
    finally:
        conn.close()
    print("  ok: WoW Followers % from the followers_count snapshot diff (+0.26%)")


def test_youtube_null_net_growth_still_computes():
    reset_db()
    conn = db.get_connection()
    try:
        # net_follower_growth is NULL on YouTube — the snapshot diff must still work.
        add_day(conn, YT, "2026-06-14", 4_800_000, ng=None, platform="youtube")
        add_day(conn, YT, "2026-06-21", 4_820_000, ng=None, platform="youtube")
        conn.commit()
        fb = deck._followers(conn, "youtube", "2026-06-21", "2026-06-14")
        assert fb and fb["current"] == 4_820_000, fb
        assert fb["pct"] == 0.42, fb["pct"]   # 20000/4800000 = 0.4166 -> 0.42
    finally:
        conn.close()
    print("  ok: YouTube WoW % computes from followers_count despite null net growth")


def test_at_or_before_tolerance():
    reset_db()
    conn = db.get_connection()
    try:
        # no exact 06-21 row; the latest <= boundary (06-20) is used.
        add_day(conn, IG, "2026-06-14", 11_700_000)
        add_day(conn, IG, "2026-06-20", 11_728_000)
        conn.commit()
        fb = deck._followers(conn, "instagram", "2026-06-21", "2026-06-14")
        assert fb and fb["current"] == 11_728_000, f"should use latest <= week_end: {fb}"
    finally:
        conn.close()
    print("  ok: a missing exact boundary day falls back to the latest earlier snapshot")


def test_deck_renders_with_empty_profile_metrics():
    # HARD CONDITION: deck must NOT 500 with an EMPTY profile_metrics; followers degrade to null.
    reset_db()
    conn = db.get_connection()
    add_min_post(conn)
    conn.commit()
    conn.close()
    r = client.get("/api/deck", params={"platform": "instagram"})
    assert r.status_code == 200, f"deck must render on empty profile_metrics: {r.status_code} {r.text[:200]}"
    body = r.json()
    assert body["title"]["followers"] is None, body["title"]
    assert body["wow"].get("followers") is None, body["wow"].get("followers")
    # manual override still works
    r2 = client.get("/api/deck", params={"platform": "instagram", "followers": 11500000})
    assert r2.status_code == 200 and r2.json()["title"]["followers"] == 11500000, r2.json()["title"]
    assert r2.json()["title"]["followers_source"] == "manual"
    print("  ok: empty profile_metrics -> deck renders (no 500), followers null, manual override works")


def test_deck_renders_with_absent_table():
    # HARD CONDITION (pre-migration shape): profile_metrics table missing entirely.
    reset_db()
    conn = db.get_connection()
    add_min_post(conn)
    conn.execute("DROP TABLE profile_metrics")
    conn.commit()
    conn.close()
    r = client.get("/api/deck", params={"platform": "instagram"})
    assert r.status_code == 200, f"absent table must degrade, not 500: {r.status_code} {r.text[:200]}"
    assert r.json()["title"]["followers"] is None
    print("  ok: ABSENT profile_metrics table -> deck still renders (degrade-safe probe)")


def test_all_platforms_followers_deferred():
    reset_db()
    conn = db.get_connection()
    add_day(conn, IG, "2026-06-21", 11_730_000)
    conn.commit()
    try:
        assert deck._followers(conn, None, "2026-06-21", "2026-06-14") is None, "All-Platforms deferred -> None"
    finally:
        conn.close()
    print("  ok: All-Platforms followers aggregation is deferred (returns None)")


def test_build_token_values_followers():
    d = {"platform_label": "Instagram", "week_start": "2026-06-15", "week_end": "2026-06-21",
         "title": {"followers": 11_730_000},
         "wow": {"followers": {"current": 11_730_000, "prior": 11_700_000, "delta": 30_000, "pct": 0.26},
                 "reach": {"pct": 1.2}, "impressions": {"pct": 3.4}, "interactions": {"pct": -0.5}}}
    v = gen.build_token_values(d, {})
    assert v["followers"] == "11.7M", v["followers"]
    assert v["wow_followers"] == "+0.26%", v["wow_followers"]
    # manual override wins
    v2 = gen.build_token_values(d, {"wow_followers": "+9.9%"})
    assert v2["wow_followers"] == "+9.9%", v2["wow_followers"]
    # no followers data at all: the slide-1 count blanks, and the slide-8 WoW figure ships
    # as the em-dash no-data blank (its furniture reads "Followers: {{wow_followers}}").
    v3 = gen.build_token_values({"title": {}, "wow": {}}, {})
    assert v3["followers"] == "" and v3["wow_followers"] == "—", v3
    print("  ok: tokens fill from payload (followers 11.7M, +0.26%); manual wins; honest blanks when absent")


def main() -> int:
    tests = [
        test_snapshot_diff_instagram,
        test_youtube_null_net_growth_still_computes,
        test_at_or_before_tolerance,
        test_deck_renders_with_empty_profile_metrics,
        test_deck_renders_with_absent_table,
        test_all_platforms_followers_deferred,
        test_build_token_values_followers,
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

"""Tests for web/deck_sentinels.py — the pre-generation accuracy guard.

No network, no pytest. Run directly:
    ./.venv/bin/python tests/web/test_deck_sentinels.py

Builds a synthetic one-platform week (temp DB via ATTRIBUTION_DB_PATH), assembles the REAL
deck + trends payloads through the endpoints, and proves:
  1. AGREEMENT: the real pipeline passes the independent sentinel recount (returns the
     checked count; nothing raised) — the end-to-end integration the guard exists for.
  2. Each doctored number REFUSES with an error NAMING the number and both values:
     posts count / top-reel views / account views / the 10-week prior-week cell /
     followers / a drifted 10-week window.
  3. SKIP semantics: "no data on both sides" is a degrade, not drift (no raise), and the
     manual-followers override is never second-guessed.
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

_TMP = tempfile.mkdtemp(prefix="deck_sentinel_test_")
# The fixtures live in June 2026; pin the deck's TODAY so the selector window and the
# default week are stable whenever the suite runs (web.deck.deck_today).
os.environ["PULSE_TODAY"] = "2026-06-24"
os.environ["ATTRIBUTION_DB_PATH"] = str(Path(_TMP) / "test.db")

from fastapi.testclient import TestClient  # noqa: E402

from db import db  # noqa: E402
from web import api  # noqa: E402  — registers /api/deck + /api/deck/trends
from web import deck_sentinels as ds  # noqa: E402

client = TestClient(api.app)

# A COMPLETE past team week (Sun–Sat): Jun 14–20 2026 = 2026-W25.
WEEK, W_START, W_END = "2026-W25", "2026-06-14", "2026-06-20"
CAP = "2026-06-21T00:00:00+00:00"
MAIN = "FounderHQ"                       # flagship + main handle
IG_PID = "7540728"                     # the sentinel module's own inlined profile id


def build_fixture():
    path = Path(os.environ["ATTRIBUTION_DB_PATH"])
    for suffix in ("", "-wal", "-shm"):
        p = Path(str(path) + suffix)
        if p.exists():
            p.unlink()
    db.init_db()
    conn = db.get_connection()
    # Three flagship IG posts in-window: two reels + one static.
    # reel:1 clears the sentinel's restated Top-Reels benchmark (>= 800K reach); reel:2 sits
    # under it deliberately (the sentinel must ignore it exactly like the slide does).
    rows = [
        ("ig:reel:1", "INSTAGRAM_REEL", "2026-06-15T10:00:00+00:00", 500_000, 900_000),
        ("ig:reel:2", "INSTAGRAM_REEL", "2026-06-16T10:00:00+00:00", 120_000, 90_000),
        ("ig:static:1", "INSTAGRAM_MEDIA", "2026-06-17T10:00:00+00:00", None, 400_000),
    ]
    for pid, fmt, pub, views, reach in rows:
        conn.execute(
            "INSERT INTO posts(post_id, platform, handle, handle_type, post_format, source, "
            "published_at) VALUES(?, 'instagram', ?, 'main', ?, 'sprout', ?)",
            (pid, MAIN, fmt, pub))
        conn.execute(
            "INSERT INTO post_metrics(post_id, captured_at, source_system, views, impressions, "
            "reach, engagements) VALUES(?,?, 'sprout', ?, ?, ?, 100)",
            (pid, CAP, views, reach and reach * 2, reach))
    # Account-level dailies for the week (views basis) + a followers snapshot.
    for i in range(7):
        day = f"2026-06-{14 + i:02d}"
        conn.execute(
            "INSERT INTO profile_metrics(profile_id, captured_at, source_system, impressions, "
            "engagements, followers_count) VALUES(?, ?, 'sprout', 1000, 50, ?)",
            (IG_PID, day, 11_000_000 + i))
    conn.commit()
    conn.close()


def assemble():
    deck = client.get("/api/deck", params={"platform": "instagram", "week": WEEK}).json()
    trends = client.get("/api/deck/trends",
                        params={"platform": "instagram", "week": WEEK}).json()
    assert deck["week"] == WEEK and deck["week_start"] == W_START, deck.get("week")
    return deck, trends


def _verify(deck, trends):
    conn = db.get_connection()
    try:
        return ds.verify(conn, deck, trends)
    finally:
        conn.close()


def _expect_refusal(deck, trends, *needles):
    try:
        _verify(deck, trends)
    except ds.DeckSentinelMismatch as exc:
        msg = str(exc)
        for needle in needles:
            assert needle in msg, f"refusal must name it ({needle!r} missing): {msg}"
        assert "NOT generated" in msg, msg
        return msg
    raise AssertionError(f"expected DeckSentinelMismatch naming {needles}")


def test_agreement_real_pipeline_passes():
    deck, trends = assemble()
    checked = _verify(deck, trends)
    # posts + top reel + account views + followers check; the 10-week prior cell may skip
    # (no dailies before the week) but the window assertion still ran.
    assert checked >= 4, f"expected >=4 sentinels checked, got {checked}"
    print(f"  ok: the real pipeline passes the independent recount ({checked} sentinels)")


def test_doctored_posts_count_refused():
    deck, trends = assemble()
    deck["post_counts"]["this_week"]["posts"] += 1
    msg = _expect_refusal(deck, trends, "total posts this week (slide 2)", "4", "3")
    print("  ok: posts-count drift refused —", msg[:80], "…")


def test_doctored_reel_views_refused():
    deck, trends = assemble()
    deck["performers"]["video"]["top"][0]["views"] = 999_999
    _expect_refusal(deck, trends, "top Reel views (slide 5, #1)", "999999", "500000")
    print("  ok: top-reel-views drift refused (names both values)")


def test_doctored_account_views_refused():
    deck, trends = assemble()
    deck["wow"]["views"]["current"] = 123
    _expect_refusal(deck, trends, "account Views this week (slide 8)", "123", "7000")
    print("  ok: account-views drift refused")


def test_doctored_followers_refused_and_manual_skipped():
    deck, trends = assemble()
    assert deck["title"]["followers_source"] == "sprout_profiles", deck["title"]
    deck["title"]["followers"] = 1
    _expect_refusal(deck, trends, "total followers (slide 1)", "1", "11000006")
    # The same wrong number under a MANUAL override is the user's call — never re-checked.
    deck["title"]["followers_source"] = "manual"
    _verify(deck, trends)
    print("  ok: followers drift refused; manual override never second-guessed")


def test_doctored_trend_cell_and_window():
    deck, trends = assemble()
    if trends.get("rows"):
        # A fabricated prior-week Views cell must be caught (independent SQL says no data).
        trends["rows"][-1]["views"] = 42
        _expect_refusal(deck, trends, "prior-week Views cell (slide 9, 10-week table)", "42")
        # A drifted week window (the Sun–Sat convention broken) must be caught.
        trends["rows"][-1]["views"] = None
        trends["rows"][-1]["week_start"] = "2026-06-08"
        _expect_refusal(deck, trends, "10-week table window (slide 9)", "2026-06-07")
    print("  ok: 10-week cell fabrication + window drift both refused")


def test_no_data_platform_skips():
    # A platform with no posts/profile data: every sentinel skips (both sides None) — a
    # degrade is not drift, so an empty week must never block generating an (empty) deck.
    deck = client.get("/api/deck", params={"platform": "linkedin", "week": WEEK}).json()
    trends = client.get("/api/deck/trends",
                        params={"platform": "linkedin", "week": WEEK}).json()
    checked = _verify(deck, trends)
    assert checked <= 2, f"expected mostly skips on a no-data platform, got {checked}"
    print(f"  ok: no-data platform skips honestly ({checked} checked, nothing refused)")


def _mutate_day(sql: str, *params):
    conn = db.get_connection()
    try:
        conn.execute(sql, params)
        conn.commit()
    finally:
        conn.close()


def test_views_coverage_missing_day_refused():
    # Delete Saturday's daily row: the deck's OWN sum shrinks in lockstep with the value
    # recount (check 3 agrees with itself — the W29 failure), so only the COVERAGE twin can
    # catch it. It must refuse, naming the gap day. DB restored after.
    _mutate_day("DELETE FROM profile_metrics WHERE profile_id = ? AND captured_at = ?",
                IG_PID, W_END)
    try:
        deck, trends = assemble()
        assert deck["wow"]["views"]["current"] == 6000, deck["wow"]["views"]  # 6 days summed
        _expect_refusal(deck, trends, "account Views coverage, this week (slide 8",
                        W_END, "sprout_profiles")
        print("  ok: a missing day refuses even though the value recount agrees")
    finally:
        _mutate_day("INSERT INTO profile_metrics(profile_id, captured_at, source_system, "
                    "impressions, engagements, followers_count) "
                    "VALUES(?, ?, 'sprout', 1000, 50, 11000006)", IG_PID, W_END)


def test_views_coverage_unsettled_day_refused():
    # An unsettled tail row (the observed garbage shape: impressions NULL/0 with a real row
    # present) counts as a gap, not a quiet day. DB restored after.
    _mutate_day("UPDATE profile_metrics SET impressions = NULL WHERE profile_id = ? "
                "AND captured_at = ?", IG_PID, W_END)
    try:
        deck, trends = assemble()
        _expect_refusal(deck, trends, "account Views coverage, this week (slide 8",
                        W_END, "unsettled")
        print("  ok: a NULL-impressions (unsettled) day refuses")
    finally:
        _mutate_day("UPDATE profile_metrics SET impressions = 1000 WHERE profile_id = ? "
                    "AND captured_at = ?", IG_PID, W_END)


def test_dst_transition_week_no_false_refusal():
    """Week convention v2, DST safety: the fall-back week (Sun 2025-11-02 — America/New_York
    leaves DST that Sunday, so its UTC offset changes MID-WEEK) must verify green end to end:
    the ET-aware windows agree on membership (including a repeated-hour stamp), and the
    coverage sentinel's complete-week definition (7 date-keyed daily rows) never falsely
    refuses across the transition. DB restored after."""
    conn = db.get_connection()
    try:
        # One reel in the repeated hour (01:30 on the ET clock, EST side) + one midweek,
        # post-transition. Under a fixed -4 offset the first would misfile to 11-01.
        for pid, stamp in (("DST1", "2025-11-02T06:30:00+00:00"),
                           ("DST2", "2025-11-05T15:00:00+00:00")):
            conn.execute(
                "INSERT INTO posts(post_id, platform, handle, handle_type, post_format, source, "
                "published_at) VALUES(?, 'instagram', ?, 'main', 'INSTAGRAM_REEL', 'sprout', ?)",
                (pid, MAIN, stamp))
            conn.execute(
                "INSERT INTO post_metrics(post_id, captured_at, source_system, views, impressions, "
                "reach, engagements) VALUES(?, '2025-11-09T00:00:00+00:00', 'sprout', 900000, "
                "1800000, 850000, 100)", (pid,))
        for i in range(7):
            conn.execute(
                "INSERT INTO profile_metrics(profile_id, captured_at, source_system, impressions, "
                "engagements, followers_count) VALUES(?, ?, 'sprout', 1000, 50, 11000000)",
                (IG_PID, f"2025-11-{2 + i:02d}"))
        conn.commit()
    finally:
        conn.close()
    try:
        # The selector only offers recent weeks, so drive the PIPELINE helpers directly on
        # the DST week and hand verify() the same shapes _assemble would produce.
        from web import api as apimod  # noqa: PLC0415
        from web import deck as deckmod  # noqa: PLC0415
        s, e = "2025-11-02", "2025-11-08"
        conn = db.get_connection()
        try:
            conn.create_function("post_key", 1, apimod.post_key, deterministic=True)
            notes: list = []
            buckets = deckmod._trial_day_buckets(conn, apimod, "instagram", s, e)
            trial_ids = {r["post_id"] for reels, flag, _m in buckets.values()
                         for r in reels if r["post_id"] not in flag}
            performers = deckmod._performers(conn, apimod, "instagram", s, e, notes,
                                             reach_available=True, trial_ids=trial_ids)
            tot = deckmod._window_totals(conn, apimod, "instagram", s, e)
            acct = deckmod._account_week(conn, "instagram", s, e)
            posts_n = tot["counts"]["posts"]
            deck = {
                "platform": "instagram", "week": "2025-W45",
                "week_start": s, "week_end": e,
                "prev_week": "2025-W44",
                "prev_week_start": "2025-10-26", "prev_week_end": "2025-11-01",
                "post_counts": {"this_week": {"posts": posts_n}},
                "performers": performers,
                "wow": {"views": {"current": acct.get("views"), "prior": None}},
                "title": {},   # no followers_source -> sentinel 5 skips
            }
            assert posts_n == 2, ("both DST-week posts (incl. the repeated-hour stamp) "
                                  f"must belong to the week: {tot}")
            checked = ds.verify(conn, deck, None)   # any refusal raises — the false refusal
        finally:
            conn.close()
        assert checked >= 3, f"expected the DST week's sentinels to actually run, got {checked}"
        print(f"  ok: fall-back transition week verifies green ({checked} checks, no false refusal)")
    finally:
        conn = db.get_connection()
        try:
            conn.execute("DELETE FROM post_metrics WHERE post_id IN ('DST1','DST2')")
            conn.execute("DELETE FROM posts WHERE post_id IN ('DST1','DST2')")
            conn.execute("DELETE FROM profile_metrics WHERE captured_at BETWEEN '2025-11-02' "
                         "AND '2025-11-08'")
            conn.commit()
        finally:
            conn.close()


def main() -> int:
    build_fixture()
    tests = [
        test_agreement_real_pipeline_passes,
        test_doctored_posts_count_refused,
        test_doctored_reel_views_refused,
        test_doctored_account_views_refused,
        test_doctored_followers_refused_and_manual_skipped,
        test_doctored_trend_cell_and_window,
        test_no_data_platform_skips,
        test_views_coverage_missing_day_refused,
        test_views_coverage_unsettled_day_refused,
        test_dst_transition_week_no_false_refusal,
    ]
    failed = 0
    for t in tests:
        print(f"\n{t.__name__}:")
        try:
            t()
        except AssertionError as exc:
            failed += 1
            print(f"  FAIL: {exc}")
    print("\n" + "=" * 52)
    print("ALL PASSED" if not failed else f"{failed} TEST(S) FAILED")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())

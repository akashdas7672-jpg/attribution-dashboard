"""Tests for /api/postingboard (web/registry.py) — the weekly posting board.

The ownership lens: post -> channel -> effective owner ON THE POST'S DATE ->
per-owner per-Sun-Sat-week post count + Σ impressions. Covers the effective-dated
handover boundary, handle-beats-platform precedence, drift-tolerant handle match,
shared (concurrent) ownership, reply exclusion, the unowned bucket, the platform
filter, and pre-migration degrade. Dates are relative to today so the assertions
hold whenever the suite runs.
    ./.venv/bin/python tests/web/test_postingboard.py
"""
from __future__ import annotations

import os
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

os.environ["ATTRIBUTION_DB_PATH"] = str(Path(tempfile.mkdtemp(prefix="board_test_")) / "t.db")
os.environ["USAGE_DB_PATH"] = str(Path(tempfile.mkdtemp(prefix="usage_iso_")) / "usage.db")
for var in ("SESSION_SECRET", "GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_SECRET",
            "GOOGLE_REDIRECT_URI", "RAILWAY_ENVIRONMENT"):
    os.environ.pop(var, None)

from fastapi.testclient import TestClient  # noqa: E402

from db import db  # noqa: E402
from web.api import app  # noqa: E402
from web.deck import _week_label, _week_start  # noqa: E402

client = TestClient(app)

TODAY = datetime.now(timezone.utc).date()
WS = _week_start(TODAY)                     # current Sun-Sat week's Sunday
PREV = WS - timedelta(days=3)               # a day in the PREVIOUS week (Thursday)
CUR_LABEL = _week_label(TODAY)
PREV_LABEL = _week_label(PREV)

PEOPLE = ["alice", "bob", "carol", "dave", "emma"]

CHANNELS = [
    # (channel_id, platform, handle, kind)
    ("tiktok:winners-win", "tiktok", "Winners Win", "handle"),
    ("instagram:bright-side", "instagram", "BrightSide", "handle"),
    ("facebook:day-trading", "facebook", "Attention Economy Clips", "handle"),
    ("platform:facebook", "facebook", None, "platform"),
]

OWNERSHIP = [
    # tiktok Winners Win: alice until the day before this week, bob from this week
    ("tiktok:winners-win", "alice", (WS - timedelta(days=28)).isoformat(),
     (WS - timedelta(days=1)).isoformat()),
    ("tiktok:winners-win", "bob", WS.isoformat(), None),
    # emma co-owns it the whole time (shared channel)
    ("tiktok:winners-win", "emma", (WS - timedelta(days=28)).isoformat(), None),
    ("instagram:bright-side", "alice", (WS - timedelta(days=28)).isoformat(), None),
    ("facebook:day-trading", "dave", (WS - timedelta(days=28)).isoformat(), None),
    ("platform:facebook", "carol", (WS - timedelta(days=28)).isoformat(), None),
]

POSTS = [
    # (post_id, platform, handle, published day, post_format, impressions)
    ("p_prev", "tiktok", "Winners Win", PREV, "TIKTOK_VIDEO", 10),
    ("p_cur", "tiktok", "Winners Win", WS, "TIKTOK_VIDEO", 20),
    ("p_drift", "instagram", "Bright Side", PREV, "INSTAGRAM_REEL", 40),   # spelling drift
    ("p_fb_fallback", "facebook", "Some Random Page", PREV, "FACEBOOK_POST", 80),
    ("p_fb_handle", "facebook", "Attention Economy Clips", PREV, "FACEBOOK_POST", 160),
    ("p_unowned", "x", "Nobody Registered This", PREV, "TWEET", 320),
    ("p_reply", "tiktok", "Winners Win", WS, "TWITTER_REPLY", 640),         # excluded
]


def _setup() -> None:
    db.init_db()
    conn = db.get_connection()
    try:
        for t in ("channel_ownership", "channels", "post_metrics", "posts", "people"):
            conn.execute(f"DELETE FROM {t}")
        for pid in PEOPLE:
            conn.execute("INSERT INTO people (person_id, display_name, active) "
                         "VALUES (?,?,1)", (pid, pid.title()))
        for cid, platform, handle, kind in CHANNELS:
            conn.execute("INSERT INTO channels (channel_id, display_name, platform, "
                         "handle, kind) VALUES (?,?,?,?,?)",
                         (cid, handle or platform, platform, handle, kind))
        for cid, person, frm, to in OWNERSHIP:
            conn.execute("INSERT INTO channel_ownership (channel_id, person_id, "
                         "effective_from, effective_to) VALUES (?,?,?,?)",
                         (cid, person, frm, to))
        for pid, platform, handle, day, fmt, impressions in POSTS:
            conn.execute("INSERT INTO posts (post_id, platform, handle, source, "
                         "published_at, post_format) VALUES (?,?,?,?,?,?)",
                         (pid, platform, handle, "sprout", f"{day}T12:00:00Z", fmt))
            conn.execute("INSERT INTO post_metrics (post_id, captured_at, source_system, "
                         "impressions, views) VALUES (?,?,?,?,?)",
                         (pid, f"{day}T13:00:00Z", "sprout", impressions, impressions))
        conn.commit()
    finally:
        conn.close()


def _rows(weeks=8, platform=None):
    q = f"/api/postingboard?weeks={weeks}" + (f"&platform={platform}" if platform else "")
    r = client.get(q)
    assert r.status_code == 200, r.text
    return r.json()


def test_effective_dated_attribution_and_weeks():
    _setup()
    out = _rows()
    assert out["ready"] is True
    assert out["weeks"][0]["label"] == CUR_LABEL and out["weeks"][1]["label"] == PREV_LABEL
    by = {r["person_id"]: r for r in out["rows"]}
    # alice owned tiktok LAST week only (+ IG all along): p_prev + p_drift, nothing current
    assert by["alice"]["weeks"][PREV_LABEL] == {"posts": 2, "impressions": 50, "reported": 2}, by["alice"]
    assert CUR_LABEL not in by["alice"]["weeks"], by["alice"]
    # bob took the handover at this week's Sunday: current-week post only, reply excluded
    assert by["bob"]["weeks"] == {CUR_LABEL: {"posts": 1, "impressions": 20, "reported": 1}}, by["bob"]
    # emma co-owns throughout -> credited both weeks (shared policy: full credit each)
    assert by["emma"]["weeks"][PREV_LABEL]["posts"] == 1
    assert by["emma"]["weeks"][CUR_LABEL]["posts"] == 1
    # dave's handle-level ownership beats carol's platform fallback for that post
    assert by["dave"]["weeks"][PREV_LABEL] == {"posts": 1, "impressions": 160, "reported": 1}
    # carol (platform fallback) gets ONLY the unregistered-page post
    assert by["carol"]["weeks"][PREV_LABEL] == {"posts": 1, "impressions": 80, "reported": 1}
    # the x post reaches nobody -> unowned bucket (coverage honesty)
    assert out["unowned"][PREV_LABEL] == {"posts": 1, "impressions": 320, "reported": 1}, out["unowned"]
    # volume order (count first): dave (1 post, 160) ahead of carol (1 post, 80)
    ids = [r["person_id"] for r in out["rows"]]
    assert ids.index("dave") < ids.index("carol"), ids
    print("  ok: effective-dated attribution, precedence, drift, shared, unowned")


def test_impressions_degrade_honestly():
    """YouTube-style posts report NO impressions — the cell must carry None (not
    a fabricated 0) plus a reported count so partial coverage reads as a floor."""
    conn = db.get_connection()
    try:
        conn.execute("INSERT INTO people (person_id, display_name, active) "
                     "VALUES ('frank', 'Frank', 1)")
        conn.execute("INSERT INTO channels (channel_id, display_name, platform, handle, kind) "
                     "VALUES ('youtube:silent', 'Silent', 'youtube', 'Silent', 'handle')")
        conn.execute("INSERT INTO channel_ownership (channel_id, person_id, effective_from) "
                     "VALUES ('youtube:silent', 'frank', ?)",
                     ((WS - timedelta(days=28)).isoformat(),))
        for pid, impressions in (("y1", None), ("y2", None), ("y3", 500)):
            conn.execute("INSERT INTO posts (post_id, platform, handle, source, "
                         "published_at, post_format) VALUES (?,?,?,?,?,?)",
                         (pid, "youtube", "Silent", "sprout",
                          f"{PREV}T10:00:00Z", "YOUTUBE_SHORT"))
            conn.execute("INSERT INTO post_metrics (post_id, captured_at, source_system, "
                         "impressions, views) VALUES (?,?,?,?,?)",
                         (pid, f"{PREV}T11:00:00Z", "sprout", impressions, 100))
        conn.commit()
        out = _rows()
        by = {r["person_id"]: r for r in out["rows"]}
        cell = by["frank"]["weeks"][PREV_LABEL]
        # 3 posts, only one reported impressions -> sum is the reported floor
        assert cell == {"posts": 3, "impressions": 500, "reported": 1}, cell
        # all-unreported case: drop the reporting post's metric value
        conn.execute("UPDATE post_metrics SET impressions = NULL WHERE post_id = 'y3'")
        conn.commit()
        out = _rows()
        cell = {r["person_id"]: r for r in out["rows"]}["frank"]["weeks"][PREV_LABEL]
        assert cell == {"posts": 3, "impressions": None, "reported": 0}, cell
        assert {r["person_id"]: r for r in out["rows"]}["frank"]["total_impressions"] is None
    finally:
        conn.close()
    print("  ok: unreported impressions stay None (count shown, nothing fabricated)")


def test_per_handle_drilldown():
    """The drill-down splits the SAME attribution by the handle actually posted
    to; platform-fallback posts show their real handle, marked via='platform'."""
    out = client.get("/api/postingboard/alice?weeks=8")
    assert out.status_code == 200, out.text
    d = out.json()
    assert d["ready"] is True and d["person"]["person_id"] == "alice"
    hs = {(h["platform"], h["handle"]): h for h in d["handles"]}
    tk = hs[("tiktok", "Winners Win")]
    assert tk["via"] == "handle"
    assert tk["weeks"][PREV_LABEL] == {"posts": 1, "impressions": 10, "reported": 1}, tk
    ig = hs[("instagram", "Bright Side")]     # the REAL posted-to spelling
    assert ig["via"] == "handle"
    assert ig["weeks"][PREV_LABEL]["impressions"] == 40, ig
    # carol's posts arrive via her whole-platform ownership -> via='platform'
    d = client.get("/api/postingboard/carol?weeks=8").json()
    hs = {(h["platform"], h["handle"]): h for h in d["handles"]}
    fb = hs[("facebook", "Some Random Page")]
    assert fb["via"] == "platform" and fb["total_posts"] == 1, fb
    # dave's handle-owned post never leaks into carol's platform view
    assert ("facebook", "Attention Economy Clips") not in hs, hs
    assert client.get("/api/postingboard/ghost").status_code == 404
    print("  ok: per-handle drill-down matches the rollup, marks platform-fallback")


def test_automated_after_humans_on_ties():
    """Automated entities sit inline by volume but AFTER humans on exact ties
    (the resolver precedent) — even when their name sorts first."""
    conn = db.get_connection()
    try:
        conn.execute("INSERT INTO people (person_id, display_name, active, is_automated) "
                     "VALUES ('aaa-bot', 'AAA Bot', 1, 1)")
        conn.execute("INSERT INTO channel_ownership (channel_id, person_id, effective_from) "
                     "VALUES ('facebook:day-trading', 'aaa-bot', ?)",
                     ((WS - timedelta(days=28)).isoformat(),))
        conn.commit()
    finally:
        conn.close()
    out = _rows()
    by = {r["person_id"]: r for r in out["rows"]}
    assert by["aaa-bot"]["is_automated"] is True
    assert by["aaa-bot"]["total_posts"] == by["dave"]["total_posts"]
    assert by["aaa-bot"]["total_impressions"] == by["dave"]["total_impressions"]
    ids = [r["person_id"] for r in out["rows"]]
    assert ids.index("dave") < ids.index("aaa-bot"), ids
    print("  ok: automated entities order after humans on exact ties")


def test_handover_boundary_is_exact():
    """The week split IS the ownership split here: alice's last owned day is
    Saturday, bob's first is Sunday — no post is double-attributed."""
    out = _rows()
    by = {r["person_id"]: r for r in out["rows"]}
    alice_posts = sum(c["posts"] for c in by["alice"]["weeks"].values())
    bob_posts = sum(c["posts"] for c in by["bob"]["weeks"].values())
    assert alice_posts == 2 and bob_posts == 1
    # p_prev counted once for alice (+ once for co-owner emma), never for bob
    assert PREV_LABEL not in by["bob"]["weeks"]
    print("  ok: handover boundary exact — no double attribution across the split")


def test_platform_filter():
    out = _rows(platform="tiktok")
    by = {r["person_id"]: r for r in out["rows"]}
    assert set(by) == {"alice", "bob", "emma"}, set(by)
    assert by["alice"]["weeks"][PREV_LABEL]["posts"] == 1  # IG drift post filtered out
    assert out["unowned"] == {}, out["unowned"]
    print("  ok: platform filter scopes the board")


def test_malformed_published_at_never_500():
    """A truncated published_at prefix passes the lexicographic BETWEEN but is
    not a parseable date (week_start NULL) — it must be skipped, not a 500."""
    conn = db.get_connection()
    try:
        conn.execute("INSERT INTO posts (post_id, platform, handle, source, "
                     "published_at, post_format) VALUES "
                     "('p_bad', 'tiktok', 'Winners Win', 'sprout', ?, 'TIKTOK_VIDEO')",
                     (f"{str(WS)[:9]}T",))  # e.g. '2026-07-0T' — inside the window lexically
        conn.execute("INSERT INTO post_metrics (post_id, captured_at, source_system, "
                     "impressions, views) VALUES ('p_bad', 'x', 'sprout', 999, 999)")
        conn.commit()
    finally:
        conn.close()
    out = _rows()
    by = {r["person_id"]: r for r in out["rows"]}
    assert by["bob"]["weeks"][CUR_LABEL]["posts"] == 1, by["bob"]  # p_bad not counted
    conn = db.get_connection()
    conn.execute("DELETE FROM post_metrics WHERE post_id='p_bad'")
    conn.execute("DELETE FROM posts WHERE post_id='p_bad'")
    conn.commit(); conn.close()
    print("  ok: malformed published_at rows are skipped, never a 500")


def test_degrade_safe_pre_migration():
    conn = db.get_connection()
    try:
        conn.execute("DROP TABLE channel_ownership")
        conn.execute("DROP TABLE channels")
        conn.commit()
    finally:
        conn.close()
    out = _rows()
    assert out["ready"] is False and out["rows"] == [] and out["unowned"] == {}
    assert len(out["weeks"]) == 8  # week scaffolding still served
    r = client.get("/api/postingboard/alice")
    assert r.status_code == 200 and r.json()["ready"] is False, r.text
    print("  ok: pre-migration tracker degrades to ready:false (no 500)")


def main() -> int:
    tests = [test_effective_dated_attribution_and_weeks, test_handover_boundary_is_exact,
             test_platform_filter, test_impressions_degrade_honestly,
             test_per_handle_drilldown, test_automated_after_humans_on_ties,
             test_malformed_published_at_never_500, test_degrade_safe_pre_migration]
    failed = 0
    for fn in tests:
        try:
            fn()
        except AssertionError as exc:
            failed += 1
            print(f"  FAIL: {fn.__name__}: {exc}")
        except Exception as exc:  # noqa: BLE001
            failed += 1
            print(f"  ERROR: {fn.__name__}: {type(exc).__name__}: {exc}")
    print("\n" + "=" * 52)
    print("ALL PASSED" if not failed else f"{failed} TEST(S) FAILED")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())

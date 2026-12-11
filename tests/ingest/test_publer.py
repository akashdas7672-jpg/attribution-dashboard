"""Tests for ingest/publer.py — the shared-channel splitter's Publer feed.

No network: pure parsers, idempotent upserts, the conservative seat auto-map,
and the three-tier join resolver (exact story id / reel permalink / ±timestamp
fallback with deterministic, logged collision resolution and album 1->N).
Run directly:
    ./.venv/bin/python tests/ingest/test_publer.py
"""
from __future__ import annotations

import os
import sys
import tempfile
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

os.environ["ATTRIBUTION_DB_PATH"] = str(Path(tempfile.mkdtemp(prefix="publer_test_")) / "t.db")

from db import db  # noqa: E402
from ingest import publer  # noqa: E402

PAGE = "109999999999016"


def _seed_posts(conn):
    conn.executemany(
        "INSERT INTO posts (post_id, platform, source, native_post_id, permalink, "
        "published_at, post_format, handle) VALUES (?,?,?,?,?,?,?,?)",
        [
            # status post — exact story-id join target
            (f"facebook:p:{PAGE}_111", "facebook", "sprout", f"{PAGE}_111",
             f"https://www.facebook.com/{PAGE}/posts/111", "2026-06-02T13:00:05Z",
             "FACEBOOK_POST", "FounderHQ Video Experience"),
            # reel — permalink join target
            (f"facebook:p:{PAGE}_222", "facebook", "sprout", f"{PAGE}_222",
             "https://www.facebook.com/reel/94936657/", "2026-06-03T15:00:00Z",
             "FACEBOOK_REEL", "FounderHQ Video Experience"),
            # photo — timestamp join target (Publer fbid never matches the story id)
            (f"facebook:p:{PAGE}_333", "facebook", "sprout", f"{PAGE}_333",
             f"https://www.facebook.com/{PAGE}/posts/333", "2026-06-04T17:00:10Z",
             "FACEBOOK_POST", "FounderHQ Video Experience"),
            # album siblings — BOTH within the window of one Publer photo post
            (f"facebook:p:{PAGE}_444", "facebook", "sprout", f"{PAGE}_444",
             f"https://www.facebook.com/{PAGE}/posts/444", "2026-06-05T12:02:54Z",
             "FACEBOOK_POST", "FounderHQ Video Experience"),
            (f"facebook:p:{PAGE}_445", "facebook", "sprout", f"{PAGE}_445",
             f"https://www.facebook.com/{PAGE}/posts/445", "2026-06-05T12:02:56Z",
             "FACEBOOK_POST", "FounderHQ Video Experience"),
            # collision bait: a post with TWO Publer rows in its window
            (f"facebook:p:{PAGE}_555", "facebook", "sprout", f"{PAGE}_555",
             f"https://www.facebook.com/{PAGE}/posts/555", "2026-06-06T10:00:00Z",
             "FACEBOOK_POST", "FounderHQ Video Experience"),
        ])


def _pub(publer_id, link, ts, source="schedule", state="published", **kw):
    return {"publer_id": publer_id, "workspace_id": "ws1", "account_id": "acct1",
            "network": "fb_page", "state": state, "post_type": kw.get("post_type", "photo"),
            "source": source, "scheduled_at": ts, "post_link": link,
            "fb_video_id": kw.get("fb_video_id"), "text": kw.get("text"),
            "first_comment": kw.get("first_comment"), "user_id": kw.get("user_id", "u1"),
            "user_name": kw.get("user_name", "Someone"), "fetched_at": "2026-07-09T00:00:00Z"}


def test_parse_post_link():
    p = publer.parse_post_link(f"https://www.facebook.com/{PAGE}_12345")
    assert p["story_native_id"] == f"{PAGE}_12345" and p["reel_video_id"] is None
    p = publer.parse_post_link("https://www.facebook.com/reel/424242/")
    assert p["reel_video_id"] == "424242" and p["story_native_id"] is None
    assert publer.parse_post_link(None) == {"story_native_id": None, "reel_video_id": None}
    print("  ok: parse_post_link (story / reel / None)")


def test_month_windows():
    w = publer.month_windows(date(2026, 6, 1), date(2026, 7, 9))
    assert w == [("2026-06-01", "2026-06-30"), ("2026-07-01", "2026-07-09")], w
    w = publer.month_windows(date(2026, 6, 15), date(2026, 6, 20))
    assert w == [("2026-06-15", "2026-06-20")], w
    print("  ok: month_windows (calendar chunks, inclusive, clamped)")


def test_post_row_and_upsert_idempotent():
    db.init_db()
    conn = db.get_connection()
    try:
        api_post = {"id": "abc123", "account_id": "acct1", "state": "published",
                    "type": "photo", "source": "schedule",
                    "scheduled_at": "2026-06-02T09:00:05-04:00",
                    "post_link": f"https://www.facebook.com/{PAGE}_111",
                    "text": "cap", "user": {"id": 7, "name": "Corey Knight"},
                    "details": {}, "comments": [{"text": "the quote", "id": "c1"}]}
        row = publer.post_row(api_post, "ws1", "2026-07-09T00:00:00Z")
        assert row["publer_id"] == "abc123" and row["user_id"] == "7"
        assert row["first_comment"] == "the quote"
        publer.upsert_publer_post(conn, row)
        publer.upsert_publer_post(conn, row)  # idempotent
        n, = conn.execute("SELECT COUNT(*) FROM publer_posts").fetchone()
        assert n == 1
        conn.commit()
    finally:
        conn.close()
    print("  ok: post_row mapping + idempotent upsert")


def test_seat_automap_conservative():
    db.init_db()
    conn = db.get_connection()
    try:
        conn.execute("DELETE FROM publer_seats")
        conn.execute("INSERT OR IGNORE INTO people (person_id, display_name) "
                     "VALUES ('corey.knight', 'Corey Knight')")
        # agency local-part matching an existing person -> auto-mapped
        auto = publer.upsert_seat(conn, "7", "corey.knight@agency.com",
                                  "Corey Knight", "2026-07-09T00:00:00Z")
        assert auto == "corey.knight"
        # gmail seat (Julia) -> NOT auto-mapped: person exists but local-part differs
        conn.execute("INSERT OR IGNORE INTO people (person_id, display_name) "
                     "VALUES ('julia.fenn', 'Julia Fenn')")
        auto = publer.upsert_seat(conn, "8", "jufreelance@example.com",
                                  "Julia Fenn", "2026-07-09T00:00:00Z")
        assert auto is None
        row = conn.execute("SELECT person_id FROM publer_seats WHERE user_id='8'").fetchone()
        assert row["person_id"] is None, "unmapped seat must stay NULL (surfaced, not guessed)"
        # owner seat -> no matching person -> NULL
        auto = publer.upsert_seat(conn, "1", "support@founderprime.com",
                                  "Team FounderHQ", "2026-07-09T00:00:00Z")
        assert auto is None
        # a human-set mapping survives refresh
        conn.execute("UPDATE publer_seats SET person_id='julia.fenn' WHERE user_id='8'")
        publer.upsert_seat(conn, "8", "jufreelance@example.com", "Julia F.",
                           "2026-07-10T00:00:00Z")
        row = conn.execute("SELECT person_id, name FROM publer_seats WHERE user_id='8'").fetchone()
        assert row["person_id"] == "julia.fenn", "human mapping must survive API refresh"
        conn.commit()
    finally:
        conn.close()
    print("  ok: seat auto-map is conservative; human mappings survive refresh")


def test_resolve_joins_tiers_and_collisions():
    db.init_db()
    conn = db.get_connection()
    try:
        for t in ("posts", "publer_posts", "publer_post_links"):
            conn.execute(f"DELETE FROM {t}")
        _seed_posts(conn)
        rows = [
            # tier 1: exact story id
            _pub("p1", f"https://www.facebook.com/{PAGE}_111", "2026-06-02T09:00:05-04:00",
                 post_type="status"),
            # tier 2: reel video id
            _pub("p2", "https://www.facebook.com/reel/94936657/", "2026-06-03T11:00:00-04:00",
                 post_type="video"),
            # tier 3: photo — fbid 999000 does NOT match story 333; timestamp lands it
            _pub("p3", f"https://www.facebook.com/{PAGE}_999000", "2026-06-04T13:00:08-04:00"),
            # album: ONE Publer photo post, TWO sprout rows within its window -> both link
            _pub("p4", f"https://www.facebook.com/{PAGE}_999111", "2026-06-05T08:02:54-04:00"),
            # collision bait for post 555: two Publer rows in-window from DIFFERENT
            # seats; closest wins the pick but the link must flag mixed_seats=1
            _pub("p5", f"https://www.facebook.com/{PAGE}_999222", "2026-06-06T06:00:30-04:00",
                 user_id="u1"),
            _pub("p6", f"https://www.facebook.com/{PAGE}_999333", "2026-06-06T06:01:30-04:00",
                 user_id="u2"),
            # published_deleted: must be ignored entirely
            _pub("p7", f"https://www.facebook.com/{PAGE}_555", "2026-06-06T06:00:01-04:00",
                 state="published_deleted"),
        ]
        for r in rows:
            publer.upsert_publer_post(conn, r)
        logs: list[str] = []
        counts = publer.resolve_joins(conn, log=logs.append)
        links = {r["post_id"]: dict(r) for r in
                 conn.execute("SELECT * FROM publer_post_links")}
        assert links[f"facebook:p:{PAGE}_111"]["publer_id"] == "p1"
        assert links[f"facebook:p:{PAGE}_111"]["join_method"] == "story_id"
        assert links[f"facebook:p:{PAGE}_222"]["publer_id"] == "p2"
        assert links[f"facebook:p:{PAGE}_222"]["join_method"] == "permalink"
        assert links[f"facebook:p:{PAGE}_333"]["publer_id"] == "p3"
        assert links[f"facebook:p:{PAGE}_333"]["join_method"] == "timestamp"
        assert links[f"facebook:p:{PAGE}_333"]["delta_s"] == 2.0, links[f"facebook:p:{PAGE}_333"]
        # album 1->N: both siblings ride p4
        assert links[f"facebook:p:{PAGE}_444"]["publer_id"] == "p4"
        assert links[f"facebook:p:{PAGE}_445"]["publer_id"] == "p4"
        # collision: p5 at 30s beats p6 at 90s; the choice is logged AND, because
        # the window spans TWO SEATS, flagged mixed_seats=1 (surfaced, not credited)
        assert links[f"facebook:p:{PAGE}_555"]["publer_id"] == "p5"
        assert links[f"facebook:p:{PAGE}_555"]["delta_s"] == 30.0
        assert links[f"facebook:p:{PAGE}_555"]["mixed_seats"] == 1
        assert counts["collisions_logged"] == 1 and any("MIXED SEATS" in l for l in logs)
        assert counts["mixed_seats"] == 1
        # same-seat album joins stay unflagged
        assert links[f"facebook:p:{PAGE}_444"]["mixed_seats"] == 0
        assert links[f"facebook:p:{PAGE}_333"]["mixed_seats"] == 0
        assert counts == {**counts, "story_id": 1, "permalink": 1, "timestamp": 4}
        # published_deleted p7 never joined anything (it was 1s away from 555!)
        assert all(l["publer_id"] != "p7" for l in links.values())
        # determinism: a second run rebuilds the identical table
        counts2 = publer.resolve_joins(conn, log=lambda *_: None)
        links2 = {r["post_id"]: r["publer_id"] for r in
                  conn.execute("SELECT post_id, publer_id FROM publer_post_links")}
        assert links2 == {k: v["publer_id"] for k, v in links.items()}
        assert counts2["story_id"] == counts["story_id"]
        conn.commit()
    finally:
        conn.close()
    print("  ok: join tiers, album 1->N, logged deterministic collisions, deleted-row skip")


class _StubClient:
    """Minimal PublerClient stand-in for resolve_workspace (no network)."""
    def __init__(self, workspaces, workspace_id=None):
        self._ws = workspaces
        self.workspace_id = workspace_id

    def get(self, path, params=None, scoped=True):
        return {"workspaces": self._ws}


def test_resolve_workspace_raises_on_mismatched_configured_id():
    wss = [{"id": "ws_real", "members": []}, {"id": "ws_other", "members": []}]
    # no configured id -> first workspace, no error
    c = _StubClient(wss)
    assert publer.resolve_workspace(c)["id"] == "ws_real" and c.workspace_id == "ws_real"
    # configured id that EXISTS -> that one
    c = _StubClient(wss, workspace_id="ws_other")
    assert publer.resolve_workspace(c)["id"] == "ws_other"
    # configured id that does NOT exist -> raise, never silently fall back to [0]
    c = _StubClient(wss, workspace_id="ws_ghost")
    try:
        publer.resolve_workspace(c)
        assert False, "expected PublerConfigError on a mismatched configured workspace id"
    except publer.PublerConfigError as e:
        assert "ws_ghost" in str(e)
    # no workspaces at all -> raise
    try:
        publer.resolve_workspace(_StubClient([]))
        assert False, "expected PublerConfigError when the token sees no workspaces"
    except publer.PublerConfigError:
        pass
    print("  ok: resolve_workspace raises on mismatched/absent workspace (no silent [0] fallback)")


def test_signature_hit():
    sig = publer.signature_hit
    # quote-shaped captions (June regime): straight + curly quotes, -/–/— dashes
    assert sig('"Patience pays." - FounderHQ', None, None)
    assert sig("“You’re one decision away.” – Founder Prime", None, None)
    assert sig(None, '"Kind beats clever." — founder prime', None)  # Publer text side
    # first-comment quote WITHOUT a link -> hit
    assert sig(None, None, '"Do it anyway." - Founder Prime')
    # Corey's pattern: link in the comment -> NOT a hit even when quote-shaped
    assert not sig(None, None, '"listen here" - Founder https://open.spotify.com/x')
    # Julia's pattern: follow-promo, no quote shape -> NOT a hit
    assert not sig(None, None, "For more content like this, follow @founderhq!")
    # plain/empty captions -> NOT a hit
    assert not sig("Some motivational caption without quotes", None, None)
    assert not sig("", "", "")
    assert not sig(None, None, None)
    # quoted text WITHOUT the Founder attribution -> not the pipeline shape
    assert not sig('"Just a quoted sentence."', None, None)
    print("  ok: signature_hit (quote shapes, link exclusion, promo exclusion)")


def test_classify_precedence():
    db.init_db()
    conn = db.get_connection()
    try:
        for t in ("post_attribution", "publer_post_links", "publer_posts",
                  "publer_seats", "posts", "content"):
            conn.execute(f"DELETE FROM {t}")
        conn.execute("INSERT OR IGNORE INTO people (person_id, display_name) "
                     "VALUES ('corey.knight', 'Corey Knight')")
        conn.execute("INSERT INTO publer_seats (user_id, email, name, person_id, "
                     "updated_at) VALUES ('u1', 'c@agency.com', 'C', "
                     "'corey.knight', '2026-07-09T00:00:00Z')")
        conn.execute("INSERT INTO publer_seats (user_id, email, name, person_id, "
                     "updated_at) VALUES ('u9', 's@g.com', 'Owner', NULL, "
                     "'2026-07-09T00:00:00Z')")

        def post(pid):
            conn.execute("INSERT INTO posts (post_id, platform, source, permalink, "
                         "published_at) VALUES (?, 'facebook', 'sprout', 'x', "
                         "'2026-06-10T10:00:00Z')", (pid,))

        cases = [  # (post_id, publer_id, user, source, mixed, first_comment, expect_person, expect_method)
            ("t1", "q1", "u1", "schedule", 0, '"Quality over quantity." - Founder Prime',
             "perplexity-computers", "signature"),      # signature outranks the seat
            ("t2", "q2", "u1", "schedule", 0, None, "corey.knight", "publer_seat"),
            ("t3", "q3", "u9", "schedule", 0, None, None, "unmapped_seat"),
            ("t4", "q4", "u1", "sync", 0, None, None, "sync_source"),
            ("t5", "q5", "u1", "schedule", 1, None, None, "ambiguous_join"),
            # post_now is a REAL immediate human publish — the seat is real, so it
            # credits (not sync_source). The != 'schedule' bug surfaced these.
            ("t6", "q6", "u1", "post_now", 0, None, "corey.knight", "publer_seat"),
            # an unknown/exotic source (not schedule/post_now/sync): SURFACED even
            # with a mapped seat — allowlist default, never silently credited.
            ("t7", "q7", "u1", "auto_rss", 0, None, None, "other_source"),
        ]
        for pid, qid, user, source, mixed, fc, _, _m in cases:
            post(pid)
            publer.upsert_publer_post(conn, _pub(qid, None, "2026-06-10T06:00:00-04:00",
                                                 source=source, user_id=user,
                                                 first_comment=fc))
            conn.execute("INSERT INTO publer_post_links (post_id, publer_id, "
                         "join_method, mixed_seats, resolved_at) VALUES "
                         "(?,?,'timestamp',?, '2026-07-09T00:00:00Z')", (pid, qid, mixed))
        counts = publer.classify_attribution(conn, log=lambda *_: None)
        got = {r["post_id"]: (r["person_id"], r["method"]) for r in
               conn.execute("SELECT post_id, person_id, method FROM post_attribution")}
        for pid, _q, _u, _s, _m, _fc, person, method in cases:
            assert got[pid] == (person, method), (pid, got[pid])
        assert counts == {"signature": 1, "publer_seat": 2, "unmapped_seat": 1,
                          "sync_source": 1, "ambiguous_join": 1, "other_source": 1}, counts
        conn.commit()
    finally:
        conn.close()
    print("  ok: classify precedence (signature > seat > surfaced buckets)")


def main() -> int:
    tests = [test_parse_post_link, test_month_windows,
             test_post_row_and_upsert_idempotent, test_seat_automap_conservative,
             test_resolve_joins_tiers_and_collisions,
             test_resolve_workspace_raises_on_mismatched_configured_id,
             test_signature_hit, test_classify_precedence]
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

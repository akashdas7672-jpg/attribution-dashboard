"""Tests for ingest/auto_credit.py — automated editor credits (Larry/Perplexity).

No network, no pytest. Run directly:
    ./.venv/bin/python tests/ingest/test_auto_credit.py

Covers the contract these platform-owner-facing credits are gated on:
  1. Each green rule credits the RIGHT entity (Threads non-Arabic, the two X accounts,
     FVVE FB in-feed) — and an UNCLASSIFIED @founderhq tweet (content_category NULL) gets no
     rule-2 credit. Rule 2's positive/negative behavior has its own dedicated test.
  2. FV Arabic (ALL accounts, incl. Threads founderhqarabic) -> Larry, June-onward — no
     date-split; the seeded human Marco carries no automated FV-Arabic credit.
  3. is_automated=1 on Larry & Perplexity only; Marco (human) stays 0. Method='automated_rule'.
  4. June-onward floor (pre-June excluded) + non-matching accounts excluded.
  5. FVVE FB REELS excluded (in-feed only); declarative idempotency (re-run = same set,
     and a stale automated credit is swept).
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

_TMP = tempfile.mkdtemp(prefix="auto_credit_test_")
os.environ["ATTRIBUTION_DB_PATH"] = str(Path(_TMP) / "test.db")

from db import db  # noqa: E402
from ingest import auto_credit  # noqa: E402
from ingest import publer  # noqa: E402

NOW = "2026-06-29T00:00:00+00:00"


def reset_db():
    path = Path(os.environ["ATTRIBUTION_DB_PATH"])
    for suffix in ("", "-wal", "-shm"):
        p = Path(str(path) + suffix)
        if p.exists():
            p.unlink()
    db.init_db()


def add_post(conn, pid, platform, handle, permalink, native_post_id, post_format, published_at):
    """One sprout post + its 1:1 content row (FK target for credits)."""
    cid = f"sprout:{pid}"
    conn.execute("INSERT INTO content (content_id, title, pipeline, origin) VALUES (?, 't', 'alt', 'sprout')", (cid,))
    conn.execute(
        "INSERT INTO posts (post_id, content_id, platform, handle, handle_type, permalink, "
        "native_post_id, post_format, source, published_at) "
        "VALUES (?, ?, ?, ?, 'alt', ?, ?, ?, 'sprout', ?)",
        (pid, cid, platform, handle, permalink, native_post_id, post_format, published_at),
    )
    return cid


def add_marco(conn):
    # Marco is an existing human, seeded here to PROVE the auto-credit run leaves him with no
    # automated FV-Arabic credit (and never flags him is_automated). Not referenced by any rule.
    conn.execute(
        "INSERT INTO people (person_id, display_name, active, first_seen, is_automated) "
        "VALUES ('marco.gale', 'Marco Gale', 1, ?, 0)",
        (NOW,),
    )


def add_publer(conn, publer_id, post_id, user_id, user_name, source="schedule",
               first_comment=None, text=None, mixed=0):
    """A Publer row + its resolved link to one of our posts (the splitter's inputs)."""
    conn.execute(
        "INSERT INTO publer_posts (publer_id, workspace_id, account_id, network, state, "
        "post_type, source, scheduled_at, post_link, fb_video_id, text, first_comment, "
        "user_id, user_name, fetched_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (publer_id, "ws", "acct", "fb_page", "published", "photo", source,
         "2026-06-10T06:00:00-04:00", None, None, text, first_comment,
         user_id, user_name, NOW))
    conn.execute(
        "INSERT INTO publer_post_links (post_id, publer_id, join_method, delta_s, "
        "mixed_seats, resolved_at) VALUES (?,?, 'timestamp', 5, ?, ?)",
        (post_id, publer_id, mixed, NOW))


def seed_fvve_publer(conn):
    """FVVE per-post fixtures: Corey's seat (mapped), the unmapped owner seat,
    and a signature post — then the classifier run (the publer-sync step
    auto_credit consumes)."""
    conn.execute("INSERT INTO people (person_id, display_name, active, first_seen, "
                 "is_automated) VALUES ('corey.knight', 'Corey Knight', 1, ?, 0)", (NOW,))
    conn.execute("INSERT INTO publer_seats (user_id, email, name, person_id, updated_at) "
                 "VALUES ('u-court', 'corey.knight@agency.com', 'Corey Knight', "
                 "'corey.knight', ?)", (NOW,))
    conn.execute("INSERT INTO publer_seats (user_id, email, name, person_id, updated_at) "
                 "VALUES ('u-team', 'support@founderprime.com', 'Team FounderHQ', NULL, ?)",
                 (NOW,))
    # fb1 (fvve_post): Corey's seat, clean join, no signature -> HER credit
    add_publer(conn, "pub1", "fb1", "u-court", "Corey Knight")
    # fb2 (fvve_reel): owner seat, no signature -> unmapped_seat, SURFACED (no credit)
    add_publer(conn, "pub2", "fb2", "u-team", "Team FounderHQ")
    publer.classify_attribution(conn, log=lambda *_: None)


def seed():
    """A representative post per rule + edge cases. Returns the content-id map."""
    reset_db()
    conn = db.get_connection()
    ids = {}
    try:
        add_marco(conn)
        # Larry — Threads non-Arabic
        ids["threads_larry"] = add_post(conn, "th1", "threads", "founderhq",
            "https://www.threads.com/@founderhq/post/A", "A", "THREADS_POST", "2026-06-10T10:00:00Z")
        # Larry — the two X accounts (anchored on permalink @handle), incl a reply post_type
        ids["x_team"] = add_post(conn, "x1", "x", "Team FounderHQ",
            "https://twitter.com/TeamFounderHQ/status/1", "1", "TWEET", "2026-06-10T10:00:00Z")
        ids["x_tv_reply"] = add_post(conn, "x2", "x", "FounderHQ Video Experience",
            "https://twitter.com/founderhqtv/status/2", "2", "TWITTER_REPLY", "2026-06-10T10:00:00Z")
        # Rule 2 — a @founderhq TWEET with no A.I.R. media class: unclassified -> uncredited (graceful).
        ids["x_founderhq_unclassified"] = add_post(conn, "x3", "x", "Founder Prime",
            "https://twitter.com/founderhq/status/3", "3", "TWEET", "2026-06-10T10:00:00Z")
        # Perplexity — FVVE FB in-feed (POST) credited; REEL excluded
        ids["fvve_post"] = add_post(conn, "fb1", "facebook", "FounderHQ Video Experience",
            "https://facebook.com/x", "109999999999016_11", "FACEBOOK_POST", "2026-06-10T10:00:00Z")
        ids["fvve_reel"] = add_post(conn, "fb2", "facebook", "FounderHQ Video Experience",
            "https://facebook.com/y", "109999999999016_22", "FACEBOOK_REEL", "2026-06-10T10:00:00Z")
        # FV Arabic date-split (incl Threads founderhqarabic — the precedence case)
        ids["arabic_th_pre"] = add_post(conn, "ar1", "threads", "founderhqarabic",
            "https://www.threads.com/@founderhqarabic/post/B", "B", "THREADS_POST", "2026-06-20T10:00:00Z")
        ids["arabic_th_post"] = add_post(conn, "ar2", "threads", "founderhqarabic",
            "https://www.threads.com/@founderhqarabic/post/C", "C", "THREADS_POST", "2026-06-21T10:00:00Z")
        ids["arabic_fb_pre"] = add_post(conn, "ar3", "facebook", "المؤسس الأول",
            "https://facebook.com/z", "539999999999020_33", "FACEBOOK_POST", "2026-06-05T10:00:00Z")
        ids["arabic_ig_post"] = add_post(conn, "ar4", "instagram", "FounderHQ Video Experience بالعربي",
            "https://instagram.com/p/Q", "Q", "INSTAGRAM_MEDIA", "2026-06-25T10:00:00Z")
        ids["arabic_yt_post"] = add_post(conn, "ar5", "youtube", "المؤسس الأول",
            "https://youtube.com/watch?v=R", "R", "YOUTUBE_VIDEO", "2026-06-22T10:00:00Z")
        # Edge: pre-June (excluded) + a non-matching account (excluded)
        ids["pre_june"] = add_post(conn, "pj1", "threads", "founderhq",
            "https://www.threads.com/@founderhq/post/D", "D", "THREADS_POST", "2026-05-31T10:00:00Z")
        ids["nonmatch"] = add_post(conn, "nm1", "x", "Winners Win",
            "https://twitter.com/winners_win/status/9", "9", "TWEET", "2026-06-10T10:00:00Z")
        # FVVE credits are PER POST now (post_attribution): Publer fixtures + classify
        seed_fvve_publer(conn)
        conn.commit()
    finally:
        conn.close()
    return ids


def person_of(conn, content_id):
    r = conn.execute(
        "SELECT person_id, role, attribution_method FROM credits WHERE content_id = ?",
        (content_id,),
    ).fetchall()
    return r


# --------------------------------------------------------------------------- #
def test_green_rules_credit_right_entity_and_unclassified_founderhq_uncredited():
    ids = seed()
    auto_credit.run()
    conn = db.get_connection()
    try:
        def who(key):
            rows = person_of(conn, ids[key])
            return rows[0]["person_id"] if rows else None

        assert who("threads_larry") == auto_credit.LARRY, who("threads_larry")
        assert who("x_team") == auto_credit.LARRY, who("x_team")
        assert who("x_tv_reply") == auto_credit.LARRY, who("x_tv_reply")   # replies count for these accts
        # FVVE is PER POST now: Corey's seat-scheduled post credits HER
        # (method publer_seat), never blanket-Perplexity...
        rows = person_of(conn, ids["fvve_post"])
        assert rows and rows[0]["person_id"] == "corey.knight", rows
        assert rows[0]["attribution_method"] == "publer_seat", rows
        # ...and the unmapped owner seat's post is SURFACED, not credited.
        assert who("fvve_reel") is None, "unmapped owner seat -> surfaced, never silently credited"
        # Rule 2 credits nothing for a @founderhq tweet the CSV hasn't classified (empty x_text_tweets).
        assert who("x_founderhq_unclassified") is None, "unclassified @founderhq tweet -> no rule-2 credit"
        assert who("pre_june") is None, "pre-June content excluded"
        assert who("nonmatch") is None, "non-matching account excluded"
    finally:
        conn.close()
    print("  ok: green rules; FVVE per-post (Corey via seat, unmapped surfaced); exclusions hold")


def test_fvve_channel_fallback_when_no_per_post_signal():
    """DEPLOY-GAP guard: a FVVE FB in-feed post with NO post_attribution row
    (Publer not synced yet, or a post Publer never linked) still credits
    Perplexity via the channel-fallback rule — a token-less first sync must not
    WIPE Perplexity to zero. A post WITH a per-post row is EXCLUDED from the
    fallback (never double-credited / never re-credited after surfacing)."""
    reset_db()
    conn = db.get_connection()
    try:
        add_marco(conn)
        # no publer data at all -> no post_attribution rows
        cid_nolink = add_post(conn, "fbN", "facebook", "FounderHQ Video Experience",
            "https://facebook.com/n", "109999999999016_71", "FACEBOOK_POST", "2026-06-12T10:00:00Z")
        cid_reel = add_post(conn, "fbR", "facebook", "FounderHQ Video Experience",
            "https://facebook.com/r", "109999999999016_72", "FACEBOOK_REEL", "2026-06-12T10:00:00Z")
        conn.commit()
    finally:
        conn.close()
    auto_credit.run()  # post_attribution exists (init_db) but is EMPTY
    conn = db.get_connection()
    try:
        def who(cid):
            rows = person_of(conn, cid)
            return rows[0]["person_id"] if rows else None
        assert who(cid_nolink) == auto_credit.PERPLEXITY, "no-signal in-feed -> channel fallback"
        assert who(cid_reel) is None, "reels are never the Perplexity channel fallback"
    finally:
        conn.close()

    # Now give fbN a per-post seat credit (Corey) -> the fallback must yield.
    conn = db.get_connection()
    try:
        conn.execute("INSERT OR IGNORE INTO people (person_id, display_name) "
                     "VALUES ('corey.knight', 'Corey Knight')")
        conn.execute("INSERT INTO post_attribution (post_id, content_id, person_id, "
                     "method, signature_hit, classified_at) VALUES "
                     "('fbN', ?, 'corey.knight', 'publer_seat', 0, ?)", (cid_nolink, NOW))
        conn.commit()
    finally:
        conn.close()
    auto_credit.run()
    conn = db.get_connection()
    try:
        rows = person_of(conn, cid_nolink)
        who = {r["person_id"] for r in rows}
        assert who == {"corey.knight"}, f"per-post seat must win, fallback yields: {who}"
    finally:
        conn.close()
    print("  ok: FVVE channel fallback credits Perplexity w/o per-post signal; yields once one exists")


def test_fvve_signature_and_surfaced_buckets():
    """The per-post precedence: signature -> Perplexity (regardless of seat);
    sync-source and ambiguous joins are surfaced, never credited."""
    reset_db()
    conn = db.get_connection()
    try:
        add_marco(conn)
        cid_sig = add_post(conn, "fbS", "facebook", "FounderHQ Video Experience",
            "https://facebook.com/s", "109999999999016_91", "FACEBOOK_POST", "2026-06-12T10:00:00Z")
        cid_sync = add_post(conn, "fbY", "facebook", "FounderHQ Video Experience",
            "https://facebook.com/y2", "109999999999016_92", "FACEBOOK_POST", "2026-06-12T11:00:00Z")
        cid_amb = add_post(conn, "fbA", "facebook", "FounderHQ Video Experience",
            "https://facebook.com/a2", "109999999999016_93", "FACEBOOK_POST", "2026-06-12T12:00:00Z")
        cid_capsig = add_post(conn, "fbC", "facebook", "FounderHQ Video Experience",
            "https://facebook.com/c2", "109999999999016_94", "FACEBOOK_POST", "2026-06-12T13:00:00Z")
        conn.execute("INSERT INTO people (person_id, display_name) "
                     "VALUES ('corey.knight', 'Corey Knight')")
        conn.execute("INSERT INTO publer_seats (user_id, email, name, person_id, updated_at) "
                     "VALUES ('u-court', 'c@agency.com', 'Corey Knight', "
                     "'corey.knight', ?)", (NOW,))
        # signature via first comment (quote, no link) — on COREY'S seat, proving
        # signature outranks the seat (the forward-compat case: human seats will
        # schedule AI posts too)
        add_publer(conn, "pS", "fbS", "u-court", "Corey Knight",
                   first_comment='"Patience pays." - Founder Prime')
        # sync-source: owner-stamped history import -> meaningless user -> surfaced
        add_publer(conn, "pY", "fbY", "u-court", "Corey Knight", source="sync")
        # ambiguous (mixed-seat window) -> surfaced
        add_publer(conn, "pA", "fbA", "u-court", "Corey Knight", mixed=1)
        # signature via quote-shaped CAPTION (June regime)
        add_publer(conn, "pC", "fbC", "u-court", "Corey Knight",
                   text='"You have more patience than you think." - FounderHQ')
        # caption also lives on our content row — overwrite the seed's 't'
        conn.execute("UPDATE content SET title = ? WHERE content_id = ?",
                     ('"You have more patience than you think." - FounderHQ', cid_capsig))
        publer.classify_attribution(conn, log=lambda *_: None)
        conn.commit()
    finally:
        conn.close()

    auto_credit.run()
    conn = db.get_connection()
    try:
        def who(cid):
            rows = person_of(conn, cid)
            return rows[0]["person_id"] if rows else None

        assert who(cid_sig) == auto_credit.PERPLEXITY, "first-comment quote -> Perplexity even on a human seat"
        assert who(cid_capsig) == auto_credit.PERPLEXITY, "quote-shaped caption -> Perplexity"
        assert who(cid_sync) is None, "sync-source user is meaningless -> surfaced, no credit"
        assert who(cid_amb) is None, "mixed-seat join -> surfaced, no credit"
        methods = {r["method"] for r in conn.execute(
            "SELECT method FROM post_attribution WHERE post_id IN ('fbY','fbA')")}
        assert methods == {"sync_source", "ambiguous_join"}, methods
    finally:
        conn.close()
    print("  ok: signature outranks seat; sync/ambiguous surfaced uncredited")


def test_rule2_text_tweet_credited_video_reply_retweet_not():
    """Rule 2: @founderhq TEXT-classified ORIGINAL tweets -> Larry. A VIDEO-classified tweet, a
    TEXT-classified REPLY/RETWEET (post_format guard), and an unclassified tweet are NOT credited."""
    reset_db()
    conn = db.get_connection()
    try:
        add_marco(conn)
        cid_text = add_post(conn, "gt1", "x", "Founder Prime",
            "https://twitter.com/founderhq/status/T1", "T1", "TWEET", "2026-06-10T10:00:00Z")
        cid_video = add_post(conn, "gv1", "x", "Founder Prime",
            "https://twitter.com/founderhq/status/V1", "V1", "TWEET", "2026-06-10T10:00:00Z")
        cid_reply = add_post(conn, "gr1", "x", "Founder Prime",
            "https://twitter.com/founderhq/status/R1", "R1", "TWITTER_REPLY", "2026-06-10T10:00:00Z")
        cid_rt = add_post(conn, "gq1", "x", "Founder Prime",
            "https://twitter.com/founderhq/status/Q1", "Q1", "RETWEET_COMMENT", "2026-06-10T10:00:00Z")
        cid_unclass = add_post(conn, "gu1", "x", "Founder Prime",
            "https://twitter.com/founderhq/status/U1", "U1", "TWEET", "2026-06-10T10:00:00Z")
        # A.I.R.'s media class, carried into posts.content_category by the replica
        # (was a weekly scrape CSV until 2026-09-26). T1/R1/Q1 are TEXT, V1 is
        # VIDEO, U1 is unclassified — NULL, and credits nothing.
        for cid, cat in ((cid_text, "TEXT"), (cid_video, "VIDEO"),
                         (cid_reply, "TEXT"), (cid_rt, "TEXT")):
            conn.execute("UPDATE posts SET content_category = ? WHERE content_id = ?", (cat, cid))
        conn.commit()
    finally:
        conn.close()

    auto_credit.run()
    conn = db.get_connection()
    try:
        def who(cid):
            rows = person_of(conn, cid)
            return rows[0]["person_id"] if rows else None

        assert who(cid_text) == auto_credit.LARRY, "a TEXT original @founderhq tweet -> Larry"
        assert who(cid_video) is None, "a VIDEO-classified tweet stays attributed as-is (not Larry)"
        assert who(cid_reply) is None, "a TEXT reply is excluded (post_format guard: originals only)"
        assert who(cid_rt) is None, "a TEXT retweet-comment is excluded (post_format guard)"
        assert who(cid_unclass) is None, "an unclassified @founderhq tweet is uncredited"
    finally:
        conn.close()
    print("  ok: rule 2 credits TEXT originals -> Larry; VIDEO/reply/retweet/unclassified untouched")


def test_arabic_all_to_larry():
    ids = seed()
    auto_credit.run()
    conn = db.get_connection()
    try:
        def who(key):
            rows = person_of(conn, ids[key])
            return rows[0]["person_id"] if rows else None

        # ALL FV Arabic -> Larry, June-onward: no date-split. Includes the formerly-Marco pre-6/21
        # posts (Threads founderhqarabic 6/20, FB 6/05) AND the Threads precedence case.
        for key in ("arabic_th_pre", "arabic_th_post", "arabic_fb_pre", "arabic_ig_post", "arabic_yt_post"):
            assert who(key) == auto_credit.LARRY, f"{key} must be Larry, got {who(key)}"
        # Marco carries NO automated FV-Arabic credit anymore (the date-split that misrepresented him is gone).
        marco_auto = conn.execute(
            "SELECT COUNT(*) FROM credits WHERE person_id='marco.gale' AND attribution_method='automated_rule'"
        ).fetchone()[0]
        assert marco_auto == 0, f"Marco must hold zero automated FV-Arabic credit, got {marco_auto}"
    finally:
        conn.close()
    print("  ok: all FV Arabic (incl pre-6/21 + Threads founderhqarabic) -> Larry; Marco holds none")


def test_is_automated_flag_and_method():
    seed()
    auto_credit.run()
    conn = db.get_connection()
    try:
        flags = dict(conn.execute("SELECT person_id, is_automated FROM people").fetchall())
        assert flags.get(auto_credit.LARRY) == 1, flags
        assert flags.get(auto_credit.PERPLEXITY) == 1, flags
        assert flags.get("marco.gale") == 0, f"Marco (human) must stay is_automated=0: {flags}"
        # every credit this runner wrote carries the distinct provenance + editor role
        rows = conn.execute(
            "SELECT DISTINCT role, attribution_method FROM credits WHERE attribution_method='automated_rule'"
        ).fetchall()
        assert rows and all(r["role"] == "editor" for r in rows), rows
        assert all(r["attribution_method"] == "automated_rule" for r in rows), rows
    finally:
        conn.close()
    print("  ok: is_automated=1 for Larry/Perplexity only (Marco 0); method='automated_rule', role='editor'")


def test_declarative_idempotency_sweeps_stale():
    ids = seed()
    auto_credit.run()
    conn = db.get_connection()
    try:
        n1 = conn.execute("SELECT COUNT(*) c FROM credits WHERE attribution_method='automated_rule'").fetchone()["c"]
        # Inject a STALE automated credit (as if a prior rule version wrote it)
        conn.execute(
            "INSERT INTO content (content_id, title, pipeline, origin) VALUES ('sprout:stale','t','alt','sprout')")
        conn.execute(
            "INSERT INTO credits (content_id, person_id, role, source, attribution_method) "
            "VALUES ('sprout:stale', ?, 'editor', 'automated', 'automated_rule')", (auto_credit.LARRY,))
        conn.commit()
    finally:
        conn.close()

    auto_credit.run()  # declarative: should sweep the stale one and re-derive the same set
    conn = db.get_connection()
    try:
        n2 = conn.execute("SELECT COUNT(*) c FROM credits WHERE attribution_method='automated_rule'").fetchone()["c"]
        stale = conn.execute("SELECT COUNT(*) c FROM credits WHERE content_id='sprout:stale'").fetchone()["c"]
        assert n2 == n1, f"re-run must be idempotent: {n1} then {n2}"
        assert stale == 0, "a stale automated credit must be swept by the declarative re-run"
    finally:
        conn.close()
    print("  ok: declarative re-run is idempotent and sweeps stale automated credits")


def main() -> int:
    tests = [
        test_green_rules_credit_right_entity_and_unclassified_founderhq_uncredited,
        test_fvve_channel_fallback_when_no_per_post_signal,
        test_fvve_signature_and_surfaced_buckets,
        test_rule2_text_tweet_credited_video_reply_retweet_not,
        test_arabic_all_to_larry,
        test_is_automated_flag_and_method,
        test_declarative_idempotency_sweeps_stale,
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

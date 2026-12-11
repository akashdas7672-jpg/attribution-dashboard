"""Tests for /api/second-chances — the flat under-target list.

Pins:
  1. THE TARGET BOUNDARY is strict. views < target qualifies; views EXACTLY at
     target does not, and one view above certainly does not. No live post sits
     exactly on a target, so this can only ever be pinned synthetically — which
     is precisely why it is pinned here.
  2. NULL VIEWS ARE EXCLUDED, NEVER ZEROED. A post with no figure is absent from
     rows and counted in coverage.no_views. A RECORDED 0 is also excluded — as a
     distinct state (coverage.zero_view_excluded + a listed, liveness-classified
     payload entry), never ranked as a performance (operator decision after the
     2026-07-30 tombstone diagnosis). The two exclusions must not be conflated
     with each other or with a real figure.
  3. THE 14-DAY EXCLUSION is total. Too-new posts are absent from rows entirely
     (not "pending"), and counted in coverage.too_new so the denominator stays honest.
  4. MAIN HANDLE ONLY — Video Experience, international and alt never appear.
  5. TIKTOK IS ABSENT from V1 output, and switching it on is one line
     (ENABLED_CHANNELS) rather than a scattered set of conditions.
  6. NO EDITOR ATTRIBUTION reaches this surface, ever. An underperformance list
     carrying editor names would be editor-vs-editor ranking.
  7. THE SCOPED METRICS CTE MATCHES THE SHARED HELPER. The module restates
     api.LATEST_METRICS_CTE scoped to the cohort for speed (~6.0s -> <1s); the
     risk of a restatement is silent drift, so equivalence is asserted directly.
  8. VIDEO ONLY, and the category fallback is load-bearing: every LinkedIn row is
     LINKEDIN_PERSONAL_POST with no format information, so a post_format-only
     test would silently drop LinkedIn entirely.

No network, no pytest. Run directly:
    ./.venv/bin/python tests/web/test_second_chances.py
"""
from __future__ import annotations

import os
import sys
import tempfile
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

_TMP = tempfile.mkdtemp(prefix="second_chances_test_")
os.environ["ATTRIBUTION_DB_PATH"] = str(Path(_TMP) / "test.db")

from db import db  # noqa: E402
from web import api  # noqa: E402
from web import second_chances as sc  # noqa: E402

AS_OF = date(2026, 7, 28)
IN_WINDOW = "2026-06-01T12:00:00Z"      # inside 90d, older than 14d
TOO_NEW = "2026-07-20T12:00:00Z"        # inside 90d, younger than 14d


def reset_db():
    path = Path(os.environ["ATTRIBUTION_DB_PATH"])
    for suffix in ("", "-wal", "-shm"):
        p = Path(str(path) + suffix)
        if p.exists():
            p.unlink()
    db.init_db()


def add_post(c, post_id, *, platform="youtube", handle="FounderHQ",
             post_format="YOUTUBE_SHORT", published_at=IN_WINDOW, views=1,
             content_category=None, permalink=None, source="sprout",
             with_metrics=True, captured="2026-07-28T00:00:00Z",
             source_system="sprout"):
    """One main-handle Sprout video post carrying one metrics row."""
    c.execute("INSERT INTO content(content_id, origin) VALUES(?, 'sprout')",
              ("sprout:" + post_id,))
    c.execute(
        "INSERT INTO posts(post_id, content_id, platform, handle, post_format, "
        "permalink, source, published_at, content_category) VALUES(?,?,?,?,?,?,?,?,?)",
        (post_id, "sprout:" + post_id, platform, handle, post_format,
         permalink or f"https://x.test/{post_id}", source, published_at,
         content_category),
    )
    if with_metrics:
        c.execute(
            "INSERT INTO post_metrics(post_id, captured_at, source_system, views) "
            "VALUES(?,?,?,?)", (post_id, captured, source_system, views))


def run(channel=None, sort="recent"):
    conn = db.get_connection()
    conn.create_function("post_key", 1, api.post_key, deterministic=True)
    return sc.compute(conn, AS_OF, channel, sort)


def ids(payload):
    return {r["post_id"] for r in payload["rows"]}


# ---------------------------------------------------------------- 1. boundary

def test_target_boundary_is_strict():
    """Exactly AT target is NOT under. This is the whole product rule."""
    reset_db()
    c = db.get_connection()
    t = sc.VIEWS_TARGETS["youtube"]
    add_post(c, "yt_under", views=t - 1)
    add_post(c, "yt_exact", views=t)
    add_post(c, "yt_over", views=t + 1)
    c.commit()

    d = run()
    assert "yt_under" in ids(d), "one view below target must qualify"
    assert "yt_exact" not in ids(d), (
        f"a post with exactly {t} views (the target) was listed as UNDER target — "
        "the comparison must be strict `<`, not `<=`")
    assert "yt_over" not in ids(d), "a post above target must not qualify"
    assert d["coverage"]["youtube"]["under_target"] == 1
    assert d["coverage"]["youtube"]["at_or_over"] == 2, (
        "the at-or-over count must include the exactly-at-target post")
    print("  ok: exactly at target is NOT under; the boundary is strict")


def test_pct_of_target_is_reported_against_the_shown_target():
    """A bare number without its target is unreadable — both must travel together."""
    reset_db()
    c = db.get_connection()
    add_post(c, "yt_half", views=45_000)          # half of 90,000
    c.commit()
    row = run()["rows"][0]
    assert row["target"] == 90_000, "the target must be on the row, not implied"
    assert row["pct_of_target"] == 50.0, f"expected 50.0% of target, got {row['pct_of_target']}"
    print("  ok: views, target and pct-of-target all travel on the row")


def test_a_tiny_but_real_share_does_not_round_away_to_zero():
    """393 views against a 1,000,000 target is 0.04%, not 0%.

    At one decimal place that rounds to 0.0 and becomes indistinguishable from a
    post that genuinely got zero views — on a surface whose entire job is showing
    how far under target something landed. Found by rendering the live data, not
    by reading the diff.
    """
    reset_db()
    c = db.get_connection()
    add_post(c, "ig_tiny", platform="instagram", post_format="INSTAGRAM_REEL", views=393)
    add_post(c, "ig_zero", platform="instagram", post_format="INSTAGRAM_REEL", views=0)
    c.commit()
    d = run()
    by = {r["post_id"]: r for r in d["rows"]}
    assert by["ig_tiny"]["pct_of_target"] > 0, (
        "a real 393-view post reported 0% of target")
    assert by["ig_tiny"]["pct_of_target"] == 0.04
    # The zero-view post is NOT a row any more — it is the excluded distinct
    # state (see test_zero_view_posts_are_excluded_not_ranked).
    assert "ig_zero" not in by
    print("  ok: a tiny-but-real share never rounds to zero; zeros are not rows")


def test_zero_view_posts_are_excluded_not_ranked():
    """views=0 is a DISTINCT STATE, not a performance (operator decision after
    the 2026-07-30 diagnosis: every probed zero was removed/unavailable on its
    platform or live with an implausible flat-0). A zero-view post must never
    appear in rows, never rank in the shortfall sort, never count as under
    target — and must be counted AND listed with a liveness classification.
    The probe is stubbed: tests make no network calls."""
    reset_db()
    c = db.get_connection()
    add_post(c, "yt_dead", views=0,
             permalink="https://www.youtube.com/watch?v=deadvid00001")
    add_post(c, "yt_live", views=5)
    c.commit()
    real_probe = sc._probe_liveness
    sc._probe_liveness = lambda *a, **k: "removed"
    try:
        d = run()
    finally:
        sc._probe_liveness = real_probe
    ids = [r["post_id"] for r in d["rows"]]
    assert "yt_dead" not in ids, (
        "a zero-view post re-entered the list — it would dominate the "
        "furthest-from-target sort as a tombstone")
    assert "yt_live" in ids
    assert d["coverage"]["youtube"]["zero_view_excluded"] == 1
    assert d["coverage"]["youtube"]["under_target"] == 1, (
        "the zero must not count as under target")
    assert d["totals"]["zero_view_excluded"] == 1
    z = d["zero_view_excluded"]
    assert len(z) == 1 and z[0]["post_id"] == "yt_dead"
    assert z[0]["liveness"] == "removed"
    assert "not posted" not in repr(d).lower()
    # the cache table got written in OUR db only
    n = db.get_connection().execute(
        "SELECT COUNT(*) FROM media_liveness").fetchone()[0]
    assert n == 1, "liveness must be cached so the probe runs at most daily"
    print("  ok: zero-view posts are excluded, counted, listed and classified")


# ------------------------------------------------------------------- 2. NULLs

def test_null_views_excluded_never_zeroed():
    """NULL is 'no figure', not 'zero views'. It must not be rendered as a 0-view
    card, and it must still be counted so the denominator is honest. A RECORDED
    0 is a THIRD state (operator decision after the 2026-07-30 diagnosis):
    excluded like NULL but counted separately — the two exclusion classes must
    never be conflated with each other."""
    reset_db()
    c = db.get_connection()
    add_post(c, "yt_null", views=None)
    add_post(c, "yt_nometrics", with_metrics=False)
    add_post(c, "yt_realzero", views=0)
    c.commit()

    real_probe = sc._probe_liveness
    sc._probe_liveness = lambda *a, **k: "unknown"
    try:
        d = run()
    finally:
        sc._probe_liveness = real_probe
    assert "yt_null" not in ids(d), "a NULL views figure must be excluded, not shown as 0"
    assert "yt_nometrics" not in ids(d), "a post with no metrics row at all must be excluded"
    assert d["coverage"]["youtube"]["no_views"] == 2, (
        "both NULL-views posts must be counted in coverage.no_views")
    assert "yt_realzero" not in ids(d), (
        "a recorded 0 must be excluded as its own distinct state, never ranked")
    assert d["coverage"]["youtube"]["zero_view_excluded"] == 1, (
        "the recorded 0 must be counted in ITS class, not folded into no_views")
    print("  ok: NULL and recorded-0 are distinct counted exclusions")


# ------------------------------------------------------------ 3. 14-day window

def test_posts_newer_than_14_days_are_absent_entirely():
    reset_db()
    c = db.get_connection()
    add_post(c, "yt_old", published_at=IN_WINDOW, views=1)
    add_post(c, "yt_new", published_at=TOO_NEW, views=1)
    c.commit()

    d = run()
    assert ids(d) == {"yt_old"}, "a post published inside 14 days must be absent entirely"
    assert d["coverage"]["youtube"]["too_new"] == 1, (
        "the too-new post must still be counted, so the reader sees the denominator")
    assert d["coverage"]["youtube"]["considered"] == 1
    print("  ok: <14d posts are absent (not 'pending') but counted")


def test_the_14_day_edge_is_exclusive():
    """A post published exactly 14 days ago is 'within the last 14 days' -> out."""
    reset_db()
    c = db.get_connection()
    add_post(c, "yt_edge", published_at="2026-07-14T00:00:00Z", views=1)
    add_post(c, "yt_just_in", published_at="2026-07-13T23:59:59Z", views=1)
    c.commit()
    d = run()
    assert "yt_edge" not in ids(d), "exactly 14 days old is too new — the cutoff is inclusive of exclusion"
    assert "yt_just_in" in ids(d), "one second older than the cutoff must be judged"
    print("  ok: the 14-day cutoff falls exactly where the brief puts it")


def test_posts_older_than_90_days_are_out_of_window():
    reset_db()
    c = db.get_connection()
    add_post(c, "yt_ancient", published_at="2026-01-01T00:00:00Z", views=1)
    add_post(c, "yt_recent", published_at=IN_WINDOW, views=1)
    c.commit()
    d = run()
    assert ids(d) == {"yt_recent"}, "the window is trailing 90 days"
    assert d["coverage"]["youtube"]["in_window"] == 1, (
        "an out-of-window post must not inflate the in-window denominator either")
    print("  ok: the trailing-90-day window holds")


# -------------------------------------------------------------- 4. main handle

def test_main_handle_only():
    reset_db()
    c = db.get_connection()
    add_post(c, "yt_main", handle="FounderHQ", views=1)
    add_post(c, "yt_main2", handle="founder prime", views=1)   # case-insensitive
    add_post(c, "yt_vx", handle="FounderHQ Video Experience", views=1)
    add_post(c, "yt_intl", handle="founderhqespanol", views=1)
    add_post(c, "yt_alt", handle="teamfounderhq", views=1)
    c.commit()

    d = run()
    assert ids(d) == {"yt_main", "yt_main2"}, (
        f"only Founder's main handles may appear; got {sorted(ids(d))} — Video "
        "Experience, international and alt are all out of scope")
    print("  ok: main-handle only, matched case-insensitively")


# ------------------------------------------------------------------ 5. TikTok

def test_tiktok_ships_in_output():
    """TikTok SHIPPED 2026-07-30 (operator decision). Its posts render like any
    other channel at the existing 250k target; the 26% view-divergence caveat
    moved to the surface's info affordance, not out of existence."""
    reset_db()
    c = db.get_connection()
    add_post(c, "tt_1", platform="tiktok", post_format="TIKTOK_VIDEO", views=1)
    add_post(c, "yt_1", views=1)
    c.commit()

    d = run()
    assert "tiktok" in d["channels"], "TikTok must be an advertised channel now"
    tt = [r for r in d["rows"] if r["channel"] == "tiktok"]
    assert len(tt) == 1 and tt[0]["target"] == sc.VIEWS_TARGETS["tiktok"] == 250_000
    assert "tiktok" in d["coverage"] and d["coverage"]["tiktok"]["under_target"] == 1
    assert d["targets"]["tiktok"] == 250_000
    print("  ok: TikTok ships — rows, coverage, target all present")


def test_tiktok_gate_is_still_one_line():
    """The channel gate must remain ONE configurable list, not scattered
    conditions — pinned in the off direction now that the default is on:
    removing 'tiktok' from ENABLED_CHANNELS must remove every trace."""
    reset_db()
    c = db.get_connection()
    add_post(c, "tt_1", platform="tiktok", post_format="TIKTOK_VIDEO", views=1)
    c.commit()

    original = sc.ENABLED_CHANNELS
    try:
        sc.ENABLED_CHANNELS = tuple(ch for ch in original if ch != "tiktok")
        d = run()
        assert "tiktok" not in d["channels"]
        assert not any(r["channel"] == "tiktok" for r in d["rows"]), (
            "removing 'tiktok' from ENABLED_CHANNELS did not switch it off — "
            "the channel gate is scattered somewhere else and must not be")
        assert "tiktok" not in d["coverage"] and "tiktok" not in d["targets"]
    finally:
        sc.ENABLED_CHANNELS = original
    print("  ok: TikTok gate is still the one ENABLED_CHANNELS line")


def test_an_unknown_channel_is_rejected():
    reset_db()
    try:
        run(channel="myspace")
    except Exception as exc:  # noqa: BLE001 — HTTPException
        assert getattr(exc, "status_code", None) == 422, f"expected 422, got {exc!r}"
        print("  ok: an unknown channel is a 422, not a silent empty list")
        return
    raise AssertionError("an unknown channel was accepted")


# ------------------------------------------------------- 6. no editor anywhere

ROW_FIELDS = {
    # 'title' (2026-07-31): the post's own Sprout caption, added for the text
    # search — public content, already rendered on the pairing queue; never a
    # person's name.
    "title",
    # 'trial' (2026-07-31, operator option i): cadence-surplus trial flag —
    # IG trials are judged on the 100K trial bar and chipped on the card.
    "trial",
    "post_id", "channel", "published_at", "post_format", "views", "target",
    "pct_of_target",
    # The served plain-language stat (PR #64, operator decision 2026-08-09:
    # singles render their vs-target sentence). Formatter-derived from
    # views/target only — no person data can enter through it.
    "stat_sentence", "chance", "parent_event", "parent_event_kind", "permalink",
    "event_date", "event_url", "footage_link", "event_withheld", "event_ambiguous",
}


def add_person(c, pid, name, *, automated=0):
    c.execute("INSERT INTO people(person_id, display_name, is_automated) VALUES(?,?,?)",
              (pid, name, automated))


def link_ticket(c, post_id, permalink, *, task_id="t1", title="clip",
                parent_event=None, top_level_parent=None, content_id=None):
    """A ClickUp-sourced post carrying a Live Link — the only bridge to a ticket."""
    cid = content_id or ("ck_" + task_id)
    c.execute("INSERT OR IGNORE INTO content(content_id, origin, clickup_task_id, title, "
              "parent_event, top_level_parent) VALUES(?, 'clickup', ?, ?, ?, ?)",
              (cid, task_id, title, parent_event, top_level_parent))
    c.execute("INSERT INTO posts(post_id, content_id, platform, permalink, source) "
              "VALUES(?,?,?,?, 'clickup')", ("cp_" + task_id, cid, "youtube", permalink))
    return cid


def register_event(c, task_id, name, *, event_name=None, event_date="2026-05-19",
                   era="live", clickup_url=None, footage_link=None):
    c.execute("INSERT OR REPLACE INTO parent_events(task_id, name, event_name, event_date, "
              "era, clickup_url, footage_link) VALUES(?,?,?,?,?,?,?)",
              (task_id, name, event_name if event_name is not None else name,
               event_date, era, clickup_url, footage_link))


def test_no_editor_attribution_in_the_payload():
    """Non-negotiable: this surface must never name a person.

    The real guarantee is the field allowlist — a name can only reach the client
    through a field, so pinning the exact field set is what makes leakage
    impossible. The substring sweep backs it up, but deliberately skips
    post_format: LinkedIn's only format is LINKEDIN_PERSONAL_POST, which contains
    'person' and would otherwise fail this test on real data for no reason.
    """
    reset_db()
    c = db.get_connection()
    add_post(c, "yt_1", views=1)
    add_post(c, "li_1", platform="linkedin", post_format="LINKEDIN_PERSONAL_POST",
             content_category="VIDEO", views=1)
    c.commit()

    d = run()
    assert len(d["rows"]) == 2, "both seeded posts should qualify"
    for row in d["rows"]:
        assert set(row) == ROW_FIELDS, (
            f"unexpected fields on a row: {sorted(set(row) - ROW_FIELDS)} — every "
            "field on this surface is an allowlist decision, and a person's name "
            "must never become one")

    scanned = {k: v for k, v in d.items() if k != "rows"}
    scanned["rows"] = [{k: v for k, v in r.items() if k != "post_format"}
                       for r in d["rows"]]
    blob = repr(scanned).lower()
    for term in ("editor", "person", "credit", "assignee", "attribution", "email"):
        assert term not in blob, (
            f"the string {term!r} appears in the /api/second-chances payload — this "
            "is an underperformance list and must carry no editor attribution")
    print("  ok: no editor attribution anywhere in the response (LinkedIn included)")


# --------------------------------------------------------- 7. the scoped CTE

def test_scoped_cte_matches_the_shared_helper():
    """The module restates api.LATEST_METRICS_CTE scoped to the cohort for speed.
    A restatement can drift; this asserts it has not. Includes a multi-source
    post, which is the only shape where the two could disagree."""
    reset_db()
    c = db.get_connection()
    add_post(c, "yt_a", views=10)
    add_post(c, "yt_b", views=20)
    # A post carrying BOTH a sprout and a meta row: LATEST_METRICS_CTE MAX-merges
    # across sources, so this is where a naive restatement would diverge.
    add_post(c, "yt_multi", views=30)
    c.execute("INSERT INTO post_metrics(post_id, captured_at, source_system, views) "
              "VALUES('yt_multi','2026-07-28T00:00:00Z','meta',25)")
    c.execute("INSERT INTO post_metrics(post_id, captured_at, source_system, views) "
              "VALUES('yt_a','2026-07-27T00:00:00Z','meta',999)")
    c.commit()

    conn = db.get_connection()
    conn.create_function("post_key", 1, api.post_key, deterministic=True)
    shared = dict(conn.execute(
        api.LATEST_METRICS_CTE + " SELECT post_id, views FROM lm").fetchall())
    mine = {r["post_id"]: r["views"] for r in run()["rows"]}
    for pid, v in mine.items():
        assert v == shared[pid], (
            f"{pid}: the scoped CTE returned {v} but the shared "
            f"api.LATEST_METRICS_CTE returns {shared[pid]} — the performance "
            "restatement has drifted from the helper it stands in for")
    assert mine["yt_a"] == 999, (
        "MAX-merge across sources was lost: yt_a's meta row (999) should win")
    print("  ok: the scoped CTE is digit-identical to api.LATEST_METRICS_CTE")


def test_a_non_sprout_figure_can_win_and_that_is_deliberate():
    """CROSS-SOURCE BEHAVIOUR, pinned because it is a decision, not an accident.

    The metrics scan is deliberately NOT filtered to source_system='sprout'. It
    reads the shared spine (latest per source, then MAX across sources), so this
    surface can never show a different number from Insights or the deck for the
    same post — which is the whole point of the Step 0 Part B merge gate.

    The cost is that a non-Sprout ('meta') figure can win. On the 2026-07-28
    production snapshot that affects ZERO of 1,849 cohort posts (0 with meta >
    sprout, 0 with sprout NULL and meta present), so today the two readings are
    identical — but that is a property of the DATA, not of this code. This test
    exists so the behaviour is enforced and visible rather than accidental: if
    someone later wants strict Sprout-only, THIS test is what should fail and
    force the conversation, and its sibling below covers the NULL case.

    The guard test above cannot cover this: api.LATEST_METRICS_CTE performs the
    same cross-source merge, so both sides would drift together.
    """
    reset_db()
    c = db.get_connection()
    add_post(c, "yt_m", views=10_000)  # sprout
    c.execute("INSERT INTO post_metrics(post_id, captured_at, source_system, views) "
              "VALUES('yt_m','2026-07-28T00:00:00Z','meta',40000)")
    c.commit()
    row = run()["rows"][0]
    assert row["views"] == 40_000, (
        "a higher non-Sprout figure no longer wins. That may be the RIGHT change "
        "— but it means this surface can now disagree with Insights and the deck "
        "for the same post, which Step 0 Part B was gated on. Change deliberately.")
    print("  ok: cross-source MAX is pinned as deliberate (matches the shared spine)")


def test_a_post_with_no_sprout_figure_but_a_meta_one_is_shown_not_excluded():
    """The sharp edge of the decision above, pinned explicitly.

    'No views figure' here means no figure from ANY source, not 'no Sprout
    figure'. A post whose Sprout capture is NULL but which carries a real Meta
    view count is shown with that count, NOT counted in coverage.no_views —
    again so the surface agrees with Insights. Zero posts are in this state on
    the production snapshot. Flagged in the PR as the one open semantic.
    """
    reset_db()
    c = db.get_connection()
    add_post(c, "yt_n", views=None)  # sprout row exists but carries no views
    c.execute("INSERT INTO post_metrics(post_id, captured_at, source_system, views) "
              "VALUES('yt_n','2026-07-28T00:00:00Z','meta',7000)")
    c.commit()
    d = run()
    assert [r["post_id"] for r in d["rows"]] == ["yt_n"], (
        "a post with NULL Sprout views but a real Meta figure was excluded. That "
        "is a defensible reading of 'views from Sprout' — but it is a CHANGE, and "
        "it makes this surface omit a post that Insights still shows.")
    assert d["rows"][0]["views"] == 7_000
    assert d["coverage"]["youtube"]["no_views"] == 0, (
        "the post carries a real figure from another source, so it is not a "
        "no-views exclusion under the current (spine-following) semantic")
    print("  ok: NULL-sprout + present-meta is shown, and that is pinned")


# ----------------------------------------------------------------- 8. video

def test_video_only_and_linkedin_survives_the_format_test():
    reset_db()
    c = db.get_connection()
    add_post(c, "ig_reel", platform="instagram", post_format="INSTAGRAM_REEL", views=1)
    add_post(c, "ig_photo", platform="instagram", post_format="INSTAGRAM_MEDIA",
             content_category="PHOTO", views=1)
    add_post(c, "ig_story", platform="instagram", post_format="INSTAGRAM_STORY",
             content_category="VIDEO", views=1)
    # Every LinkedIn row is LINKEDIN_PERSONAL_POST — no format information at all.
    add_post(c, "li_vid", platform="linkedin", post_format="LINKEDIN_PERSONAL_POST",
             content_category="VIDEO", views=1)
    add_post(c, "li_text", platform="linkedin", post_format="LINKEDIN_PERSONAL_POST",
             content_category="TEXT", views=1)
    c.commit()

    d = run()
    assert "ig_reel" in ids(d)
    assert "ig_photo" not in ids(d), "a static photo post is not video"
    assert "ig_story" not in ids(d), "stories are excluded regardless of category"
    assert "li_vid" in ids(d), (
        "the LinkedIn video was dropped — post_format carries no information on "
        "LinkedIn, so the content_category fallback is load-bearing; without it "
        "LinkedIn silently reports zero video")
    assert "li_text" not in ids(d), "a LinkedIn text post is not video"
    print("  ok: video-only holds, and LinkedIn survives via content_category")


def test_static_formats_never_borrow_impressions():
    """The metric is views. EFFECTIVE_VIEWS_SQL substitutes impressions for
    static formats; this surface must never do that."""
    reset_db()
    c = db.get_connection()
    add_post(c, "ig_reel", platform="instagram", post_format="INSTAGRAM_REEL", views=None)
    c.execute("UPDATE post_metrics SET impressions = 5000000 WHERE post_id='ig_reel'")
    c.commit()
    d = run()
    assert "ig_reel" not in ids(d), (
        "a post with NULL views but large impressions appeared — impressions must "
        "never stand in for views on this surface")
    assert d["coverage"]["instagram"]["no_views"] == 1
    print("  ok: impressions never substitute for views")


# ------------------------------------------------------- honest empty + shape

def test_honest_empty_state_when_everything_cleared_its_target():
    reset_db()
    c = db.get_connection()
    add_post(c, "yt_big", views=sc.VIEWS_TARGETS["youtube"] * 2)
    c.commit()
    d = run()
    assert d["rows"] == [], "nothing was under target, so nothing may be listed"
    assert d["coverage"]["youtube"]["considered"] == 1, (
        "an empty list must still report how many posts were considered — "
        "otherwise 'nothing here' is indistinguishable from 'nothing loaded'")
    assert d["coverage"]["youtube"]["at_or_over"] == 1
    print("  ok: empty state still carries its denominators")


PERMA = "https://www.youtube.com/watch?v=aaaaaaaaaaa"


def test_event_comes_from_the_registry_not_the_free_text():
    """REGRESSION against the old join. Fails on the pre-switch code path.

    The ticket's free-text parent_event says one thing; the parent_events
    registry says another. The registry must win, and the card must carry the
    registry's clean event_name — not the raw "YYYY-MM-DD | Name" free text.
    """
    reset_db()
    c = db.get_connection()
    add_post(c, "yt_1", views=1, permalink=PERMA)
    link_ticket(c, "yt_1", PERMA, task_id="clip1",
                parent_event="2026-05-19 | Founder x Aspire with Emma Grede",
                top_level_parent="EV1")
    register_event(c, "EV1", "2026-05-19 | Founder x Aspire with Emma Grede",
                   event_name="Founder x Aspire with Emma Grede",
                   event_date="2026-05-19",
                   clickup_url="https://app.clickup.com/t/EV1",
                   footage_link="https://drive.google.com/drive/folders/ABC123")
    c.commit()

    row = run()["rows"][0]
    assert row["parent_event_kind"] == "event"
    assert row["parent_event"] == "Founder x Aspire with Emma Grede", (
        f"got {row['parent_event']!r} — the card is still rendering the ticket's "
        "free-text parent_event (with its 'YYYY-MM-DD | ' prefix) instead of the "
        "registry's clean event_name. The registry is the source of event identity.")
    assert row["event_date"] == "2026-05-19", "the registry's structured date is missing"
    assert row["event_url"] == "https://app.clickup.com/t/EV1"
    assert row["footage_link"] == "https://drive.google.com/drive/folders/ABC123", (
        "the Drive footage link is the point of this slice — it must reach the card")
    print("  ok: the event, its date and its links come from the registry")


def test_event_shaped_free_text_without_a_registry_row_is_NOT_an_event():
    """The free-text field carries leaked ticket titles. 8 such rows exist in the
    production DB, e.g. '[IG Carousel] "I need to be a millionaire by 30" ... ]'.
    Rendering one as an event would be a fabrication."""
    reset_db()
    c = db.get_connection()
    add_post(c, "yt_1", views=1, permalink=PERMA)
    link_ticket(c, "yt_1", PERMA, task_id="clip1",
                parent_event='[IG Carousel] "I need to be a millionaire by 30" + March | 2026]',
                top_level_parent="NOT_REGISTERED")
    c.commit()

    row = run()["rows"][0]
    assert row["parent_event_kind"] == "none", (
        f"got kind={row['parent_event_kind']!r} — an event-SHAPED free-text string "
        "with no registry row was treated as a real event. Only the registry "
        "confers event identity.")
    assert row["parent_event"] is None
    assert row["footage_link"] is None
    print("  ok: event-shaped free text without a registry row is not an event")


def test_month_bucket_survives_the_switch_and_reads_neutrally():
    reset_db()
    c = db.get_connection()
    add_post(c, "yt_1", views=1, permalink=PERMA)
    link_ticket(c, "yt_1", PERMA, task_id="clip1",
                parent_event="May - 2026", top_level_parent="MONTHBUCKET")
    c.commit()
    row = run()["rows"][0]
    assert row["parent_event_kind"] == "month_bucket", (
        "a month-bucket parent must still be distinguishable after the registry "
        "switch — otherwise 139 cards collapse into an indistinguishable 'no event'")
    assert row["parent_event"] == "May - 2026"
    assert row["footage_link"] is None, "a month bucket is not an event and has no footage"
    print("  ok: the month-bucket state survives the registry switch")


def test_a_staff_name_on_an_event_is_withheld_and_logged():
    """Non-negotiable: an internal name on an underperformance list would be
    editor-adjacent ranking. External guests stay; staff are withheld."""
    reset_db()
    c = db.get_connection()
    add_person(c, "p1", "Jordan Riley")
    add_post(c, "yt_1", views=1, permalink=PERMA)
    link_ticket(c, "yt_1", PERMA, task_id="clip1", parent_event="x", top_level_parent="EV1")
    register_event(c, "EV1", "2026-05-19 | Founder x Jordan Riley",
                   event_name="Founder x Jordan Riley",
                   footage_link="https://drive.google.com/drive/folders/SECRET")
    c.commit()

    import contextlib
    import io
    err = io.StringIO()
    with contextlib.redirect_stderr(err):
        row = run()["rows"][0]
    assert row["event_withheld"] is True, "a team member's full name was not withheld"
    assert row["parent_event"] is None, "the withheld name still reached the payload"
    assert row["footage_link"] is None, (
        "the footage folder is named after the event, so it must be withheld too — "
        "otherwise the suppression leaks through the link")
    assert row["event_url"] is None
    assert row["parent_event_kind"] == "event", (
        "the card should still say an event exists, just not name it")
    assert "withheld 1 event name" in err.getvalue() and "Jordan Riley" in err.getvalue(), (
        f"the suppression was silent. stderr was {err.getvalue()!r} — a guard that "
        "hides data without a trace cannot be audited")
    print("  ok: a staff full-name is withheld, links suppressed, and logged")


def test_two_events_behind_one_permalink_never_mix_columns():
    """The defect an adversarial review reproduced: independent MAX() per
    registry column let a card show event A's NAME with event B's FOOTAGE LINK,
    sending someone to the wrong shoot's raw material. Columns must come from one
    row, and an ambiguous key must decline to name an event at all."""
    reset_db()
    c = db.get_connection()
    add_post(c, "yt_1", views=1, permalink="https://www.youtube.com/watch?v=aaaaaaaaaaa")
    # Two ClickUp tickets whose Live Links collapse to the SAME post_key.
    link_ticket(c, "yt_1", "https://youtu.be/aaaaaaaaaaa", task_id="clipA",
                parent_event="x", top_level_parent="EV_A")
    link_ticket(c, "yt_1", "https://www.youtube.com/shorts/aaaaaaaaaaa", task_id="clipB",
                parent_event="x", top_level_parent="EV_B")
    register_event(c, "EV_A", "Alpha Event", event_name="Alpha Event",
                   event_date="2026-01-01",
                   clickup_url="https://app.clickup.com/t/EV_A",
                   footage_link="https://drive.google.com/drive/folders/ALPHA")
    register_event(c, "EV_B", "Zulu Event", event_name="Zulu Event",
                   event_date="2026-12-31",
                   clickup_url="https://app.clickup.com/t/EV_B",
                   footage_link="https://drive.google.com/drive/folders/AAA_ZULU")
    c.commit()

    row = run()["rows"][0]
    assert row["event_ambiguous"] is True, (
        "two registered events sit behind this permalink and the card named one "
        "anyway — it cannot know which, and a wrong footage link sends someone to "
        "another shoot's material")
    assert row["parent_event"] is None
    assert row["footage_link"] is None and row["event_url"] is None, (
        "an ambiguous card must not offer a footage link at all")
    # The mixing itself: name and footage must never come from different events.
    assert not (row["parent_event"] == "Zulu Event"
                and row["footage_link"] == "https://drive.google.com/drive/folders/ALPHA")
    print("  ok: an ambiguous permalink declines to name an event; no column mixing")


def test_the_guard_skips_bots_and_single_token_names():
    """Measured on production: `people` holds 2 documented bots (Larry,
    Perplexity Computers) and 5 single-token names. Matching on those censors
    legitimate external events — 'Founder x Larry Ellison' is not about our Larry."""
    reset_db()
    c = db.get_connection()
    add_person(c, "bot", "Larry", automated=1)
    # A TWO-token bot is what actually isolates the is_automated filter: a
    # single-token bot is already excluded by the token rule, so seeding only
    # "Larry" would let the filter be deleted with the suite still green.
    add_person(c, "bot2", "Perplexity Computers", automated=1)
    add_person(c, "single", "Nell")           # real staff, but one token
    add_person(c, "full", "Mateo Grant")
    for i, ev in enumerate(("Founder x Larry Ellison (Oracle)",
                            "Founder x Nell Gonzalez interview",
                            "Founder x Mateo Grant shoot",
                            "Founder x Perplexity Computers Demo")):
        pl = f"https://www.youtube.com/watch?v=zzzzzzzzz{i:02d}"
        add_post(c, f"yt_{i}", views=1, permalink=pl)
        link_ticket(c, f"yt_{i}", pl, task_id=f"clip{i}", parent_event="x",
                    top_level_parent=f"EV{i}")
        register_event(c, f"EV{i}", ev, event_name=ev)
    c.commit()

    by = {r["post_id"]: r for r in run()["rows"]}
    assert by["yt_0"]["event_withheld"] is False, (
        "'Founder x Larry Ellison' was censored by the bot row 'Larry' — automated "
        "credit entities are not team members and must not be match keys")
    assert by["yt_1"]["event_withheld"] is False, (
        "a single-token staff name ('Nell') suppressed an unrelated external "
        "person; one token cannot identify someone inside free text")
    assert by["yt_2"]["event_withheld"] is True, (
        "a real full-name match must still be withheld")
    assert by["yt_3"]["event_withheld"] is False, (
        "'Founder x Perplexity Computers Demo' was censored by the automated credit "
        "entity 'Perplexity Computers' — db/schema.sql:30 documents these as "
        "non-human, and they are not team members")
    print("  ok: bots and single-token names are not match keys; full names still fire")


def test_the_guard_survives_reordering_spacing_and_accents():
    """Hand-typed ClickUp names. A double space, a reversed order or a dropped
    accent must not silently switch the guard off."""
    reset_db()
    c = db.get_connection()
    add_person(c, "p1", "Mateo Grant")
    add_person(c, "p2", "Thomás Wenzel")
    cases = ["Founder x Mateo  Grant shoot",   # double space
             "Founder x Grant, Mateo",          # reversed, punctuated
             "FOUNDER X MATEO GRANT SHOOT",     # case
             "Founder x Thomas Wenzel"]               # accent dropped
    for i, ev in enumerate(cases):
        pl = f"https://www.youtube.com/watch?v=yyyyyyyyy{i:02d}"
        add_post(c, f"yt_{i}", views=1, permalink=pl)
        link_ticket(c, f"yt_{i}", pl, task_id=f"clip{i}", parent_event="x",
                    top_level_parent=f"EV{i}")
        register_event(c, f"EV{i}", ev, event_name=ev)
    c.commit()

    by = {r["post_id"]: r for r in run()["rows"]}
    for i, ev in enumerate(cases):
        assert by[f"yt_{i}"]["event_withheld"] is True, (
            f"the guard did not fire on {ev!r} — normalisation must fold case, "
            "accents, punctuation and word order")
    print("  ok: the guard survives spacing, ordering, case and accent variation")


def test_the_guard_does_not_fire_on_a_partial_word():
    """Substring matching would censor 'Hilarry' for 'Larry' and 'JJ Brown' for
    'JJ B'. Matching is on whole tokens."""
    reset_db()
    c = db.get_connection()
    add_person(c, "p1", "JJ B")
    add_person(c, "p2", "Ann Lee")
    for i, ev in enumerate(("Panel with JJ Brown", "Founder x Leeds Annual Summit")):
        pl = f"https://www.youtube.com/watch?v=xxxxxxxxx{i:02d}"
        add_post(c, f"yt_{i}", views=1, permalink=pl)
        link_ticket(c, f"yt_{i}", pl, task_id=f"clip{i}", parent_event="x",
                    top_level_parent=f"EV{i}")
        register_event(c, f"EV{i}", ev, event_name=ev)
    c.commit()
    by = {r["post_id"]: r for r in run()["rows"]}
    assert by["yt_0"]["event_withheld"] is False, (
        "'JJ Brown' was suppressed by the key 'JJ B' — that is substring, not "
        "token, matching")
    assert by["yt_1"]["event_withheld"] is False, (
        "'Leeds Annual' was suppressed by 'Ann Lee' — tokens must match whole words")
    print("  ok: partial-word collisions do not trigger the guard")


def test_two_staff_first_names_together_are_withheld():
    """Rule 2 of the guard. 4 real staff rows carry only a FIRST name as their
    display_name, so full-name matching cannot see them — and production holds
    exactly one such event, 'Sam+Mateo Q&A'. One first name is not evidence
    ('Founder x Larry Ellison'); two together is. Measured on the 263 production
    event names this fires once, with zero false positives."""
    reset_db()
    c = db.get_connection()
    c.execute("INSERT INTO people(person_id, display_name, drive_email, is_automated) "
              "VALUES('p1','Sam','sam.avery@agency.com',0)")
    c.execute("INSERT INTO people(person_id, display_name, drive_email, is_automated) "
              "VALUES('p2','Mateo Grant','mateo.grant@agency.com',0)")
    c.execute("INSERT INTO people(person_id, display_name, drive_email, is_automated) "
              "VALUES('p3','Nell','nell.tate@agency.com',0)")
    for i, ev in enumerate(("Sam+Mateo Q&A",            # two staff first names
                            "Founder x Larry Ellison (Oracle)",  # zero
                            "Netflix Series Clips (Slack - Nell)")):  # exactly one
        pl = f"https://www.youtube.com/watch?v=vvvvvvvvv{i:02d}"
        add_post(c, f"yt_{i}", views=1, permalink=pl)
        link_ticket(c, f"yt_{i}", pl, task_id=f"clip{i}", parent_event="x",
                    top_level_parent=f"EV{i}")
        register_event(c, f"EV{i}", ev, event_name=ev)
    c.commit()

    by = {r["post_id"]: r for r in run()["rows"]}
    assert by["yt_0"]["event_withheld"] is True, (
        "'Sam+Mateo Q&A' names two internal people and was rendered — both "
        "have single-token display names, so only the two-first-names rule can "
        "catch this")
    assert by["yt_1"]["event_withheld"] is False, "zero staff names must render"
    assert by["yt_2"]["event_withheld"] is False, (
        "a SINGLE staff first name suppressed an event — that is the "
        "'Founder x Larry Ellison' false positive the rule exists to avoid")
    print("  ok: two staff first names together are withheld; one alone is not")


def test_a_registry_row_with_a_blank_event_name_is_still_an_event():
    """event_name is nullable; parent_events.name is NOT NULL. A blank
    event_name must fall back, never print 'no event on this post' over a real
    event with a real footage link."""
    reset_db()
    c = db.get_connection()
    for i, nm in enumerate((None, "", "   ")):
        pl = f"https://www.youtube.com/watch?v=wwwwwwwww{i:02d}"
        add_post(c, f"yt_{i}", views=1, permalink=pl)
        link_ticket(c, f"yt_{i}", pl, task_id=f"clip{i}", parent_event="x",
                    top_level_parent=f"EV{i}")
        register_event(c, f"EV{i}", "2026-05-06 | Piece of the Game Event",
                       event_name=nm,
                       footage_link="https://drive.google.com/drive/folders/REAL")
    c.commit()
    for r in run()["rows"]:
        assert r["parent_event_kind"] == "event", (
            f"a registry row with event_name={r['parent_event']!r} rendered as "
            "'no event on this post' — an affirmative falsehood over a real event")
        assert r["parent_event"] == "2026-05-06 | Piece of the Game Event"
        assert r["footage_link"] == "https://drive.google.com/drive/folders/REAL", (
            "the real footage link was dropped along with the blank name")
    print("  ok: a blank event_name falls back to the raw ticket name")


def test_hostile_urls_and_dates_never_reach_the_payload():
    """parent_events.clickup_url / footage_link / event_date are uncontrolled
    ClickUp input. The client refuses non-http schemes, but the API is its own
    contract."""
    reset_db()
    c = db.get_connection()
    add_post(c, "yt_1", views=1, permalink=PERMA)
    link_ticket(c, "yt_1", PERMA, task_id="clip1", parent_event="x", top_level_parent="EV1")
    register_event(c, "EV1", "Evil Event", event_name="Evil Event",
                   event_date="not-a-date",
                   clickup_url="javascript:alert(document.cookie)",
                   footage_link="javascript:alert(1)")
    c.commit()
    row = run()["rows"][0]
    assert row["footage_link"] is None, "a javascript: URL reached the payload"
    assert row["event_url"] is None, "a javascript: URL reached the payload"
    assert row["event_date"] is None, "a malformed date reached the payload"
    assert row["parent_event"] == "Evil Event"
    print("  ok: non-http URLs and malformed dates are dropped server-side")


def test_an_external_guest_name_is_kept():
    """The guard must not swallow legitimate external counterparties. Measured:
    'Mateo Sully' (external interviewee) collides on FIRST name with team
    member 'Mateo Grant' — which is exactly why matching is full-name only."""
    reset_db()
    c = db.get_connection()
    add_person(c, "p1", "Mateo Grant")
    add_post(c, "yt_1", views=1, permalink=PERMA)
    link_ticket(c, "yt_1", PERMA, task_id="clip1", parent_event="x", top_level_parent="EV1")
    register_event(c, "EV1", "2026-03-16 | Mateo Sully Article Interview",
                   event_name="Mateo Sully Article Interview")
    c.commit()
    row = run()["rows"][0]
    assert row["event_withheld"] is False, (
        "a legitimate external event was suppressed on a FIRST-name collision with "
        "a team member — the guard must match full names only")
    assert row["parent_event"] == "Mateo Sully Article Interview"
    print("  ok: external guest names survive; the guard is full-name only")


def test_an_event_with_no_footage_link_says_so_rather_than_blank():
    reset_db()
    c = db.get_connection()
    add_post(c, "yt_1", views=1, permalink=PERMA)
    link_ticket(c, "yt_1", PERMA, task_id="clip1", parent_event="x", top_level_parent="EV1")
    register_event(c, "EV1", "2026-05-06 | Piece of the Game Event",
                   event_name="Piece of the Game Event", footage_link=None)
    c.commit()
    row = run()["rows"][0]
    assert row["parent_event_kind"] == "event"
    assert row["footage_link"] is None, (
        "absence must be explicit in the payload so the card can say so — the UI "
        "renders 'no footage link on this event' for exactly this case")
    print("  ok: a footage-less event is explicit, not blank")


def test_parent_event_is_classified_never_a_silent_blank():
    """A month bucket ('May - 2026') is a filing container, not an event.
    Presenting it as one would imply a moment grouping that does not exist."""
    reset_db()
    c = db.get_connection()
    add_post(c, "yt_1", views=1, permalink="https://www.youtube.com/watch?v=aaaaaaaaaaa")
    add_post(c, "yt_2", views=1, permalink="https://www.youtube.com/watch?v=bbbbbbbbbbb")
    add_post(c, "yt_3", views=1, permalink="https://www.youtube.com/watch?v=ccccccccccc")
    # yt_1 -> month bucket (no registry row). yt_2 -> a REGISTERED event: since
    # the switch, only a parent_events row makes something an event.
    for cid, task, parent, tlp, link in (
        ("ck1", "t1", "May - 2026", "MONTHBUCKET",
         "https://www.youtube.com/watch?v=aaaaaaaaaaa"),
        ("ck2", "t2", "2026-05-19 | Founder x Aspire", "EV1",
         "https://www.youtube.com/watch?v=bbbbbbbbbbb"),
    ):
        c.execute("INSERT INTO content(content_id, origin, clickup_task_id, parent_event, "
                  "top_level_parent) VALUES(?, 'clickup', ?, ?, ?)", (cid, task, parent, tlp))
        c.execute("INSERT INTO posts(post_id, content_id, platform, permalink, source) "
                  "VALUES(?,?,'youtube',?, 'clickup')", ("cp_" + cid, cid, link))
    register_event(c, "EV1", "2026-05-19 | Founder x Aspire", event_name="Founder x Aspire")
    c.commit()

    by = {r["post_id"]: r for r in run()["rows"]}
    assert by["yt_1"]["parent_event_kind"] == "month_bucket", (
        "'May - 2026' is a monthly filing ticket, not an event — labelling it as "
        "an event implies a moment grouping the data does not support")
    assert by["yt_2"]["parent_event_kind"] == "event"
    assert by["yt_3"]["parent_event_kind"] == "none"
    assert by["yt_3"]["parent_event"] is None
    print("  ok: parent events are classified event/month_bucket/none, never blank")


def test_every_row_states_its_chance_number():
    reset_db()
    c = db.get_connection()
    add_post(c, "yt_1", views=1)
    c.commit()
    assert all(r["chance"] == 1 for r in run()["rows"]), (
        "every existing post is on its first chance in this slice")
    print("  ok: chance number present on every row")


def test_the_surface_states_its_own_limits():
    reset_db()
    c = db.get_connection()
    add_post(c, "yt_1", views=1)
    c.commit()
    d = run()
    note = d["grouping_note"].lower()
    assert "automatic cross-channel grouping is not available" in note \
        and "confirmed" in note and "two" in note and "cards" in note, (
        "the payload must carry the cross-channel-grouping disclaimer in plain "
        "language — that the same cut on two channels shows as two cards and the "
        "section cannot tell they are related. It is a stated requirement of the "
        f"feature, not a tooltip. Got: {d['grouping_note']!r}")
    assert d["nudge_note"], "the no-implied-success-rate note must be present"
    for word in ("improve", "boost", "will perform", "success rate"):
        assert word not in d["nudge_note"].lower(), (
            f"the nudge copy implies a measured outcome ({word!r}); re-editing "
            "has not been shown to help or hurt")
    print("  ok: the surface carries its own honesty notes")


def test_sorts_are_validated_and_ordered():
    reset_db()
    c = db.get_connection()
    add_post(c, "yt_lo", views=1_000, published_at="2026-05-01T00:00:00Z")
    add_post(c, "yt_hi", views=80_000, published_at="2026-06-01T00:00:00Z")
    c.commit()
    assert [r["post_id"] for r in run(sort="views")["rows"]] == ["yt_hi", "yt_lo"]
    assert [r["post_id"] for r in run(sort="recent")["rows"]] == ["yt_hi", "yt_lo"]
    assert [r["post_id"] for r in run(sort="shortfall")["rows"]] == ["yt_lo", "yt_hi"], (
        "'shortfall' must put the furthest-from-target first")
    try:
        run(sort="nonsense")
    except Exception as exc:  # noqa: BLE001 — HTTPException
        assert getattr(exc, "status_code", None) == 422
        print("  ok: sorts order correctly and an unknown sort is a 422")
        return
    raise AssertionError("an unknown sort was accepted")


def main() -> int:
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    failed = 0
    print(f"running {len(tests)} second-chances tests\n")
    for t in tests:
        try:
            t()
        except AssertionError as exc:
            failed += 1
            print(f"  FAIL: {t.__name__}: {exc}")
        except Exception as exc:  # noqa: BLE001
            failed += 1
            print(f"  ERROR: {t.__name__}: {type(exc).__name__}: {exc}")
    print("\n" + "=" * 50)
    print("ALL PASSED" if not failed else f"{failed} TEST(S) FAILED")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())

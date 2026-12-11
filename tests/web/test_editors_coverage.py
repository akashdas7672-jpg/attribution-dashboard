"""Coverage-join tests for /api/editors — the editor metrics surface (previously
untested).

Focus: the content_id-divergence BRIDGE (Option A). A file-link ClickUp ticket writes
its Live-Link post onto a `drive_file_id` content row, while the editor credit lives on
`clickup:<task_id>`. The two rows share `content.clickup_task_id`, and the editors query
bridges credit -> ticket -> sibling content -> post, so coverage fires anyway.

No network, no pytest. Run directly:
    ./.venv/bin/python tests/web/test_editors_coverage.py

Temp DB via ATTRIBUTION_DB_PATH (real attribution.db untouched).
"""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

# Point BOTH db.py and web/api.py at a throwaway DB before importing them.
_TMP = tempfile.mkdtemp(prefix="editors_test_")
os.environ["ATTRIBUTION_DB_PATH"] = str(Path(_TMP) / "test.db")

from db import db  # noqa: E402
from web import api  # noqa: E402


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #
PERMA = "https://www.instagram.com/p/AAA/"


def reset_db():
    path = Path(os.environ["ATTRIBUTION_DB_PATH"])
    if path.exists():
        path.unlink()
    db.init_db()


def seed_common(c):
    """One editor + one metric-bearing Sprout post at PERMA (impressions 500k)."""
    c.execute("INSERT INTO people(person_id, display_name, drive_email, active) "
              "VALUES('ed','Ed Itor','ed@agency.com',1)")
    c.execute("INSERT INTO content(content_id, origin) VALUES('sprout:1','sprout')")
    c.execute("INSERT INTO posts(post_id, content_id, platform, permalink, source, published_at) "
              "VALUES('sp1','sprout:1','instagram',?,'sprout','2026-05-01')", (PERMA,))
    c.execute("INSERT INTO post_metrics(post_id, captured_at, source_system, impressions, reach) "
              "VALUES('sp1','2026-05-02','sprout',500000,250000)")


def editors():
    # Explicit args so FastAPI's Query(...) defaults are real values, not FieldInfo.
    return api.editors(platform=None, format=None, start=None, end=None,
                       include_replies=False, limit=200)


def ed_row():
    return next(r for r in editors()["rows"] if r["person_id"] == "ed")


# --------------------------------------------------------------------------- #
# Scenarios
# --------------------------------------------------------------------------- #
def test_diverged_file_link_bridges():
    # Credit on clickup:T1; the Live-Link post is on the drive_file_id row (DRIVEFILE),
    # which shares clickup_task_id='T1'. The bridge must light coverage.
    reset_db()
    c = db.get_connection()
    seed_common(c)
    c.execute("INSERT INTO content(content_id, origin, clickup_task_id) VALUES('clickup:T1','clickup','T1')")
    c.execute("INSERT INTO content(content_id, origin, clickup_task_id, source_drive_url) "
              "VALUES('DRIVEFILE','clickup','T1','http://drive/x')")
    c.execute("INSERT INTO credits(content_id, person_id, role, source, attribution_method) "
              "VALUES('clickup:T1','ed','editor','clickup','assignee')")
    c.execute("INSERT INTO posts(post_id, content_id, platform, permalink, source) "
              "VALUES('cp1','DRIVEFILE','instagram',?,'clickup')", (PERMA,))
    c.commit()
    c.close()
    ed = ed_row()
    assert ed["linked_items"] == 1, f"bridge must light coverage for the file-link case: {ed}"
    assert ed["impressions"] == 500000, ed
    assert ed["content_count"] == 1, "content_count counts the credit's row (clickup:T1)"
    print("  ok: diverged file-link post bridges via clickup_task_id -> coverage 0->1")


def test_converged_folder_case_still_works():
    # No regression: a folder/no-file-link ticket whose post is directly on clickup:T2.
    reset_db()
    c = db.get_connection()
    seed_common(c)
    c.execute("INSERT INTO content(content_id, origin, clickup_task_id) VALUES('clickup:T2','clickup','T2')")
    c.execute("INSERT INTO credits(content_id, person_id, role, source, attribution_method) "
              "VALUES('clickup:T2','ed','editor','clickup','assignee')")
    c.execute("INSERT INTO posts(post_id, content_id, platform, permalink, source) "
              "VALUES('cp2','clickup:T2','instagram',?,'clickup')", (PERMA,))
    c.commit()
    c.close()
    ed = ed_row()
    assert ed["linked_items"] == 1 and ed["impressions"] == 500000, ed
    print("  ok: converged folder/direct case still resolves coverage")


def test_no_double_count_direct_plus_sibling():
    # Same ticket has a post on BOTH its clickup:T3 row AND a sibling drive_file_id row,
    # same permalink -> still ONE linked item and metrics counted ONCE.
    reset_db()
    c = db.get_connection()
    seed_common(c)
    c.execute("INSERT INTO content(content_id, origin, clickup_task_id) VALUES('clickup:T3','clickup','T3')")
    c.execute("INSERT INTO content(content_id, origin, clickup_task_id) VALUES('DRIVEFILE3','clickup','T3')")
    c.execute("INSERT INTO credits(content_id, person_id, role, source, attribution_method) "
              "VALUES('clickup:T3','ed','editor','clickup','assignee')")
    c.execute("INSERT INTO posts(post_id, content_id, platform, permalink, source) "
              "VALUES('cp3a','clickup:T3','instagram',?,'clickup')", (PERMA,))
    c.execute("INSERT INTO posts(post_id, content_id, platform, permalink, source) "
              "VALUES('cp3b','DRIVEFILE3','instagram',?,'clickup')", (PERMA,))
    c.commit()
    c.close()
    ed = ed_row()
    assert ed["linked_items"] == 1, f"one ticket = one linked item: {ed}"
    assert ed["impressions"] == 500000, f"metrics must not double from direct+sibling posts: {ed}"
    print("  ok: duplicate clickup posts (direct + sibling) don't double-count")


def test_no_bridge_no_coverage():
    # Honesty floor: a credit whose ticket has NO Live-Link post anywhere -> coverage 0.
    reset_db()
    c = db.get_connection()
    seed_common(c)
    c.execute("INSERT INTO content(content_id, origin, clickup_task_id) VALUES('clickup:T4','clickup','T4')")
    c.execute("INSERT INTO credits(content_id, person_id, role, source, attribution_method) "
              "VALUES('clickup:T4','ed','editor','clickup','assignee')")
    c.commit()
    c.close()
    ed = ed_row()
    assert ed["linked_items"] == 0 and ed["impressions"] == 0, ed
    assert ed["content_count"] == 1
    print("  ok: no Live-Link post -> coverage stays 0 (honest)")


def test_sibling_not_leaked_across_tickets():
    # The bridge must not attribute one ticket's post to ANOTHER ticket's editor: a
    # drive_file_id row carries only ONE clickup_task_id, so a different ticket misses it.
    reset_db()
    c = db.get_connection()
    seed_common(c)
    c.execute("INSERT INTO people(person_id, display_name, drive_email, active) "
              "VALUES('other','Other Ed','other@agency.com',1)")
    # ed's ticket T5 owns the drive_file_id post; other's ticket T6 shares nothing.
    c.execute("INSERT INTO content(content_id, origin, clickup_task_id) VALUES('clickup:T5','clickup','T5')")
    c.execute("INSERT INTO content(content_id, origin, clickup_task_id) VALUES('DF5','clickup','T5')")
    c.execute("INSERT INTO content(content_id, origin, clickup_task_id) VALUES('clickup:T6','clickup','T6')")
    c.execute("INSERT INTO credits(content_id, person_id, role, source, attribution_method) "
              "VALUES('clickup:T5','ed','editor','clickup','assignee')")
    c.execute("INSERT INTO credits(content_id, person_id, role, source, attribution_method) "
              "VALUES('clickup:T6','other','editor','clickup','assignee')")
    c.execute("INSERT INTO posts(post_id, content_id, platform, permalink, source) "
              "VALUES('cp5','DF5','instagram',?,'clickup')", (PERMA,))
    c.commit()
    c.close()
    rows = {r["person_id"]: r for r in editors()["rows"]}
    assert rows["ed"]["linked_items"] == 1, rows["ed"]
    assert rows["other"]["linked_items"] == 0, f"other ticket must NOT inherit ed's post: {rows['other']}"
    print("  ok: bridge is ticket-scoped — no cross-editor leakage")


def seed_pair(c, *, sprout_permalink, live_permalink, impr=400000):
    """One editor credited on clickup:T, whose Live Link (live_permalink) should match a
    metric-bearing Sprout post at sprout_permalink IFF post_key() reduces both to the same
    (platform, post_id) key — regardless of URL format."""
    c.execute("INSERT INTO people(person_id, display_name, drive_email, active) "
              "VALUES('ed','Ed Itor','ed@agency.com',1)")
    c.execute("INSERT INTO content(content_id, origin) VALUES('sprout:1','sprout')")
    c.execute("INSERT INTO posts(post_id, content_id, platform, permalink, source, published_at) "
              "VALUES('sp1','sprout:1','x',?,'sprout','2026-05-01')", (sprout_permalink,))
    c.execute("INSERT INTO post_metrics(post_id, captured_at, source_system, impressions) "
              "VALUES('sp1','2026-05-02','sprout',?)", (impr,))
    c.execute("INSERT INTO content(content_id, origin, clickup_task_id) VALUES('clickup:T','clickup','T')")
    c.execute("INSERT INTO credits(content_id, person_id, role, source, attribution_method) "
              "VALUES('clickup:T','ed','editor','clickup','assignee')")
    c.execute("INSERT INTO posts(post_id, content_id, platform, permalink, source) "
              "VALUES('cp1','clickup:T','x',?,'clickup')", (live_permalink,))


def test_match_youtube_format_variant():
    reset_db()
    c = db.get_connection()
    seed_pair(c, sprout_permalink="https://www.youtube.com/watch?v=QFakeFak050",
                 live_permalink="https://youtu.be/QFakeFak050?si=abc")
    c.commit()
    c.close()
    ed = ed_row()
    assert ed["linked_items"] == 1 and ed["impressions"] == 400000, ed
    print("  ok: youtu.be Live Link matches youtube.com/watch?v Sprout post")


def test_match_instagram_reel_vs_p_query_stripped():
    reset_db()
    c = db.get_connection()
    seed_pair(c, sprout_permalink="https://www.instagram.com/reel/DFakeFak042/",
                 live_permalink="https://www.instagram.com/p/DFakeFak042/?igsh=x&hl=en")
    c.commit()
    c.close()
    assert ed_row()["linked_items"] == 1, "instagram /p must match /reel; query params stripped"
    print("  ok: instagram /p Live Link matches /reel Sprout post (query stripped)")


def test_facebook_pfbid_no_coverage():
    reset_db()
    c = db.get_connection()
    seed_pair(c, sprout_permalink="https://www.facebook.com/founder/posts/pfbid0UAU",
                 live_permalink="https://www.facebook.com/founder/posts/pfbid0UAU")
    c.commit()
    c.close()
    ed = ed_row()
    assert ed["linked_items"] == 0 and ed["impressions"] == 0, f"facebook must NOT match: {ed}"
    print("  ok: facebook pfbid (even byte-identical) -> no coverage (known miss, not a false credit)")


def test_facebook_numeric_live_link_bridges():
    # THE fb: spine: a numeric FB Live Link bridges to the Sprout post even though the
    # two URLs carry DIFFERENT page segments — the page-id namespaces differ per source
    # (0/4,352 agree in live data), so only the story id may join.
    reset_db()
    c = db.get_connection()
    seed_pair(c, sprout_permalink="https://www.facebook.com/649999999999006/posts/1899999999999002",
                 live_permalink="https://www.facebook.com/founder/posts/1899999999999002")
    c.commit()
    c.close()
    ed = ed_row()
    assert ed["linked_items"] == 1 and ed["impressions"] == 400000, f"fb story id must bridge: {ed}"
    print("  ok: facebook numeric Live Link bridges across page-id namespaces (fb:p:)")


def test_facebook_reel_bridges_and_spaces_stay_apart():
    # /reel/<id> bridges reel-to-reel (fb:v:), and a numerically-equal story-form URL
    # must NOT ride on it — the video-id and story-id spaces never cross-join.
    reset_db()
    c = db.get_connection()
    seed_pair(c, sprout_permalink="https://www.facebook.com/reel/999999999999008/",
                 live_permalink="https://www.facebook.com/reel/999999999999008")
    c.commit()
    c.close()
    assert ed_row()["linked_items"] == 1, "reel Live Link must bridge to the sprout reel"
    reset_db()
    c = db.get_connection()
    seed_pair(c, sprout_permalink="https://www.facebook.com/reel/999999999999008/",
                 live_permalink="https://www.facebook.com/page/posts/999999999999008")
    c.commit()
    c.close()
    assert ed_row()["linked_items"] == 0, "story-form URL must NOT join a reel's video id"
    print("  ok: fb:v: reel bridge works; fb:p:/fb:v: spaces never cross-join")


def test_no_extractable_id_no_coverage():
    reset_db()
    c = db.get_connection()
    seed_pair(c, sprout_permalink="https://www.instagram.com/founderhq/",
                 live_permalink="https://www.instagram.com/founderhq/")
    c.commit()
    c.close()
    assert ed_row()["linked_items"] == 0, "no extractable post-id must abstain (no fuzzy fallback)"
    print("  ok: no extractable post-id -> no coverage")


# --------------------------------------------------------------------------- #
# Option A — exact content_id self-match for `sprout:` content (Larry/Perplexity).
# A credit on a Sprout post reaches its OWN metrics by content_id, bypassing the
# post_key permalink bridge (which abstains on Facebook). Scoped to `sprout:` so
# human ClickUp-content numbers are untouched.
# --------------------------------------------------------------------------- #
def _automated(c, pid, name):
    c.execute("INSERT INTO people(person_id, display_name, active, is_automated) "
              "VALUES(?,?,1,1)", (pid, name))


def test_sprout_fb_self_matches_despite_postkey_abstain():
    # THE Perplexity fix: FB content (post_key ABSTAINS) self-matches its own metrics.
    reset_db()
    c = db.get_connection()
    _automated(c, "perp", "Perplexity Computers")
    c.execute("INSERT INTO content(content_id, origin) VALUES('sprout:fb1','sprout')")
    c.execute("INSERT INTO posts(post_id, content_id, platform, permalink, native_post_id, "
              "post_format, source, published_at) VALUES('spfb','sprout:fb1','facebook',"
              "'https://www.facebook.com/123/posts/pfbidXYZ','143_1','FACEBOOK_POST','sprout','2026-06-10')")
    c.execute("INSERT INTO post_metrics(post_id, captured_at, source_system, impressions, reach) "
              "VALUES('spfb','2026-06-11','sprout',900000,400000)")
    c.execute("INSERT INTO credits(content_id, person_id, role, source, attribution_method) "
              "VALUES('sprout:fb1','perp','editor','automated','automated_rule')")
    c.commit()
    c.close()
    row = next(r for r in editors()["rows"] if r["person_id"] == "perp")
    assert row["linked_items"] == 1, f"sprout FB must self-match by id despite post_key abstain: {row}"
    assert row["impressions"] == 900000 and row["reach"] == 400000, row
    assert row["is_automated"] is True, row
    print("  ok: sprout FB content self-matches its own metrics (post_key FB abstain bypassed)")


def test_sprout_threads_both_paths_no_double_count():
    # Larry's threads/X case: post_key DOES resolve, so the row matches via BOTH paths —
    # UNION must dedup so impressions count ONCE.
    reset_db()
    c = db.get_connection()
    _automated(c, "larry", "Larry")
    c.execute("INSERT INTO content(content_id, origin) VALUES('sprout:th1','sprout')")
    c.execute("INSERT INTO posts(post_id, content_id, platform, permalink, post_format, source, published_at) "
              "VALUES('spth','sprout:th1','threads','https://www.threads.com/@founderhq/post/ABC',"
              "'THREADS_POST','sprout','2026-06-10')")
    c.execute("INSERT INTO post_metrics(post_id, captured_at, source_system, impressions) "
              "VALUES('spth','2026-06-11','sprout',600000)")
    c.execute("INSERT INTO credits(content_id, person_id, role, source, attribution_method) "
              "VALUES('sprout:th1','larry','editor','automated','automated_rule')")
    c.commit()
    c.close()
    row = next(r for r in editors()["rows"] if r["person_id"] == "larry")
    assert row["linked_items"] == 1, f"one content = one linked item even when both paths match: {row}"
    assert row["impressions"] == 600000, f"impressions counted ONCE (UNION dedup), not doubled: {row}"
    print("  ok: sprout threads matches via post_key AND self-match but UNION dedups (no double-count)")


def test_clickup_content_not_self_matched():
    # REGRESSION GATE (unit): the self-match is scoped to `sprout:` content, so a human's
    # ClickUp FB content (post_key abstains) is NOT rescued — human numbers stay untouched.
    reset_db()
    c = db.get_connection()
    c.execute("INSERT INTO people(person_id, display_name, drive_email, active) "
              "VALUES('hum','Human Ed','h@agency.com',1)")
    c.execute("INSERT INTO content(content_id, origin, clickup_task_id) VALUES('clickup:T','clickup','T')")
    c.execute("INSERT INTO posts(post_id, content_id, platform, permalink, post_format, source, published_at) "
              "VALUES('cpfb','clickup:T','facebook','https://www.facebook.com/123/posts/pfbidQ',"
              "'FACEBOOK_POST','clickup','2026-06-10')")
    c.execute("INSERT INTO post_metrics(post_id, captured_at, source_system, impressions) "
              "VALUES('cpfb','2026-06-11','sprout',700000)")
    c.execute("INSERT INTO credits(content_id, person_id, role, source, attribution_method) "
              "VALUES('clickup:T','hum','editor','clickup','assignee')")
    c.commit()
    c.close()
    row = next(r for r in editors()["rows"] if r["person_id"] == "hum")
    assert row["linked_items"] == 0, f"clickup content must NOT self-match (scoped to sprout:): {row}"
    assert row["impressions"] == 0, f"human ClickUp numbers must be untouched by the self-match: {row}"
    print("  ok: clickup content is NOT self-matched (sprout-scoped) — human numbers protected")


PERMA2 = "https://www.instagram.com/p/BBB/"


def test_completed_linked_single_grain():
    # THE banner-grain fix: completed_linked counts a ticket ONLY when it is BOTH
    # 'complete' AND matched (all-time) — a strict subset of completed_count. Unstatused
    # sprout: auto-credits (Larry/Perplexity) and not-yet-complete linked tickets still
    # count in linked_items / matched_posts (post grain) but never inflate the ticket-
    # grain pair, so the team banner can't read 8748-of-896 again.
    reset_db()
    c = db.get_connection()
    seed_common(c)  # sp1: metric-bearing sprout post at PERMA (content sprout:1)
    # a second metric-bearing sprout post for the not-complete ticket
    c.execute("INSERT INTO content(content_id, origin) VALUES('sprout:2','sprout')")
    c.execute("INSERT INTO posts(post_id, content_id, platform, permalink, source, published_at) "
              "VALUES('sp2','sprout:2','instagram',?,'sprout','2026-05-01')", (PERMA2,))
    c.execute("INSERT INTO post_metrics(post_id, captured_at, source_system, impressions) "
              "VALUES('sp2','2026-05-02','sprout',100)")
    # T1: complete + linked -> the ONLY completed_linked ticket
    c.execute("INSERT INTO content(content_id, origin, clickup_task_id, clickup_status) "
              "VALUES('clickup:T1','clickup','T1','complete')")
    c.execute("INSERT INTO credits(content_id, person_id, role, source, attribution_method) "
              "VALUES('clickup:T1','ed','editor','clickup','assignee')")
    c.execute("INSERT INTO posts(post_id, content_id, platform, permalink, source) "
              "VALUES('cp1','clickup:T1','instagram',?,'clickup')", (PERMA,))
    # T2: complete, NOT linked
    c.execute("INSERT INTO content(content_id, origin, clickup_task_id, clickup_status) "
              "VALUES('clickup:T2','clickup','T2','complete')")
    c.execute("INSERT INTO credits(content_id, person_id, role, source, attribution_method) "
              "VALUES('clickup:T2','ed','editor','clickup','assignee')")
    # T3: linked but still 'in progress' -> in linked_items, NOT in completed_linked
    c.execute("INSERT INTO content(content_id, origin, clickup_task_id, clickup_status) "
              "VALUES('clickup:T3','clickup','T3','in progress')")
    c.execute("INSERT INTO credits(content_id, person_id, role, source, attribution_method) "
              "VALUES('clickup:T3','ed','editor','clickup','assignee')")
    c.execute("INSERT INTO posts(post_id, content_id, platform, permalink, source) "
              "VALUES('cp3','clickup:T3','instagram',?,'clickup')", (PERMA2,))
    # unstatused sprout: auto-credit (the Larry shape) — self-matches its own post
    c.execute("INSERT INTO credits(content_id, person_id, role, source, attribution_method) "
              "VALUES('sprout:1','ed','editor','automated','automated_rule')")
    c.commit()
    c.close()
    d = editors()
    ed = next(r for r in d["rows"] if r["person_id"] == "ed")
    assert ed["completed_count"] == 2, ed          # T1 + T2
    assert ed["completed_linked"] == 1, ed         # T1 only — subset of completed_count
    assert ed["linked_items"] == 3, ed             # T1 + T3 + sprout:1 (post grain keeps them)
    t = d["totals"]
    assert t["completed_distinct"] == 2 and t["completed_linked"] == 1, t
    # post grain: sp1 (via T1 AND the self-match — once) + sp2 = 2 matched of 2 metric posts
    assert t["matched_posts"] == 2 and t["metric_posts"] == 2, t
    print("  ok: completed_linked is a strict completed-subset; post grain reported separately")


def test_completed_linked_team_distinct_not_summed():
    # Two editors credited on the SAME completed linked ticket: per-editor rows each
    # report completed_linked=1, but the TEAM total counts the ticket ONCE (the old
    # banner summed per-editor rows and double-counted multi-credited content).
    reset_db()
    c = db.get_connection()
    seed_common(c)
    c.execute("INSERT INTO people(person_id, display_name, drive_email, active) "
              "VALUES('ed2','Second Ed','ed2@agency.com',1)")
    c.execute("INSERT INTO content(content_id, origin, clickup_task_id, clickup_status) "
              "VALUES('clickup:T1','clickup','T1','complete')")
    for pid in ("ed", "ed2"):
        c.execute("INSERT INTO credits(content_id, person_id, role, source, attribution_method) "
                  "VALUES('clickup:T1',?,'editor','clickup','assignee')", (pid,))
    c.execute("INSERT INTO posts(post_id, content_id, platform, permalink, source) "
              "VALUES('cp1','clickup:T1','instagram',?,'clickup')", (PERMA,))
    c.commit()
    c.close()
    d = editors()
    rows = {r["person_id"]: r for r in d["rows"]}
    assert rows["ed"]["completed_linked"] == 1 and rows["ed2"]["completed_linked"] == 1, rows
    assert d["totals"]["completed_linked"] == 1, d["totals"]
    assert d["totals"]["completed_distinct"] == 1, d["totals"]
    print("  ok: team totals are cross-editor DISTINCT (multi-credited ticket counts once)")


def _seed_completed_ticket(went_live_at):
    """One completed, credited, Live-Link-matched ticket dated `went_live_at`."""
    reset_db()
    c = db.get_connection()
    seed_common(c)  # sp1 published 2026-05-01
    c.execute("INSERT INTO content(content_id, origin, clickup_task_id, clickup_status, "
              "went_live_at) VALUES('clickup:T1','clickup','T1','complete',?)", (went_live_at,))
    c.execute("INSERT INTO credits(content_id, person_id, role, source, attribution_method) "
              "VALUES('clickup:T1','ed','editor','clickup','assignee')")
    c.execute("INSERT INTO posts(post_id, content_id, platform, permalink, source) "
              "VALUES('cp1','clickup:T1','instagram',?,'clickup')", (PERMA,))
    c.commit()
    c.close()


def test_ticket_grain_windows_with_the_selected_range():
    # THE 2026-07-22 fix. The card put three populations in one visual row and let two of
    # them ignore the date filter: at 30d the coverage bar stayed all-time while the
    # windowed stat beside it collapsed. Every stat now moves with the range TOGETHER.
    # The ticket-grain pair windows on the CONTENT-date axis (a ticket that never
    # published still has a date; the post axis cannot date an unlinked ticket).
    _seed_completed_ticket("2026-07-15")
    inside = api.editors(platform=None, format=None, start="2026-07-01", end="2026-07-31",
                         include_replies=False, limit=200)
    ed = next(r for r in inside["rows"] if r["person_id"] == "ed")
    assert ed["completed_count"] == 1 and ed["completed_linked"] == 1, ed
    assert ed["content_count"] == 1, ed

    outside = api.editors(platform=None, format=None, start="2026-08-01", end="2026-08-31",
                          include_replies=False, limit=200)
    ed2 = next(r for r in outside["rows"] if r["person_id"] == "ed")
    assert ed2["completed_count"] == 0, f"denominator must window: {ed2}"
    assert ed2["completed_linked"] == 0, f"numerator must window WITH it: {ed2}"
    assert ed2["content_count"] == 0, f"total content must window too: {ed2}"
    assert outside["totals"]["completed_distinct"] == 0, outside["totals"]
    assert outside["totals"]["completed_linked"] == 0, outside["totals"]
    print("  ok: all three ticket-grain stats window together (none frozen all-time)")


def test_total_content_counts_content_active_on_either_axis():
    # slice-1 review, HIGH: windowing Total content on the content date ALONE dropped
    # content whose ticket went live before the range but whose Live-Link post published
    # inside it (a re-share). Since the list gates row visibility on this number, the whole
    # editor vanished despite real in-range impressions. Total content must count content
    # active on EITHER axis, so linked_items <= content_count and no active editor drops.
    reset_db()
    c = db.get_connection()
    seed_common(c)  # sp1 (metric-bearing) published 2026-05-01
    # a completed ticket that went live in APRIL but whose Live-Link post is sp1 (May):
    c.execute("INSERT INTO content(content_id, origin, clickup_task_id, clickup_status, "
              "went_live_at) VALUES('clickup:T1','clickup','T1','complete','2026-04-10')")
    c.execute("INSERT INTO credits(content_id, person_id, role, source, attribution_method) "
              "VALUES('clickup:T1','ed','editor','clickup','assignee')")
    c.execute("INSERT INTO posts(post_id, content_id, platform, permalink, source) "
              "VALUES('cp1','clickup:T1','instagram',?,'clickup')", (PERMA,))
    c.commit(); c.close()
    # window covers the POST (May) but NOT the ticket's content date (April)
    d = api.editors(platform=None, format=None, start="2026-04-25", end="2026-05-31",
                    include_replies=False, limit=200)
    ed = next(r for r in d["rows"] if r["person_id"] == "ed")
    assert ed["linked_items"] == 1 and ed["impressions"] == 500000, ed
    assert ed["content_count"] >= ed["linked_items"], f"content < linked basis (editor would vanish): {ed}"
    assert ed["content_count"] == 1, f"the re-shared item counts as active content: {ed}"
    print("  ok: Total content counts either-axis activity; linked_items <= content_count")


def test_coverage_numerator_never_exceeds_its_denominator():
    # Both halves of the bar share ONE date axis. Were the numerator windowed on the post
    # date and the denominator on the ticket date, a ticket that went live BEFORE the
    # window but whose post published INSIDE it would count in the numerator only — the
    # bar would read over 100%. Here the post publishes 2026-05-01, the ticket went live
    # 2026-04-01, and the window covers only the post.
    _seed_completed_ticket("2026-04-01")
    d = api.editors(platform=None, format=None, start="2026-04-25", end="2026-05-10",
                    include_replies=False, limit=200)
    ed = next(r for r in d["rows"] if r["person_id"] == "ed")
    assert ed["completed_linked"] <= ed["completed_count"], f"bar exceeds 100%: {ed}"
    t = d["totals"]
    assert t["completed_linked"] <= t["completed_distinct"], f"team bar exceeds 100%: {t}"
    print("  ok: numerator stays a subset of the denominator (one axis, no >100% bar)")


def test_undated_content_reported_not_swallowed():
    # Content the date COALESCE cannot resolve sits outside EVERY window. It must be
    # counted and surfaced (totals.undated), never quietly dropped — and an UNFILTERED
    # request must still count it, since no range means no exclusion.
    _seed_completed_ticket(None)  # no went_live_at, no date_done, post has no published_at
    unfiltered = editors()
    ed = next(r for r in unfiltered["rows"] if r["person_id"] == "ed")
    assert ed["completed_count"] == 1 and ed["completed_linked"] == 1, \
        f"no range set => nothing excluded: {ed}"
    assert unfiltered["totals"]["undated"] >= 1, unfiltered["totals"]

    windowed = api.editors(platform=None, format=None, start="2026-01-01", end="2026-12-31",
                           include_replies=False, limit=200)
    ed2 = next(r for r in windowed["rows"] if r["person_id"] == "ed")
    assert ed2["completed_count"] == 0, f"undated content cannot sit inside a window: {ed2}"
    assert windowed["totals"]["undated"] >= 1, \
        f"undated must stay VISIBLE in the payload, not vanish: {windowed['totals']}"
    print("  ok: undated content is excluded from windows but reported, not swallowed")


def test_meta_row_never_evicts_older_sprout_metrics():
    # THE 2026-07-09 review critical: air_meta stamps 'meta' rows at today's midnight
    # with mostly-NULL columns (guarded overlay). The old per-post-latest-ACROSS-sources
    # read let that row EVICT an older Sprout snapshot's views/impressions/reach —
    # 2,014 posts lost -257M impressions on the prod copy. LATEST_METRICS_CTE now takes
    # each post's latest row PER source and MAX-merges, so the numbers must survive.
    reset_db()
    c = db.get_connection()
    seed_common(c)  # sp1: sprout impressions 500k @ 2026-05-02
    c.execute("INSERT INTO content(content_id, origin, clickup_task_id, clickup_status) "
              "VALUES('clickup:T1','clickup','T1','complete')")
    c.execute("INSERT INTO credits(content_id, person_id, role, source, attribution_method) "
              "VALUES('clickup:T1','ed','editor','clickup','assignee')")
    c.execute("INSERT INTO posts(post_id, content_id, platform, permalink, source) "
              "VALUES('cp1','clickup:T1','instagram',?,'clickup')", (PERMA,))
    # a NEWER meta row carrying only counts (views/impressions/reach NULL)
    c.execute("INSERT INTO post_metrics(post_id, captured_at, source_system, likes, saves) "
              "VALUES('sp1','2026-07-09','meta',123,45)")
    c.commit()
    c.close()
    ed = ed_row()
    assert ed["impressions"] == 500000, \
        f"meta row must MERGE with, never evict, the older sprout snapshot: {ed}"
    assert ed["reach"] == 250000, ed
    assert ed["linked_items"] == 1, ed
    print("  ok: newer guarded meta row merges with older sprout metrics (no eviction)")


def test_editors_missing_is_automated_column_fails_closed():
    """HOSTED INCIDENT GUARD + D3 (gate audit 2026-07-23).

    The read API runs query_only and NEVER migrates, so a DB can lack a newer column right
    after a deploy (before the next sync's init_db). /api/editors must not 500 — but the
    previous degrade was `is_automated=False`, i.e. "everyone is a confirmed human", which
    is the one answer the guarantee forbids: an automated agent would rank as a person, with
    no badge, silently.

    It now fails CLOSED to UNKNOWN: is_automated is None (assert neither) and
    provenance_unverified is True. Not "assume automated" — that would badge real humans as
    machines over a metadata gap, the error direction that hurts people.
    """
    reset_db()
    c = db.get_connection()
    seed_common(c)
    c.execute("INSERT INTO content(content_id, origin, clickup_task_id) VALUES('clickup:T','clickup','T')")
    c.execute("INSERT INTO credits(content_id, person_id, role, source, attribution_method) "
              "VALUES('clickup:T','ed','editor','clickup','assignee')")
    # simulate a pre-migration hosted DB: remove the newer column entirely
    c.execute("ALTER TABLE people DROP COLUMN is_automated")
    c.commit()
    c.close()
    rows = {r["person_id"]: r for r in editors()["rows"]}
    assert "ed" in rows, f"editors must still return rows without the column: {rows}"
    assert rows["ed"]["is_automated"] is None, \
        f"absent column must assert NEITHER human nor automated: {rows['ed']}"
    assert rows["ed"]["provenance_unverified"] is True, rows["ed"]
    print("  ok: /api/editors fails CLOSED to unknown (not human) when the column is absent")


def test_editors_normal_path_still_asserts_human_and_automated():
    """The fail-closed change must not leak into the healthy path: with the column present,
    a real person is False (not unverified) and an agent is True."""
    reset_db()
    c = db.get_connection()
    seed_common(c)
    c.execute("INSERT INTO people(person_id, display_name, active, is_automated) "
              "VALUES('bot','Larry',1,1)")
    c.execute("INSERT INTO content(content_id, origin, clickup_task_id) VALUES('clickup:T','clickup','T')")
    c.execute("INSERT INTO credits(content_id, person_id, role, source, attribution_method) "
              "VALUES('clickup:T','ed','editor','clickup','assignee')")
    c.execute("INSERT INTO content(content_id, origin, clickup_task_id) VALUES('clickup:T2','clickup','T2')")
    c.execute("INSERT INTO credits(content_id, person_id, role, source, attribution_method) "
              "VALUES('clickup:T2','bot','editor','automated','automated_rule')")
    c.commit()
    c.close()
    rows = {r["person_id"]: r for r in editors()["rows"]}
    assert rows["ed"]["is_automated"] is False, rows["ed"]
    assert rows["ed"]["provenance_unverified"] is False, rows["ed"]
    assert rows["bot"]["is_automated"] is True, rows["bot"]
    assert rows["bot"]["provenance_unverified"] is False, rows["bot"]
    print("  ok: healthy path unchanged — humans False, agents True, nothing unverified")


def main() -> int:
    tests = [
        test_diverged_file_link_bridges,
        test_converged_folder_case_still_works,
        test_no_double_count_direct_plus_sibling,
        test_no_bridge_no_coverage,
        test_sibling_not_leaked_across_tickets,
        test_match_youtube_format_variant,
        test_match_instagram_reel_vs_p_query_stripped,
        test_facebook_pfbid_no_coverage,
        test_facebook_numeric_live_link_bridges,
        test_facebook_reel_bridges_and_spaces_stay_apart,
        test_no_extractable_id_no_coverage,
        test_sprout_fb_self_matches_despite_postkey_abstain,
        test_sprout_threads_both_paths_no_double_count,
        test_clickup_content_not_self_matched,
        test_completed_linked_single_grain,
        test_completed_linked_team_distinct_not_summed,
        test_ticket_grain_windows_with_the_selected_range,
        test_total_content_counts_content_active_on_either_axis,
        test_coverage_numerator_never_exceeds_its_denominator,
        test_undated_content_reported_not_swallowed,
        test_meta_row_never_evicts_older_sprout_metrics,
        test_editors_missing_is_automated_column_fails_closed,
        test_editors_normal_path_still_asserts_human_and_automated,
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

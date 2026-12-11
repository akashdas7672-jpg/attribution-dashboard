"""Tests for /api/deck — the Weekly Platform Call Decks payload (slice 1 data spine).

No network, no pytest. Run directly:
    ./.venv/bin/python tests/web/test_deck.py

Builds a synthetic 2-week, one-platform DB (temp via ATTRIBUTION_DB_PATH) and calls the
REAL endpoint through TestClient(api.app), so the whole assembly runs: Sun–Sat week bounds ->
main-handle metric-bearing scope -> effective-views honesty -> format split (post-side
Reels + ticket-side BSU via sub_type/date_done) -> top/bottom performers with the
post_key editor bridge -> WoW deltas -> the per-platform available-metrics descriptor.
Covers:
  1. default week = the latest COMPLETE week; weeks + platforms lists.
  2. post counts (main-scoped, metric-bearing) + per-day cadence.
  3. format split: post-side Reels count + ticket-side BSU (sub_type windowed by date_done).
  4. performers: video ranked by views, static by REACH (sort matches the slide's
     Accounts-Reached headline); bottom = weakest non-zero.
  5. the credited editor rides each performer via the post_key bridge (and only the
     bridged post gets one).
  6. WoW deltas (views/impressions/reach/interactions), effective views honest.
  7. available_metrics omits-not-zeroes: a metric absent from the data reads False.
  8. main-scope + platform filter exclude alt handles and other platforms.
  9. invalid platform -> 400.
"""

from __future__ import annotations

import os
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

_TMP = tempfile.mkdtemp(prefix="deck_test_")
# The fixtures live in June 2026; pin the deck's TODAY so the selector window and the
# default week are stable whenever the suite runs (web.deck.deck_today).
os.environ["PULSE_TODAY"] = "2026-06-24"
os.environ["ATTRIBUTION_DB_PATH"] = str(Path(_TMP) / "test.db")

from fastapi.testclient import TestClient  # noqa: E402

from db import db  # noqa: E402
from web import api  # noqa: E402  — importing registers /api/deck via deck.attach

client = TestClient(api.app)

CAP = "2026-06-22T00:00:00+00:00"   # one snapshot per post; latest captured_at
MAIN = "FounderHQ"                    # in api.MAIN_HANDLES


def reset_db():
    path = Path(os.environ["ATTRIBUTION_DB_PATH"])
    for suffix in ("", "-wal", "-shm"):
        p = Path(str(path) + suffix)
        if p.exists():
            p.unlink()
    db.init_db()


def add_post(conn, post_id, platform, fmt, *, handle=MAIN, permalink=None, native=None,
             source="sprout", published=None, content_id=None):
    conn.execute(
        "INSERT INTO posts(post_id, content_id, platform, handle, handle_type, post_format, "
        "permalink, native_post_id, source, published_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
        (post_id, content_id, platform, handle, "main", fmt, permalink, native, source, published),
    )


def add_metric(conn, post_id, *, views=None, impressions=None, reach=None, engagements=None):
    conn.execute(
        "INSERT INTO post_metrics(post_id, captured_at, source_system, views, impressions, "
        "reach, engagements) VALUES(?,?,?,?,?,?,?)",
        (post_id, CAP, "sprout", views, impressions, reach, engagements),
    )


def add_content(conn, content_id, *, sub_type=None, platform=None, date_done=None, task_id=None):
    conn.execute(
        "INSERT INTO content(content_id, title, sub_type, platform, date_done, clickup_task_id, "
        "pipeline, origin) VALUES(?,?,?,?,?,?, 'main', 'clickup')",
        (content_id, f"t-{content_id}", sub_type, platform, date_done, task_id),
    )


IG_PROFILE = "7540728"   # deck.MAIN_PROFILE_BY_PLATFORM["instagram"]


def add_profile_day(conn, day, *, impressions=None, engagements=None, followers=None,
                    profile_id=IG_PROFILE):
    conn.execute(
        "INSERT INTO profile_metrics(profile_id, captured_at, source_system, platform, "
        "followers_count, impressions, engagements) VALUES(?,?,?,?,?,?,?)",
        (profile_id, day, "sprout", "instagram", followers, impressions, engagements),
    )


def add_weekly_insight(conn, week_start, week_end, *, reach=None, engaged=None,
                       profile_id=IG_PROFILE):
    conn.execute(
        "INSERT INTO profile_weekly_insights(profile_id, week_start, source_system, week_end, "
        "platform, reach, accounts_engaged) VALUES(?,?,?,?,?,?,?)",
        (profile_id, week_start, "meta_graph", week_end, "instagram", reach, engaged),
    )


def add_editor(conn, content_id, person_id, name):
    conn.execute("INSERT OR IGNORE INTO people(person_id, display_name) VALUES(?,?)", (person_id, name))
    conn.execute(
        "INSERT INTO credits(content_id, person_id, role, source) VALUES(?,?, 'editor', 'clickup')",
        (content_id, person_id),
    )


def seed():
    reset_db()
    conn = db.get_connection()
    # ---- Week A = 2026-W25 (Sun 06-14 .. Sat 06-20, team convention). Six reels + two statics. ----
    # Reels carry reach too (realistic). The deck's reel BOTTOM uses a believed-in VIEWS floor
    # (BOTTOM_REEL_MIN_VIEWS): these seed reels are mostly below it, so this fixture's reel bottom is
    # empty by design — the dedicated floor tests seed their own >=100K reels.
    # RA1/SA1 reaches clear the team's Top-slide benchmarks (web/deck_config.py: reels
    # >= 800K reach, in-feed >= 1M) so they stay the displayed tops; the rest sit under
    # the benchmark deliberately (they must never pad a Top slide).
    reels = [("RA1", 1_000_000, 900_000, 10_000, "2026-06-20"), ("RA2", 500_000, 300_000, 5_000, "2026-06-16"),
             ("RA3", 100, 5_000, 1, "2026-06-17"), ("RA4", 400_000, 250_000, 4_000, "2026-06-16"),
             ("RA5", 300_000, 170_000, 3_000, "2026-06-18"), ("RA6", 50, 5_000, 1, "2026-06-19")]
    for pid, v, rch, e, day in reels:
        add_post(conn, pid, "instagram", "INSTAGRAM_REEL", published=f"{day}T10:00:00+00:00")
        add_metric(conn, pid, views=v, reach=rch, engagements=e)
    # RA1 bridges to a credited ClickUp ticket via post_key (ig:ABC123 — /reel vs /p collapse).
    conn.execute("UPDATE posts SET permalink=?, native_post_id=? WHERE post_id='RA1'",
                 ("https://www.instagram.com/reel/ABC123/", "igmed:111"))

    statics = [("SA1", 800_000, 1_350_000, 3_000, "2026-06-16"), ("SA2", 300_000, 120_000, 2_000, "2026-06-17")]
    for pid, imp, rch, e, day in statics:
        add_post(conn, pid, "instagram", "INSTAGRAM_MEDIA", published=f"{day}T10:00:00+00:00")
        add_metric(conn, pid, impressions=imp, reach=rch, engagements=e)  # IG statics carry reach

    # The ClickUp side of RA1's bridge: a clickup post sharing post_key ig:ABC123, whose
    # content is credited to "Editor One". No metrics -> never itself a performer.
    add_content(conn, "clickup:T1", task_id="T1")
    add_editor(conn, "clickup:T1", "ed1", "Editor One")
    add_post(conn, "CU1", "instagram", None, handle=None, source="clickup",
             permalink="https://www.instagram.com/p/ABC123/", content_id="clickup:T1")

    # A BSU ticket done inside Week A (ticket-side format split via sub_type + date_done).
    add_content(conn, "clickup:BSU1", sub_type="Instagram- BSU", platform="instagram",
                date_done="2026-06-17", task_id="BSU1")

    # ---- Week B = prior (2026-W24, Sun 06-07 .. Sat 06-13): one reel + one static, for WoW. ----
    add_post(conn, "RB1", "instagram", "INSTAGRAM_REEL", published="2026-06-10T10:00:00+00:00")
    add_metric(conn, "RB1", views=2_000_000, reach=720_000, engagements=8_000)
    add_post(conn, "SB1", "instagram", "INSTAGRAM_MEDIA", published="2026-06-11T10:00:00+00:00")
    add_metric(conn, "SB1", impressions=400_000, reach=180_000, engagements=1_000)

    # ---- ACCOUNT-level basis rows (slide-8 WoW since the item-9 switch): daily account
    # activity sums + the Graph weekly-unique snapshot, weeks A (06-14..20) and B (06-07..13).
    add_profile_day(conn, "2026-06-16", impressions=2_000_000, engagements=20_000)
    add_profile_day(conn, "2026-06-18", impressions=1_300_150, engagements=7_002)
    add_profile_day(conn, "2026-06-10", impressions=2_100_000, engagements=8_000)
    add_profile_day(conn, "2026-06-11", impressions=300_000, engagements=1_000)
    add_weekly_insight(conn, "2026-06-14", "2026-06-20", reach=1_800_000, engaged=90_000)
    add_weekly_insight(conn, "2026-06-07", "2026-06-13", reach=900_000, engaged=60_000)

    # ---- Out-of-scope noise: an ALT-handle mega reel (not main) + a YouTube main post. ----
    add_post(conn, "ALT1", "instagram", "INSTAGRAM_REEL", handle="@altclip",
             published="2026-06-20T10:00:00+00:00")
    add_metric(conn, "ALT1", views=5_000_000, engagements=99_000)
    add_post(conn, "YTV1", "youtube", "YOUTUBE_VIDEO", published="2026-06-16T10:00:00+00:00")
    add_metric(conn, "YTV1", views=999, engagements=9)

    conn.commit()
    conn.close()


def deck(**params):
    r = client.get("/api/deck", params=params)
    assert r.status_code == 200, f"{r.status_code}: {r.text}"
    return r.json()


# --------------------------------------------------------------------------- #
def test_week_defaults_to_latest_complete():
    seed()
    d = deck(platform="instagram")
    assert d["week"] == "2026-W25", d["week"]            # Saturday 06-20 fully covered by data
    assert "2026-W25" in d["weeks"] and "2026-W24" in d["weeks"], d["weeks"]
    assert d["platforms"] == ["instagram", "youtube"], d["platforms"]  # deck order, present only
    # Team convention: W25 runs Sunday 06-14 .. Saturday 06-20 (not ISO Mon–Sun).
    assert d["week_start"] == "2026-06-14" and d["week_end"] == "2026-06-20", d
    print("  ok: default = latest COMPLETE week; weeks + platform pills correct")


def test_post_counts_and_cadence():
    seed()
    d = deck(platform="instagram")
    pc = d["post_counts"]
    assert pc["this_week"]["posts"] == 8, pc["this_week"]      # 6 reels + 2 statics, main only
    assert pc["prior_week"]["posts"] == 2, pc["prior_week"]
    assert pc["delta_posts"] == 6, pc["delta_posts"]
    per = {x["date"]: x["posts"] for x in pc["per_day"]}
    assert len(pc["per_day"]) == 7, pc["per_day"]
    # 06-14 is the Sunday BOUNDARY day of the Sun–Sat week (zero-filled, present in the cadence).
    assert per["2026-06-16"] == 3 and per["2026-06-20"] == 1 and per["2026-06-14"] == 0, per
    print("  ok: main-scoped post counts + 7-day cadence")


def test_format_split_postside_reels_and_ticketside_bsu():
    seed()
    fs = deck(platform="instagram")["post_counts"]["format_split"]
    assert fs["reels"] == 6, fs["reels"]                       # post-side, all 6 REELs
    assert fs["production_split"]["bsu"] == 1, fs["production_split"]   # ticket-side, sub_type+date_done
    assert fs["coverage"]["date_done_max"] == "2026-06-17", fs["coverage"]
    assert fs["coverage"]["stale"] is False, fs["coverage"]   # 06-17 is inside the window
    print("  ok: post-side Reels=6 + ticket-side BSU=1 (sub_type windowed by date_done)")


def test_performers_ranking_and_bottom():
    seed()
    perf = deck(platform="instagram")["performers"]
    vids = [x["value"] for x in perf["video"]["top"]]
    assert vids == sorted(vids, reverse=True) and vids[0] == 1_000_000, vids
    assert perf["video"]["n"] == 6, perf["video"]["n"]
    # BOTTOM = THRESHOLD MEMBERSHIP on Instagram (team decision 2026-08-03,
    # web/deck_config.py BOTTOM_REACH_THRESHOLDS): every reel under 800K measured reach is
    # a bottom performer, weakest views first — RA2/RA4/RA5 (reach 300K/250K/170K). The
    # believed-in views floor still drops the sub-100K-view RA3+RA6 (trial-territory).
    assert [x["post_id"] for x in perf["video"]["bottom"]] == ["RA5", "RA4", "RA2"], \
        [x["post_id"] for x in perf["video"]["bottom"]]
    assert perf["bottom_reel_floor"]["excluded"] == 2, perf["bottom_reel_floor"]
    assert perf["video"]["bottom_threshold"]["below_reach"] == 800_000, perf["video"]["bottom_threshold"]
    assert perf["video"]["bottom_threshold"]["below"] == 5, perf["video"]["bottom_threshold"]
    # In-feed ranks by REACH (the slide headlines Accounts Reached; sort matches display):
    # SA1 reach 1.35M > SA2 reach 120K, so SA1 tops and `value` carries its reach
    # (SA2 sits under the 1M in-feed benchmark, so the top list is SA1 alone).
    assert perf["static"]["top"][0]["value"] == 1_350_000, perf["static"]["top"][0]
    # ...and SA2, under the 1M bar, is now the in-feed BOTTOM (threshold membership — the
    # old notional-top-5 rule absorbed a <=5-post cohort entirely: the W31 empty slide).
    assert [x["post_id"] for x in perf["static"]["bottom"]] == ["SA2"], perf["static"]["bottom"]
    assert perf["video"]["top"][0]["metric"] == "views"
    assert perf["static"]["top"][0]["metric"] == "reach"
    # the typed second metric (refinement 3) reads off the live payload: static -> impressions,
    # reel -> video views — assert both are present + correct end-to-end (not just in the gen fixture).
    assert perf["static"]["top"][0]["impressions"] == 800_000, perf["static"]["top"][0]
    assert perf["video"]["top"][0]["views"] == 1_000_000, perf["video"]["top"][0]
    # thumbnail reference travels with each performer (slice 2 resolves the image).
    assert perf["video"]["top"][0]["permalink"], "performer must carry a permalink thumb ref"
    print("  ok: video by views, static by reach; sub-100K reel never the bottom (floor)")


def test_editor_bridge_on_performer():
    seed()
    top = deck(platform="instagram")["performers"]["video"]["top"]
    ra1 = top[0]
    assert ra1["editor"] and ra1["editor"]["display_name"] == "Editor One", ra1["editor"]
    # a non-bridged reel gets no editor (honest null, not a guess).
    others = [x for x in top if x["value"] != 1_000_000]
    assert all(x["editor"] is None for x in others), [x["editor"] for x in others]
    print("  ok: credited editor rides the bridged performer; others honestly null")


def test_designer_credit_preferred_for_shoutout():
    """Item (8): a DESIGNER credit (the explicit ClickUp users field, prospective-only)
    wins the performer shoutout; without one the assignee-based editor shows — byte-identical
    to the pre-designer behavior. Setting the field on an old ticket corrects that post."""
    seed()
    conn = db.get_connection()
    conn.execute("INSERT OR IGNORE INTO people(person_id, display_name) VALUES('des1','Designer One')")
    conn.execute("INSERT INTO credits(content_id, person_id, role, source, attribution_method) "
                 "VALUES('clickup:T1','des1','designer','clickup','designer')")
    conn.commit()
    conn.close()
    top = deck(platform="instagram")["performers"]["video"]["top"][0]
    assert top["editor"] and top["editor"]["display_name"] == "Designer One", top["editor"]
    assert [e["display_name"] for e in top["editors"]] == ["Designer One"], top["editors"]
    # remove the designer credit -> the assignee-based editor returns, exactly as before
    conn = db.get_connection()
    conn.execute("DELETE FROM credits WHERE role='designer'")
    conn.commit()
    conn.close()
    top2 = deck(platform="instagram")["performers"]["video"]["top"][0]
    assert top2["editor"] and top2["editor"]["display_name"] == "Editor One", top2["editor"]
    print("  ok: designer credit wins the shoutout; absent -> assignee-based editor, unchanged")


def test_wow_account_basis():
    """Slide-8 WoW runs on the ACCOUNT basis (item 9): views/impressions = the weekly sum of
    the profile's daily impressions (one number, both keys), interactions = daily engagements
    sum, reach/engaged = the Graph weekly-unique snapshot. Per-post sums no longer feed it."""
    seed()
    wow = deck(platform="instagram")["wow"]
    # week A dailies: 2,000,000 + 1,300,150; week B: 2,100,000 + 300,000
    assert wow["views"]["current"] == 3_300_150 and wow["views"]["prior"] == 2_400_000, wow["views"]
    assert wow["impressions"]["current"] == 3_300_150, "impressions == account views (one number)"
    assert wow["views"]["delta"] == 900_150, wow["views"]
    assert wow["interactions"]["current"] == 27_002 and wow["interactions"]["prior"] == 9_000, wow["interactions"]
    assert wow["reach"]["current"] == 1_800_000 and wow["reach"]["prior"] == 900_000, wow["reach"]
    assert wow["reach"]["pct"] == 100.0, wow["reach"]["pct"]
    assert wow["engaged"]["current"] == 90_000 and wow["engaged"]["pct"] == 50.0, wow["engaged"]
    print("  ok: slide-8 WoW = account basis (views/interactions sums + Graph weekly uniques)")


def test_wow_blanks_without_account_data():
    """Honest degrade: with NO account-level rows (pre-ingest local DB), every slide-8 WoW
    figure is None — blank, never a per-post fallback (a different metric universe) and never
    a fabricated 0/-100%. A note names the account basis + the missing source."""
    reset_db()
    conn = db.get_connection()
    add_post(conn, "P1", "instagram", "INSTAGRAM_REEL", published="2026-06-16T10:00:00+00:00")
    add_metric(conn, "P1", views=500_000, reach=300_000, engagements=5_000)
    conn.commit()
    conn.close()
    d = deck(platform="instagram", week="2026-W25")
    wow = d["wow"]
    for k in ("views", "impressions", "reach", "interactions"):
        assert wow[k]["current"] is None and wow[k]["pct"] is None, (k, wow[k])
    assert any("ACCOUNT-level basis" in n for n in d["notes"]), d["notes"]
    print("  ok: no account rows -> blank WoW figures + an honest basis note")


def test_available_metrics_omits_absent():
    seed()
    am = deck(platform="instagram")["available_metrics"]
    assert am["views"] and am["impressions"] and am["interactions"] and am["reach"], am
    # YouTube here has views + interactions but no impressions/reach (the absent-reach case).
    yt = deck(platform="youtube")["available_metrics"]
    assert yt["views"] and not yt["impressions"] and not yt["reach"], yt
    print("  ok: available_metrics reads False for metrics absent from the data")


def test_scope_excludes_alt_and_other_platforms():
    seed()
    d = deck(platform="instagram")
    vals = [x["value"] for grp in (d["performers"]["video"], d["performers"]["static"])
            for x in grp["top"] + grp["bottom"]]
    assert 5_000_000 not in vals, "alt-handle reel must be excluded (main-scope)"
    assert 999 not in vals, "YouTube post must be excluded from the IG deck"
    # platform filter the other way: the YouTube deck sees only its one post.
    assert deck(platform="youtube")["post_counts"]["this_week"]["posts"] == 1
    print("  ok: alt handles + other platforms excluded; platform filter scopes both ways")


def test_invalid_platform_400():
    seed()
    r = client.get("/api/deck", params={"platform": "myspace"})
    assert r.status_code == 400, r.status_code
    print("  ok: invalid platform -> 400")


def seed_relative():
    """Seed dates RELATIVE to real today so the default-week assertions hold whenever the
    suite runs: a fully-past complete week, plus a partial current-week post AND a future-
    dated (scheduled) post — neither of which may become the default. Weeks anchor on the
    deck's OWN helpers (Sun–Sat), so this test tracks the convention, never re-derives it."""
    from web import deck as deckmod  # noqa: PLC0415
    reset_db()
    conn = db.get_connection()
    today = deckmod.deck_today()
    cur_start = deckmod._week_start(today)              # Sunday of the in-progress week
    last_complete_start = cur_start - timedelta(weeks=1)   # the week we expect as the default
    for i, off in enumerate((0, 3, 6)):                 # Sun / Wed / Sat of the last complete week
        d = last_complete_start + timedelta(days=off)
        add_post(conn, f"LC{i}", "instagram", "INSTAGRAM_REEL", published=f"{d.isoformat()}T10:00:00+00:00")
        add_metric(conn, f"LC{i}", views=1000 * (i + 1))
    # a partial CURRENT-week post (its Sunday start) + a FUTURE-dated scheduled post (next week).
    add_post(conn, "CUR0", "instagram", "INSTAGRAM_REEL", published=f"{cur_start.isoformat()}T10:00:00+00:00")
    add_metric(conn, "CUR0", views=999_999)
    future = cur_start + timedelta(days=10)
    add_post(conn, "FUT0", "instagram", "INSTAGRAM_REEL", published=f"{future.isoformat()}T10:00:00+00:00")
    add_metric(conn, "FUT0", views=888_888)
    conn.commit()
    conn.close()
    return deckmod._week_label(last_complete_start), deckmod._week_label(cur_start)


def test_default_skips_in_progress_and_future_dated():
    expected, current = seed_relative()
    d = deck(platform="instagram")
    assert d["week"] == expected, f"default must be the last COMPLETE week {expected}, got {d['week']}"
    assert d["week_is_partial"] is False, d["week_is_partial"]
    # the in-progress current week is still SELECTABLE, but flagged partial (never the default).
    dc = deck(platform="instagram", week=current)
    assert dc["week"] == current and dc["week_is_partial"] is True, (dc["week"], dc["week_is_partial"])
    print("  ok: default = last complete week; future-dated / in-progress week never the default")


def test_performers_exclude_stories():
    """In-feed performers are FEED posts — a low-reach Story must never be the bottom in-feed
    (the 788-reach-Story junk). Stories stay in the post counts / WoW (not performers)."""
    reset_db()
    conn = db.get_connection()
    add_post(conn, "FEED1", "instagram", "INSTAGRAM_MEDIA", published="2026-06-16T10:00:00+00:00")
    add_metric(conn, "FEED1", impressions=500_000, reach=1_300_000)   # clears the 1M benchmark
    add_post(conn, "FEED2", "instagram", "INSTAGRAM_MEDIA", published="2026-06-17T10:00:00+00:00")
    add_metric(conn, "FEED2", impressions=120_000, reach=1_050_000)   # clears the 1M benchmark
    add_post(conn, "STORY1", "instagram", "INSTAGRAM_STORY", published="2026-06-18T10:00:00+00:00",
             permalink="https://www.instagram.com/stories/founderhq/123/")
    add_metric(conn, "STORY1", impressions=900, reach=788)   # would-be junk bottom in-feed
    add_post(conn, "REEL1", "instagram", "INSTAGRAM_REEL", published="2026-06-20T10:00:00+00:00")
    add_metric(conn, "REEL1", views=400_000)
    conn.commit()
    conn.close()

    d = deck(platform="instagram", week="2026-W25")
    static_ids = [x["post_id"] for grp in ("top", "bottom") for x in d["performers"]["static"][grp]]
    assert "STORY1" not in static_ids, f"Story leaked into in-feed performers: {static_ids}"
    assert "FEED2" in static_ids, "the lowest real FEED post should be the honest bottom in-feed"
    # the Story still counts as a post (counts/WoW cohort is unchanged — only performers drop it).
    assert d["post_counts"]["this_week"]["posts"] == 4, d["post_counts"]["this_week"]  # FEED1/2 + STORY1 + REEL1
    print("  ok: in-feed performers exclude *_STORY; Stories remain in counts/WoW")


def test_reel_bottom_floored_by_views():
    """Item (1): the Bottom Reel is the lowest flagship reel that CLEARED the believed-in views
    line (BOTTOM_REEL_MIN_VIEWS = 100K). Sub-line reels are trial-territory, excluded from the
    bottom slot ONLY (TOP + cohort n untouched). The reach<5000 Trial-Reels signal (low_reach_reels)
    is a SEPARATE proxy keyed on reach, and is unaffected by the views floor."""
    reset_db()
    conn = db.get_connection()
    #              pid       views    (reach = 80% of views, so reach is reported)
    reels = [("RV1", 2_000_000), ("RV2", 800_000), ("RV3", 300_000), ("RV4", 200_000),
             ("RV5", 150_000),    # RV1..RV5 = the top tier
             ("RV6", 110_000),    # clears 100K -> the believed-in bottom
             ("RV7", 60_000),     # below 100K -> trial-territory, excluded from the bottom
             ("RV8", 5_000)]      # well below -> excluded (also sub-5K reach -> the only trial-count hit)
    for i, (pid, v) in enumerate(reels):
        day = 14 + min(i, 6)   # keep all eight inside W25 (Sun 06-14..Sat 06-20); last two share 06-20
        add_post(conn, pid, "instagram", "INSTAGRAM_REEL", published=f"2026-06-{day}T10:00:00+00:00")
        add_metric(conn, pid, views=v, reach=int(v * 0.8))
    conn.commit()
    conn.close()

    d = deck(platform="instagram", week="2026-W25")
    vid = d["performers"]["video"]
    assert vid["n"] == 8, vid
    # THRESHOLD membership (2026-08-03): RV2..RV8 all sit under 800K reach (0.8×views);
    # the 100K-view floor drops RV7+RV8, so the bottom lists RV6..RV2 weakest-first —
    # and the RENDERED bot1 slot stays RV6, the lowest reel that cleared the line.
    bottom_ids = [x["post_id"] for x in vid["bottom"]]
    assert bottom_ids == ["RV6", "RV5", "RV4", "RV3", "RV2"], bottom_ids
    assert bottom_ids[0] == "RV6", "the rendered Bottom-Reel slot must stay the floored lowest"
    assert vid["bottom_below_floor"] == 2, vid   # RV7 (60K) + RV8 (5K) excluded from the bottom
    bf = d["performers"]["bottom_reel_floor"]
    assert bf["applied"] is True and bf["min_views"] == 100_000 and bf["excluded"] == 2, bf
    # The reach<5000 Trial-Reels signal is independent: only RV8 (reach 4000) is sub-5K reach.
    lrr = d["low_reach_reels"]
    assert lrr["count"] == 1 and lrr["threshold_reach"] == 5000 and lrr["reach_reported"] is True, lrr
    assert "bottom_excluded" not in lrr, "the bottom floor is its own descriptor, not on low_reach_reels"
    print("  ok: Bottom Reel floored by VIEWS (>=100K); reach<5K trial-count stays a separate signal")


def test_reel_bottom_degrades_when_few_clear_floor():
    """Floor degrade under THRESHOLD membership (2026-08-03): sub-bar reels that never
    cleared the 100K-view believed-in line STILL never fill the bottom — and the now-empty
    Bottom slide states that exact cause via bottom_absence (rendered onto the slide by
    reach_line_requests), never a silent title-over-nothing."""
    reset_db()
    conn = db.get_connection()
    # Q1 clears the 800K-reach bar (top territory); Q6/Q7 sit under the bar AND under the
    # 100K-view floor -> the bottom pool empties after the floor.
    reels = [("Q1", 500_000, 900_000), ("Q6", 40_000, 32_000), ("Q7", 9_000, 7_200)]
    for i, (pid, v, rch) in enumerate(reels):
        add_post(conn, pid, "instagram", "INSTAGRAM_REEL", published=f"2026-06-{14 + i}T10:00:00+00:00")
        add_metric(conn, pid, views=v, reach=rch)
    conn.commit()
    conn.close()

    d = deck(platform="instagram", week="2026-W25")
    vid = d["performers"]["video"]
    assert [x["post_id"] for x in vid["top"]] == ["Q1"], vid["top"]
    assert [x["post_id"] for x in vid["bottom"]] == [], f"no sub-line reel may fill the bottom: {vid['bottom']}"
    bf = d["performers"]["bottom_reel_floor"]
    assert bf["applied"] is True and bf["excluded"] == 2, bf   # Q6 + Q7 excluded from the pool
    # the empty Bottom slide must name WHICH emptiness: sub-bar reels existed, all trial-territory.
    ab = vid["bottom_absence"]
    assert ab["reason"] == "all_below_believed_in_floor", ab
    assert "2 Reel(s) under the 800K bar" in ab["message"] and "believed-in" in ab["message"], ab
    assert ab["message"] in d["notes"], "the absence message must also ride the notes"
    print("  ok: floor empties the bottom -> the slide states the believed-in-line cause (no trial backfilled)")


def test_reel_bottom_not_floored_when_platform_has_no_reach():
    """Item (1): the believed-in views floor must NOT apply on reach-less platforms (YouTube).
    YouTube Shorts run an order of magnitude below the 100K line, so applying it would empty the
    Bottom Reel almost every week. Instead YT keeps its genuine lowest-viewed reel (reels rank by
    views), and the reach<5000 trial-count is 0 (no reach to key on)."""
    reset_db()
    conn = db.get_connection()
    yt = [("YV1", 1_000_000), ("YV2", 500_000), ("YV3", 100_000), ("YV4", 50_000),
          ("YV5", 20_000), ("YV6", 8_000), ("YV7", 2_000)]   # YouTube reports NO reach
    for i, (pid, v) in enumerate(yt):
        add_post(conn, pid, "youtube", "YOUTUBE_VIDEO", published=f"2026-06-{14 + min(i, 6)}T10:00:00+00:00")
        add_metric(conn, pid, views=v)   # no reach
    conn.commit()
    conn.close()

    d = deck(platform="youtube", week="2026-W25")
    vid = d["performers"]["video"]
    assert vid["n"] == 7 and vid["bottom_below_floor"] == 0, vid
    bottom_ids = [x["post_id"] for x in vid["bottom"]]
    assert "YV7" in bottom_ids, f"reach-less platform: the genuine lowest-viewed reel must remain: {bottom_ids}"
    bf = d["performers"]["bottom_reel_floor"]
    assert bf["applied"] is False and bf["min_views"] is None and bf["excluded"] == 0, bf
    lrr = d["low_reach_reels"]
    assert lrr["reach_reported"] is False and lrr["count"] == 0, lrr
    print("  ok: reach-less platform (YouTube) -> no views floor; lowest-viewed reel stays the bottom")


def test_performers_scoped_to_flagship_tier():
    """Refinement (2): Top/Bottom performers are scoped to Founder's FLAGSHIP tier only. A FounderHQ
    Video Experience clip (in MAIN_HANDLES, so it counts in the post totals) must NOT appear as a
    performer — its ~70x-lower reach is a separate cohort. Counts/WoW keep the full main scope."""
    reset_db()
    conn = db.get_connection()
    # flagship in-feed + reel (handle FounderHQ == flagship)
    add_post(conn, "FLAG_S", "instagram", "INSTAGRAM_MEDIA", published="2026-06-16T10:00:00+00:00")
    add_metric(conn, "FLAG_S", impressions=500_000, reach=1_300_000)  # clears 1M benchmark
    add_post(conn, "FLAG_R", "instagram", "INSTAGRAM_REEL", published="2026-06-17T10:00:00+00:00")
    add_metric(conn, "FLAG_R", views=400_000, reach=900_000)   # clears 800K benchmark
    # FounderHQ Video Experience clips — main-handle but NOT flagship, low reach (the would-be junk bottom)
    add_post(conn, "FVVE_S", "instagram", "INSTAGRAM_MEDIA", handle="FounderHQ Video Experience",
             published="2026-06-18T10:00:00+00:00")
    add_metric(conn, "FVVE_S", impressions=2_000, reach=1_500)
    add_post(conn, "FVVE_R", "instagram", "INSTAGRAM_REEL", handle="FounderHQ Video Experience",
             published="2026-06-19T10:00:00+00:00")
    add_metric(conn, "FVVE_R", views=900, reach=600)
    conn.commit()
    conn.close()

    d = deck(platform="instagram", week="2026-W25")
    assert d["performers"]["scope"] == "flagship", d["performers"].get("scope")
    static_ids = [x["post_id"] for grp in ("top", "bottom") for x in d["performers"]["static"][grp]]
    video_ids = [x["post_id"] for grp in ("top", "bottom") for x in d["performers"]["video"][grp]]
    assert "FLAG_S" in static_ids and "FVVE_S" not in static_ids, static_ids
    assert "FLAG_R" in video_ids and "FVVE_R" not in video_ids, video_ids
    # the FVVE clips STILL count in the post totals (full main-handle scope) — only performers narrow.
    assert d["post_counts"]["this_week"]["posts"] == 4, d["post_counts"]["this_week"]
    print("  ok: performers flagship-scoped (FVVE clips excluded); counts/WoW keep full main scope")


def test_reach_guard_excludes_zero_reach_static():
    """In-feed performers MUST have reach (the slide headlines 'Accounts reached'): a reach-0/null
    static is dropped so a 'top performer' can't render 0 viewers; a reach-0 REEL is NOT dropped
    (reels rank by views, unguarded)."""
    reset_db()
    conn = db.get_connection()
    add_post(conn, "S_OK", "instagram", "INSTAGRAM_MEDIA", published="2026-06-16T10:00:00+00:00")
    add_metric(conn, "S_OK", impressions=500_000, reach=1_200_000)
    add_post(conn, "S_NOREACH", "instagram", "INSTAGRAM_MEDIA", published="2026-06-17T10:00:00+00:00")
    add_metric(conn, "S_NOREACH", impressions=900_000)   # high impressions, NO reach -> the "0 viewers" culprit
    add_post(conn, "R_BENCH", "instagram", "INSTAGRAM_REEL", published="2026-06-18T10:00:00+00:00")
    add_metric(conn, "R_BENCH", views=400_000, reach=900_000)   # reel above the 800K benchmark
    conn.commit()
    conn.close()
    d = deck(platform="instagram", week="2026-W25")
    static_ids = [x["post_id"] for grp in ("top", "bottom") for x in d["performers"]["static"][grp]]
    assert "S_OK" in static_ids, static_ids   # 1.2M reach: clears the 1M benchmark
    assert "S_NOREACH" not in static_ids, f"a reach-0 static must NOT be a top in-feed performer: {static_ids}"
    video_ids = [x["post_id"] for grp in ("top", "bottom") for x in d["performers"]["video"][grp]]
    assert "R_BENCH" in video_ids, video_ids
    print("  ok: reach guard drops reach-0 in-feed performers; benchmark-clearing reel stays")


def test_reach_line_never_renders_a_fabricated_zero():
    """D1 (gate audit 2026-07-23). A reach-less VIDEO performer stays in the pool (reels rank by
    views — the reach guard deliberately exempts them) but its slide line must NOT say "Reached 0".

    Both absence shapes are covered: reach NULL (the platform reports none — YouTube/LinkedIn) and
    reach literal 0 (a feed gap — Facebook). Neither is a measurement: reach <= impressions, so
    impressions > 0 implies reach >= 1. The honest render is the other half alone ("400K views"),
    per reach_line_requests' own one-metric contract. Honest lines must be untouched."""
    from web import deck_generate as gen                       # noqa: PLC0415
    from web.deck_generate import REACH_LINE_SLOTS             # noqa: PLC0415

    # Facebook, deliberately: PERFORMER_BENCHMARKS has an Instagram entry only, so on IG the
    # 800K video-reach benchmark already gates a reach-less reel off the top slide. The live
    # fabrication reproduced on the UNGATED platforms (YouTube + Facebook), so the test uses one.
    reset_db()
    conn = db.get_connection()
    # A reel with real views and NO reach at all (NULL) — the YouTube/LinkedIn shape.
    add_post(conn, "R_NULLREACH", "facebook", "FACEBOOK_REEL", published="2026-06-16T10:00:00+00:00")
    add_metric(conn, "R_NULLREACH", views=400_000)
    # A reel with real views and a literal 0 reach — the Facebook feed-gap shape.
    add_post(conn, "R_ZEROREACH", "facebook", "FACEBOOK_REEL", published="2026-06-17T10:00:00+00:00")
    add_metric(conn, "R_ZEROREACH", views=300_000, impressions=800_000, reach=0)
    # An honest in-feed post — its line must be byte-identical to before the fix.
    add_post(conn, "S_OK", "facebook", "FACEBOOK_POST", published="2026-06-18T10:00:00+00:00")
    add_metric(conn, "S_OK", impressions=2_500_000, reach=1_400_000)
    conn.commit()
    conn.close()

    d = deck(platform="facebook", week="2026-W25")
    video_ids = [x["post_id"] for grp in ("top", "bottom") for x in d["performers"]["video"][grp]]
    assert "R_NULLREACH" in video_ids, f"reach-less reels stay in the pool (111288f): {video_ids}"
    assert "R_ZEROREACH" in video_ids, video_ids

    values = gen.build_token_values(d, {})
    for tok in ("video_top1_reach", "video_top2_reach", "video_bot1_reach"):
        assert values[tok] == "", f"{tok} must be blank, not a fabricated 0: {values[tok]!r}"
    assert values["static_top1_reach"] == "1.4M", values["static_top1_reach"]

    texts = {}
    for req in gen.reach_line_requests(values, {}):
        if "insertText" in req:
            texts.setdefault(req["insertText"]["objectId"], req["insertText"]["text"])
    lines = {tok: texts.get(oid, "") for tok, _v, _l, oid in REACH_LINE_SLOTS}
    for tok, line in lines.items():
        assert "Reached 0" not in line, f"fabricated zero survived on {tok}: {line!r}"
    assert lines["video_top1_reach"] == "400K views", lines["video_top1_reach"]
    assert lines["video_top2_reach"] == "300K views", lines["video_top2_reach"]
    # The honest in-feed line is untouched by the fix.
    assert lines["static_top1_reach"] == "Reached 1.4M · 2.5M impressions", lines["static_top1_reach"]
    print("  ok: reach-less video renders the views half alone — no 'Reached 0'; honest lines unchanged")


def test_trial_card_drops_a_zero_reach_viewers_cell():
    """The same fabricated zero on the Trial-Reels card (slide 7): a trial reel whose reach is 0
    must not draw a 'Viewers 0' cell. Scoped to reach — a genuine 0 likes IS a measurement."""
    from web.deck_trials import render_trial_panel             # noqa: PLC0415

    gap = {"views": 127_331, "reach": 0, "likes": 3_901, "comments": 12, "shares": 4,
           "interactions": 3_917}
    real = {**gap, "reach": 88_000}
    assert render_trial_panel(gap, None) is not None
    # Render both: the 0-reach card must differ from the one that really has a Viewers cell.
    assert render_trial_panel(gap, None) != render_trial_panel(real, None)
    # ...and must be identical to the card built with reach absent entirely.
    assert render_trial_panel(gap, None) == render_trial_panel({**gap, "reach": None}, None)
    # A reel with nothing but a zero reach yields no card at all (rather than a "0" card).
    assert render_trial_panel({"reach": 0}, None) is None
    # A genuine zero on a NON-reach metric still draws (0 likes is a real measurement).
    assert render_trial_panel({"likes": 0}, None) is not None
    print("  ok: trial card drops a 0-reach Viewers cell; a real 0 on other metrics still draws")


def test_fallback_credit_renders_its_provenance():
    """D2 (gate audit 2026-07-23). A credit written by the asset-drop fallback is a WEAKER
    evidence class than a confirmed ticket assignee, and rendered identically to one. It must
    now carry the house provenance label (web/credit.py — one vocabulary everywhere), while a
    confirmed credit stays byte-identical."""
    from web import deck_generate as gen                       # noqa: PLC0415

    reset_db()
    conn = db.get_connection()
    conn.execute("INSERT INTO people(person_id, display_name) VALUES('conf@x.com','Confirmed Carla')")
    conn.execute("INSERT INTO people(person_id, display_name) VALUES('fb@x.com','Fallback Fred')")
    # Content rows first — posts.content_id and credits.content_id both FK to them.
    add_content(conn, "c_conf", task_id="T1")
    add_content(conn, "c_fb", task_id="T2")
    # Confirmed (assignee) credit on the top in-feed post.
    add_post(conn, "S_CONF", "instagram", "INSTAGRAM_MEDIA", published="2026-06-16T10:00:00+00:00",
             permalink="https://www.instagram.com/p/CONF1/", content_id="c_conf")
    add_metric(conn, "S_CONF", impressions=3_000_000, reach=1_800_000)
    add_post(conn, "CU_CONF", "instagram", "INSTAGRAM_MEDIA", source="clickup",
             permalink="https://www.instagram.com/p/CONF1/", content_id="c_conf")
    conn.execute("INSERT INTO credits(content_id, person_id, role, source, attribution_method) "
                 "VALUES('c_conf','conf@x.com','editor','clickup','assignee')")
    # Fallback (asset_provider_fallback) credit on the second in-feed post.
    add_post(conn, "S_FB", "instagram", "INSTAGRAM_MEDIA", published="2026-06-17T10:00:00+00:00",
             permalink="https://www.instagram.com/p/FBK1/", content_id="c_fb")
    add_metric(conn, "S_FB", impressions=2_800_000, reach=1_500_000)
    add_post(conn, "CU_FB", "instagram", "INSTAGRAM_MEDIA", source="clickup",
             permalink="https://www.instagram.com/p/FBK1/", content_id="c_fb")
    conn.execute("INSERT INTO credits(content_id, person_id, role, source, attribution_method) "
                 "VALUES('c_fb','fb@x.com','editor','clickup','asset_provider_fallback')")
    conn.commit()
    conn.close()

    d = deck(platform="instagram", week="2026-W25")
    by_name = {(x.get("editor") or {}).get("display_name"): x.get("editor")
               for x in d["performers"]["static"]["top"]}
    assert by_name.get("Confirmed Carla"), by_name
    assert by_name["Confirmed Carla"]["credit_is_weaker"] is False
    assert by_name.get("Fallback Fred"), by_name
    assert by_name["Fallback Fred"]["credit_is_weaker"] is True
    assert by_name["Fallback Fred"]["credit_label"] == "via asset drop"

    prov = gen.provenance_for_slots(d)
    assert "via asset drop" in prov.values(), prov
    # The confirmed slot must NOT be marked.
    conf_slot = next(s for s, (k, b, i) in
                     {"static_top1": ("static", "top", 0), "static_top2": ("static", "top", 1)}.items()
                     if (d["performers"]["static"]["top"][i].get("editor") or {}).get("display_name")
                     == "Confirmed Carla")
    assert conf_slot not in prov, f"a confirmed credit must not be marked: {prov}"

    values = gen.build_token_values(d, {})
    reqs = gen.shoutout_requests(values, None, prov)
    inserted = {r["insertText"]["objectId"]: r["insertText"]["text"]
                for r in reqs if "insertText" in r}
    joined = " | ".join(inserted.values())
    assert "(via asset drop)" in joined, joined
    assert "\n" in joined, "the provenance must ride a SECOND line (inline needs <11pt)"
    # A confirmed credit gets no positional insert at all — the token fill stands, unchanged.
    assert "Confirmed" not in joined, f"confirmed credit must stay byte-identical: {joined}"
    print("  ok: fallback credit renders 'via asset drop'; confirmed credit byte-identical")


def test_confirmed_credit_never_marked_by_a_weaker_sibling_row():
    """INVERSE ERROR (adversarial review). The bridge joins a ticket's SIBLING content rows, so
    one person legitimately arrives twice — an `assignee` credit on `clickup:<id>` and an
    `asset_provider_fallback` on its Drive-asset sibling. Taking the first row back made the
    rendered provenance depend on rowid order: a confirmed assignee rendered "via asset drop"
    purely because the sibling row was created first. A real person must never carry a
    weaker-evidence marker they did not earn. Strongest tier wins, in BOTH orders."""
    from web import deck_generate as gen                       # noqa: PLC0415

    for label, first_cid, first_m, second_cid, second_m in (
        ("assignee first", "clickup:T1", "assignee", "ZZZ_DRIVE", "asset_provider_fallback"),
        ("fallback first", "AAA_DRIVE", "asset_provider_fallback", "clickup:T1", "assignee"),
    ):
        reset_db()
        conn = db.get_connection()
        conn.execute("INSERT INTO people(person_id, display_name) VALUES('ed','Real Human')")
        for cid in (first_cid, second_cid):
            add_content(conn, cid, task_id="T1")
        for cid, m in ((first_cid, first_m), (second_cid, second_m)):
            conn.execute("INSERT INTO credits(content_id, person_id, role, source, "
                         "attribution_method) VALUES(?,'ed','editor','clickup',?)", (cid, m))
        add_post(conn, "S1", "instagram", "INSTAGRAM_MEDIA", published="2026-06-16T10:00:00+00:00",
                 permalink="https://www.instagram.com/p/INV1/", content_id="clickup:T1")
        add_metric(conn, "S1", impressions=3_000_000, reach=1_800_000)
        add_post(conn, "CU1", "instagram", "INSTAGRAM_MEDIA", source="clickup",
                 permalink="https://www.instagram.com/p/INV1/", content_id="clickup:T1")
        conn.commit()
        conn.close()
        d = deck(platform="instagram", week="2026-W25")
        ed = d["performers"]["static"]["top"][0].get("editor") or {}
        assert ed.get("credit_via") == "assignee", f"[{label}] strongest tier must win: {ed}"
        assert ed.get("credit_is_weaker") is False, f"[{label}] unearned marker: {ed}"
        assert not gen.provenance_for_slots(d), f"[{label}] confirmed credit must not be marked"
    print("  ok: a confirmed credit is never marked by a weaker sibling row (either order)")


def test_automated_agent_never_shouted_out():
    """D3. An automated agent (Larry / Perplexity) is not a person and must never occupy a
    Shoutout line. Today the bridge's cp.source='clickup' join keeps them out by accident;
    this pins the RULE so widening that join can't silently ship 'Shoutout Larry'."""
    reset_db()
    conn = db.get_connection()
    conn.execute("INSERT INTO people(person_id, display_name, is_automated) "
                 "VALUES('larry','Larry',1)")
    add_content(conn, "c_auto", task_id="T9")
    add_post(conn, "S_AUTO", "instagram", "INSTAGRAM_MEDIA", published="2026-06-16T10:00:00+00:00",
             permalink="https://www.instagram.com/p/AUTO1/", content_id="c_auto")
    add_metric(conn, "S_AUTO", impressions=3_000_000, reach=1_800_000)
    add_post(conn, "CU_AUTO", "instagram", "INSTAGRAM_MEDIA", source="clickup",
             permalink="https://www.instagram.com/p/AUTO1/", content_id="c_auto")
    conn.execute("INSERT INTO credits(content_id, person_id, role, source, attribution_method) "
                 "VALUES('c_auto','larry','editor','automated','automated_rule')")
    conn.commit()
    conn.close()

    d = deck(platform="instagram", week="2026-W25")
    names = [(x.get("editor") or {}).get("display_name")
             for x in d["performers"]["static"]["top"]]
    assert "Larry" not in names, f"an automated agent must never be credited on the deck: {names}"
    assert any("automated" in n and "never thanked as a person" in n for n in d["notes"]), d["notes"]
    print("  ok: automated agent excluded from deck credits, with an honest note")


def test_posts_block_production_cadence():
    """Refinement (1): the Posts block auto-fills per-day cadence + per-type totals + Trial Reels
    from typed sub_type tickets (windowed by date_done) when the week has REAL coverage
    (>= MIN_TYPED_TICKETS typed tickets)."""
    from web import deck_generate as gen  # noqa: PLC0415
    reset_db()
    conn = db.get_connection()
    # six typed IG tickets done in W25 (real-coverage week: clears the MIN_TYPED_TICKETS gate)
    add_content(conn, "clickup:R1", sub_type="Instagram- Reel", platform="instagram", date_done="2026-06-16", task_id="R1")
    add_content(conn, "clickup:C1", sub_type="Instagram- Carousel", platform="instagram", date_done="2026-06-16", task_id="C1")
    add_content(conn, "clickup:B1", sub_type="Instagram- BSU", platform="instagram", date_done="2026-06-17", task_id="B1")
    add_content(conn, "clickup:R2", sub_type="Instagram- Reel", platform="instagram", date_done="2026-06-18", task_id="R2")
    add_content(conn, "clickup:C2", sub_type="Instagram- Carousel", platform="instagram", date_done="2026-06-19", task_id="C2")
    add_content(conn, "clickup:R3", sub_type="Instagram- Reel", platform="instagram", date_done="2026-06-19", task_id="R3")
    # a BURST day (4 flagship reels on 06-18) -> cadence-surplus Trial Reels count = 4 - 1 = 3
    for i in range(4):
        add_post(conn, f"TR{i}", "instagram", "INSTAGRAM_REEL", published=f"2026-06-18T1{i}:00:00+00:00")
        add_metric(conn, f"TR{i}", views=1000 + i, reach=500 + i)
    # PRIOR week (W24, 06-07..13) also has real coverage -> pw_posts_block must auto-fill too
    for i, (st, dd) in enumerate((("Instagram- Carousel", "2026-06-09"), ("Instagram- BSU", "2026-06-09"),
                                  ("Instagram- Reel", "2026-06-10"), ("Instagram- Carousel", "2026-06-11"),
                                  ("Instagram- Reel", "2026-06-12"), ("Instagram- BSU", "2026-06-13"))):
        add_content(conn, f"clickup:PW{i}", sub_type=st, platform="instagram", date_done=dd, task_id=f"PW{i}")
    conn.commit()
    conn.close()

    d = deck(platform="instagram", week="2026-W25")
    prod = d["post_counts"]["production"]["this_week"]
    assert prod["has_data"] is True and prod["typed_tickets"] == 6, prod
    assert prod["totals"] == {"bsu": 1, "carousel": 2, "reel": 3, "total": 6}, prod["totals"]
    assert prod["trial_reels"] == 3, prod["trial_reels"]   # 06-18 burst day: 4 reels - 1 flagship
    days = {x["date"]: sorted(x["types"]) for x in prod["per_day"]}
    assert days["2026-06-16"] == ["Carousel", "Reel"] and days["2026-06-17"] == ["BSU"], days
    tw_block = gen.build_token_values(d, {})["tw_posts_block"]
    assert "6/16 -" in tw_block and "Total: 6" in tw_block, tw_block
    # 06-18's slot is fallback-crowned (no live link) -> the trial line names the 0/1 bridging.
    assert "( 3 Trial Reels — 0/1 curated slots live-linked )" in tw_block, tw_block
    assert "Published posts" not in tw_block, "ticket-side (curated) must win over the post-side fallback"
    # prior-week auto-fill (distinct window) — pw block populated and not equal to the tw block
    prior = d["post_counts"]["production"]["prior_week"]
    assert prior["has_data"] is True and prior["totals"]["carousel"] == 2, prior
    pw_block = gen.build_token_values(d, {})["pw_posts_block"]
    assert "6/9 -" in pw_block and pw_block != tw_block, pw_block
    # manual override wins even when the auto block is POPULATED (precedence is manual -> auto -> "")
    assert gen.build_token_values(d, {"posts_tw": "HAND-BUILT"})["tw_posts_block"] == "HAND-BUILT", "manual must win over a populated auto block"
    print("  ok: Posts block auto-fills this+prior week; manual override wins over a populated block")


def test_posts_block_coverage_gate_rejects_fragment():
    """The ladder gate (W26 incident): a week with a FRAGMENT of typed tickets (e.g. 2 BSUs while
    the team's real production is 12-16 pieces) must NOT render a misleading 'Total: 2' — the
    ticket-side wins only with >= MIN_TYPED_TICKETS typed tickets. Coverage PERCENT is no gate:
    the fragment week scores 100% (2 typed / 2 done) and must still fall back."""
    from web import deck as deckmod  # noqa: PLC0415
    from web import deck_generate as gen  # noqa: PLC0415
    reset_db()
    conn = db.get_connection()
    # the W26 shape: exactly two typed tickets, nothing else done -> coverage_pct = 100
    add_content(conn, "clickup:F1", sub_type="Instagram- BSU", platform="instagram", date_done="2026-06-17", task_id="F1")
    add_content(conn, "clickup:F2", sub_type="Instagram- BSU", platform="instagram", date_done="2026-06-17", task_id="F2")
    # published feed posts -> the post-side fallback has data
    add_post(conn, "GP1", "instagram", "INSTAGRAM_REEL", published="2026-06-16T10:00:00+00:00")
    add_metric(conn, "GP1", views=500_000, reach=300_000)
    add_post(conn, "GP2", "instagram", "INSTAGRAM_MEDIA", published="2026-06-17T10:00:00+00:00")
    add_metric(conn, "GP2", impressions=100_000, reach=80_000)
    conn.commit()
    conn.close()

    d = deck(platform="instagram", week="2026-W25")
    prod = d["post_counts"]["production"]["this_week"]
    assert prod["typed_tickets"] == 2 and prod["coverage_pct"] == 100.0, prod
    assert prod["has_data"] is False, "a 100%-coverage FRAGMENT must still fail the absolute gate"
    assert prod["min_typed_tickets"] == deckmod.MIN_TYPED_TICKETS, prod
    # the cadence/totals still ride the payload for inspection — gating hides nothing
    assert prod["totals"]["bsu"] == 2, prod["totals"]
    block = gen.build_token_values(d, {})["tw_posts_block"]
    assert "Published posts" in block, f"gated week must use the post-side fallback: {block}"
    assert "BSU" not in block, f"the ticket fragment's types must not render: {block}"
    assert any("coverage gate" in n for n in d["notes"]), d["notes"]
    print("  ok: 2-ticket fragment (even at 100% coverage) falls back to post-side; note explains")


def test_posts_block_ignores_untyped_subtype():
    """Refinement (1) fix: a sub_type that's not BSU/Carousel/Reel (Story / Text Post / Long Form)
    is NOT rendered in the per-day cadence and NOT counted — so the day lines always reconcile with
    the Total, and an all-untyped week degrades to the manual block (never a self-contradictory one)."""
    reset_db()
    conn = db.get_connection()
    add_content(conn, "clickup:B1", sub_type="Instagram- BSU", platform="instagram", date_done="2026-06-16", task_id="B1")
    add_content(conn, "clickup:ST1", sub_type="Instagram- Story", platform="instagram", date_done="2026-06-17", task_id="ST1")  # untyped
    conn.commit()
    conn.close()
    prod = deck(platform="instagram", week="2026-W25")["post_counts"]["production"]["this_week"]
    assert prod["typed_tickets"] == 1 and prod["totals"]["total"] == 1, prod   # the Story is not counted
    days = {x["date"]: x["types"] for x in prod["per_day"]}
    assert days == {"2026-06-16": ["BSU"]}, days   # the Story day renders NO line (would contradict Total)

    # a week whose ONLY typed ticket is untyped -> degrade (has_data False, manual stands)
    reset_db()
    conn = db.get_connection()
    add_content(conn, "clickup:ST2", sub_type="Instagram- Story", platform="instagram", date_done="2026-06-16", task_id="ST2")
    conn.commit()
    conn.close()
    prod2 = deck(platform="instagram", week="2026-W25")["post_counts"]["production"]["this_week"]
    assert prod2["has_data"] is False and prod2["per_day"] == [], prod2
    print("  ok: untyped sub_types skipped (cadence reconciles with Total; all-untyped degrades)")


def test_posts_block_postside_fallback():
    """Degrade ladder rung 3: with NO typed tickets but published feed posts, the Posts block falls
    back to the POST-SIDE Sprout view — per-day BROAD Reel-vs-in-feed split (never BSU/Carousel,
    which Sprout can't distinguish) + the Trial Reels proxy + a published-counts note. Manual wins."""
    from web import deck_generate as gen  # noqa: PLC0415
    reset_db()
    conn = db.get_connection()
    add_post(conn, "PR1", "instagram", "INSTAGRAM_REEL", published="2026-06-16T10:00:00+00:00")
    add_metric(conn, "PR1", views=500_000, reach=300_000)
    add_post(conn, "PR2", "instagram", "INSTAGRAM_REEL", published="2026-06-16T11:00:00+00:00")
    add_metric(conn, "PR2", views=400_000, reach=200_000)
    add_post(conn, "PS1", "instagram", "INSTAGRAM_MEDIA", published="2026-06-17T10:00:00+00:00")
    add_metric(conn, "PS1", impressions=100_000, reach=80_000)
    # a BURST day (3 reels on 06-18) -> cadence-surplus trials = 3 - 1 = 2; the 2-reel 06-16 is
    # normal cadence and contributes nothing.
    for i in range(3):
        add_post(conn, f"PT{i}", "instagram", "INSTAGRAM_REEL", published=f"2026-06-18T1{i}:00:00+00:00")
        add_metric(conn, f"PT{i}", views=1_000 + i, reach=500 + i)
    conn.commit()
    conn.close()

    d = deck(platform="instagram", week="2026-W25")
    prod = d["post_counts"]["production"]
    assert prod["this_week"]["has_data"] is False, "no typed tickets -> ticket-side empty"
    post = prod["this_week_postside"]
    assert post["has_data"] is True and post["totals"] == {"reel": 5, "static": 1, "total": 6}, post
    assert post["trial_reels"] == 2, post   # the 06-18 burst day's surplus
    block = gen.build_token_values(d, {})["tw_posts_block"]
    assert "BSU" not in block and "Carousel" not in block, f"post-side must never invent sub-types: {block}"
    assert "6/16 - 2 Reels" in block and "5 Reels" in block and "1 In-feed" in block, block
    # The trial line now carries the curated-slot bridging receipt: the 06-18 burst day's
    # slot was fallback-crowned (no live link), so 0/1 live-linked.
    assert "( 2 Trial Reels — 0/1 curated slots live-linked )" in block and "Published posts" in block, block
    assert gen.build_token_values(d, {"posts_tw": "MANUAL"})["tw_posts_block"] == "MANUAL", "manual wins over post-side"
    print("  ok: post-side fallback (broad split + note, no BSU/Carousel) when ticket absent; manual wins")


def test_classification_days_are_et():
    """Classification day buckets are AMERICA/NEW_YORK calendar days (team decision
    2026-07-20), not UTC date prefixes: a reel published 01:30 UTC belongs to the PRIOR
    ET evening. Here 2 same-UTC-day reels + 1 reel stamped 01:30Z the NEXT UTC day form a
    3-reel ET burst (2 trials); under UTC prefixes no day would reach the 3-reel burst
    threshold and the count would be 0. The Rant/W29 incident, in miniature."""
    from web import deck as deckmod  # noqa: PLC0415
    reset_db()
    conn = db.get_connection()
    # Tue 2026-06-16 ET: 10:00Z + 11:00Z (06:00/07:00 ET) + Wed 01:30Z (= Tue 21:30 ET).
    for pid, stamp in (("ET1", "2026-06-16T10:00:00+00:00"),
                       ("ET2", "2026-06-16T11:00:00+00:00"),
                       ("ET3", "2026-06-17T01:30:00Z")):
        add_post(conn, pid, "instagram", "INSTAGRAM_REEL", published=stamp)
        add_metric(conn, pid, views=10_000, reach=8_000)
    conn.commit()
    conn.close()
    assert deckmod._class_day("2026-06-17T01:30:00Z") == "2026-06-16", "ET day helper"
    d = deck(platform="instagram", week="2026-W25")
    assert d["post_counts"]["production"]["this_week_postside"]["trial_reels"] == 2, (
        "3-reel ET burst (2 UTC days) must classify as one burst day with 2 trials: "
        f'{d["post_counts"]["production"]["this_week_postside"]}')
    print("  ok: ET day-bucketing gathers a 21:30-ET reel stamped next-day UTC into its ET day")


def test_receipts_ride_trials_and_reel_performers():
    """Every featured trial + every Reel performer carries its one-line classification
    receipt (the compressed day-bucket math), and the Posts-slide trial line carries the
    curated-slot bridging ratio — HONESTY PINS for the receipt templates (team ask
    2026-07-20, third classification round: spot-check the reasoning, not the outcome)."""
    from web import deck as deckmod  # noqa: PLC0415
    reset_db()
    conn = db.get_connection()
    # Burst day (4 reels, one TICKETED via a clickup live-link row) + a normal 1-reel day.
    for i in range(4):
        add_post(conn, f"RB{i}", "instagram", "INSTAGRAM_REEL",
                 permalink=f"https://www.instagram.com/reel/Burst{i}/",
                 published=f"2026-06-16T1{i}:00:00+00:00")
        add_metric(conn, f"RB{i}", views=900_000 - i * 100_000, reach=850_000 - i * 100_000)
    add_post(conn, "TKT", "instagram", "INSTAGRAM_REEL", source="clickup",
             permalink="https://www.instagram.com/reel/Burst0/", published=None)
    add_post(conn, "RN1", "instagram", "INSTAGRAM_REEL",
             published="2026-06-18T10:00:00+00:00")
    add_metric(conn, "RN1", views=120_000, reach=110_000)
    conn.commit()
    conn.close()
    d = deck(platform="instagram", week="2026-W25")
    trials = d["trial_reels"]
    assert trials and all((t.get("receipt") or "").startswith("Trial · ") for t in trials), trials
    assert any("reels − 1 live-linked slot" in t["receipt"] for t in trials), trials
    vt = d["performers"]["video"]["top"]
    assert vt, "expected a top reel (ticketed 800K-reach burst reel)"
    top_receipts = [x.get("receipt") or "" for x in vt]
    assert any(r.startswith("Curated · ") and "live-linked ticket" in r for r in top_receipts), top_receipts
    pool = vt + d["performers"]["video"]["bottom"]
    assert all(x.get("receipt") for x in pool), "every Reel performer carries a receipt"
    assert deckmod._normal_day_receipt(
        {"published_at": "2026-06-18T10:00:00+00:00"}).startswith("Normal cadence · 6/18 ET"), \
        "normal-day receipt template"
    prod = d["post_counts"]["production"]["this_week_postside"]
    assert prod["curated_slots"] == 1 and prod["ticketed_slots"] == 1, prod
    from web import deck_generate as gen  # noqa: PLC0415
    block = gen.build_token_values(d, {})["tw_posts_block"]
    assert "curated slots live-linked )" in block, block
    print("  ok: receipts ride trials + Reel performers; posts line carries the slot ratio")


def test_trial_count_is_burst_surplus():
    """The Trial Reels COUNT is the team's cadence-surplus definition (W27 audit: no metric
    threshold reproduces their hand count; the burst-day surplus does, exactly). Per burst day
    (>= TRIAL_BURST_MIN_REELS flagship reels) count reels beyond the 1 flagship slot; normal
    1-2-reel days contribute NOTHING — regardless of any reel's reach or views."""
    from web import deck as deckmod  # noqa: PLC0415
    reset_db()
    conn = db.get_connection()
    day_counts = {"2026-06-14": 4, "2026-06-15": 2, "2026-06-16": 3, "2026-06-17": 1}
    n = 0
    for day, cnt in day_counts.items():
        for i in range(cnt):
            n += 1
            # HIGH reach + views on purpose: cadence, not performance, defines a trial now.
            add_post(conn, f"BR{n}", "instagram", "INSTAGRAM_REEL", published=f"{day}T1{i}:00:00+00:00")
            add_metric(conn, f"BR{n}", views=400_000 + n, reach=300_000 + n)
    conn.commit()
    conn.close()

    d = deck(platform="instagram", week="2026-W25")
    # burst days: 06-14 (4 -> +3) and 06-16 (3 -> +2); 2- and 1-reel days contribute 0.
    assert d["post_counts"]["production"]["this_week_postside"]["trial_reels"] == 5, \
        d["post_counts"]["production"]["this_week_postside"]
    # the low-reach signal stays a SEPARATE question: none of these big reels "never took off".
    assert d["low_reach_reels"]["count"] == 0, d["low_reach_reels"]
    assert deckmod.TRIAL_BURST_MIN_REELS == 3 and deckmod.TRIAL_FLAGSHIP_REELS_PER_DAY == 1
    print("  ok: trials = burst-day surplus over the flagship slot; performance plays no part")


def test_posts_block_degrades_to_blank():
    """Rung 4: truly empty week (no typed tickets AND no published feed posts — only a Story, which
    is not in-feed) -> the auto Posts block is blank and the manual ?posts_tw= entry stands."""
    from web import deck_generate as gen  # noqa: PLC0415
    reset_db()
    conn = db.get_connection()
    add_post(conn, "STO", "instagram", "INSTAGRAM_STORY", published="2026-06-16T10:00:00+00:00")
    add_metric(conn, "STO", impressions=900, reach=700)
    conn.commit()
    conn.close()

    d = deck(platform="instagram", week="2026-W25")
    prod = d["post_counts"]["production"]
    assert prod["this_week"]["has_data"] is False and prod["this_week_postside"]["has_data"] is False, prod
    assert gen.build_token_values(d, {})["tw_posts_block"] == "", "truly empty week -> blank auto block"
    assert gen.build_token_values(d, {"posts_tw": "MANUAL"})["tw_posts_block"] == "MANUAL", "manual stands"
    print("  ok: truly empty week (only a Story) -> blank; manual override stands")


def test_no_platform_defaults_to_single_platform():
    """All-Platforms was dropped: a request without a platform defaults to ONE platform — it
    never assembles a mixed cross-platform deck."""
    seed()
    d = deck()  # no platform param
    assert d["platform"] in ("instagram", "youtube"), d["platform"]
    assert d["platform_label"] != "All platforms", d["platform_label"]
    print("  ok: no-platform request defaults to a single platform (All-Platforms dropped)")




def test_trial_slots_exclude_all_ticketed_reels():
    """The Supergirl regression (W28, Jul 9): a burst day carrying TWO ticketed productions
    must exclude BOTH from the trial surplus — curated production is definitionally not a
    trial, however many ship in one day. The count and the FEATURED list read one
    computation, so a ticketed reel can never be featured as a \"trial\" either. A ticketless
    burst day keeps the conservative top-views floor (audit-proven W27 arithmetic)."""
    reset_db()
    conn = db.get_connection()
    # Burst day A: 5 reels, TWO ticketed (a "REEL + REEL" curated day) -> surplus 3.
    for i in range(5):
        add_post(conn, f"TA{i}", "instagram", "INSTAGRAM_REEL",
                 permalink=f"https://www.instagram.com/reel/TickA{i}/",
                 published=f"2026-06-15T1{i}:00:00+00:00")
        add_metric(conn, f"TA{i}", views=500_000 - i * 50_000, reach=200_000)
    for i in (0, 2):   # ticket the #1 AND the #3 by views — the flagged case was a #2
        add_content(conn, f"cu:tickA{i}", date_done="2026-06-15")
        add_post(conn, f"CU_A{i}", "instagram", None, handle=None, source="clickup",
                 permalink=f"https://www.instagram.com/reel/TickA{i}/", content_id=f"cu:tickA{i}")
    # Burst day B: 3 reels, NO tickets -> top-views floor -> surplus 2.
    for i in range(3):
        add_post(conn, f"TB{i}", "instagram", "INSTAGRAM_REEL",
                 permalink=f"https://www.instagram.com/reel/TickB{i}/",
                 published=f"2026-06-16T1{i}:00:00+00:00")
        add_metric(conn, f"TB{i}", views=90_000 - i * 10_000, reach=50_000)
    conn.commit()
    conn.close()

    d = deck(platform="instagram", week="2026-W25")
    post = d["post_counts"]["production"]["this_week_postside"]
    assert post["trial_reels"] == 3 + 2, post["trial_reels"]   # 5-2 (both ticketed out) + 3-1
    featured = {t["post_id"] for t in d["trial_reels"]}
    assert "TA0" not in featured and "TA2" not in featured, (
        "a TICKETED reel must never be featured as a trial: " + repr(featured))
    # top surplus by views = TA1 (450K, unticketed) — the reel between the two productions.
    assert d["trial_reels"][0]["post_id"] == "TA1", d["trial_reels"]
    print("  ok: every ticketed reel excluded from trial count + featured; floor on ticketless days")




def test_benchmark_gates_top_with_honest_closest_miss():
    """Team benchmarks (web/deck_config.py): a post below the stated accounts-reached
    benchmark never pads a TOP slide — even as the week's best — and a zero-qualifier week
    carries the honest closest-miss message instead of an empty or padded slide."""
    reset_db()
    conn = db.get_connection()
    # statics: the week's best reaches 940K — UNDER the 1M in-feed benchmark.
    add_post(conn, "UB_S1", "instagram", "INSTAGRAM_MEDIA", published="2026-06-16T10:00:00+00:00")
    add_metric(conn, "UB_S1", impressions=2_000_000, reach=940_000)
    add_post(conn, "UB_S2", "instagram", "INSTAGRAM_MEDIA", published="2026-06-17T10:00:00+00:00")
    add_metric(conn, "UB_S2", impressions=500_000, reach=400_000)
    # reels: one clears the 800K reel benchmark, one huge-views reel misses it on reach.
    add_post(conn, "UB_R1", "instagram", "INSTAGRAM_REEL", published="2026-06-16T10:00:00+00:00")
    add_metric(conn, "UB_R1", views=600_000, reach=850_000)
    add_post(conn, "UB_R2", "instagram", "INSTAGRAM_REEL", published="2026-06-17T10:00:00+00:00")
    add_metric(conn, "UB_R2", views=5_000_000, reach=700_000)   # best views, sub-benchmark reach
    conn.commit()
    conn.close()

    d = deck(platform="instagram", week="2026-W25")
    perf = d["performers"]
    # in-feed: NOBODY qualifies -> empty top + the message naming the benchmark and closest.
    assert perf["static"]["top"] == [], perf["static"]["top"]
    bm = perf["static"]["benchmark"]
    assert bm["min_reach"] == 1_000_000 and bm["qualified"] == 0, bm
    assert bm["closest"]["post_id"] == "UB_S1" and bm["closest"]["reach"] == 940_000, bm
    assert "No in-feed post reached the 1M benchmark" in bm["message"], bm["message"]
    assert "940K" in bm["message"], bm["message"]
    assert any("1M benchmark" in n for n in d["notes"]), "the honest state must ride the notes"
    # reels: only the benchmark-clearing reel is top. The 5M-view reel misses the top on
    # REACH — and under threshold membership (2026-08-03, replacing the old notional-best
    # exclusion) that same sub-800K reach makes it a BOTTOM performer, views regardless:
    # the bar keys on reach, never on the ranking value.
    assert [x["post_id"] for x in perf["video"]["top"]] == ["UB_R1"], perf["video"]["top"]
    vbm = perf["video"]["benchmark"]
    assert vbm["min_reach"] == 800_000 and vbm["qualified"] == 1 and "message" not in vbm, vbm
    assert [x["post_id"] for x in perf["video"]["bottom"]] == ["UB_R2"], perf["video"]["bottom"]
    # in-feed: both sub-1M statics are bottoms, weakest reach first — UB_S1 is the top
    # slide's "closest miss" AND a bottom member; the two slides state the same truth.
    assert [x["post_id"] for x in perf["static"]["bottom"]] == ["UB_S2", "UB_S1"], perf["static"]["bottom"]
    print("  ok: benchmarks gate the top slides; closest miss reported; sub-bar reach -> bottom by threshold")


def test_trials_never_in_performer_pools():
    """Team feedback pin: a trial-classified reel appears on NEITHER Top nor Bottom
    Performing Reels — however big or small it ran — while the Trial slide still features
    it. One burst day: a ticketed flagship + three trials (one huge, one mid, one small)."""
    reset_db()
    conn = db.get_connection()
    day = "2026-06-16"
    specs = [("TRL_FLAG", 400_000, 900_000, "https://www.instagram.com/reel/TFLAG1/"),  # ticketed
             ("TRL_BIG", 2_000_000, 950_000, "https://www.instagram.com/reel/TBIG1/"),  # trial, huge
             ("TRL_MID", 150_000, 120_000, "https://www.instagram.com/reel/TMID1/"),    # trial, mid
             ("TRL_LOW", 40_000, 30_000, "https://www.instagram.com/reel/TLOW1/")]      # trial, low
    for pid, v, rch, pl in specs:
        add_post(conn, pid, "instagram", "INSTAGRAM_REEL", permalink=pl,
                 published=f"{day}T10:00:00+00:00")
        add_metric(conn, pid, views=v, reach=rch)
    # a normal-cadence day reel: the honest bottom candidate (non-trial, >=100K views)
    add_post(conn, "NRM_R", "instagram", "INSTAGRAM_REEL", published="2026-06-18T10:00:00+00:00")
    add_metric(conn, "NRM_R", views=120_000, reach=820_000)
    # the ticket that makes TRL_FLAG curated
    add_content(conn, "clickup:TF1", task_id="TF1")
    add_post(conn, "CU_TF", "instagram", None, handle=None, source="clickup",
             permalink="https://www.instagram.com/reel/TFLAG1/", content_id="clickup:TF1")
    conn.commit()
    conn.close()

    d = deck(platform="instagram", week="2026-W25")
    video_ids = [x["post_id"] for grp in ("top", "bottom") for x in d["performers"]["video"][grp]]
    assert "TRL_BIG" not in video_ids, f"a HUGE trial must not be a top reel: {video_ids}"
    assert "TRL_MID" not in video_ids and "TRL_LOW" not in video_ids, video_ids
    assert "TRL_FLAG" in video_ids, "the ticketed flagship stays a performer"
    featured = {t["post_id"] for t in d["trial_reels"]}
    assert "TRL_BIG" in featured, "the trial still owns its own slide"
    assert d["post_counts"]["production"]["this_week_postside"]["trial_reels"] == 3
    assert any("trial reel(s) excluded" in n for n in d["notes"]), d["notes"]
    print("  ok: trials never enter performer pools (top OR bottom); Trial slide keeps them")


# --------------------------------------------------------------------------- #
# Bottom THRESHOLD membership (team decision 2026-08-03 — Instagram only)
# --------------------------------------------------------------------------- #
def test_ig_bottom_truncation_note_counts_all_under_bar():
    """When more posts sit under the bar than the SLIDE renders (RENDERED_BOTTOM_CARDS=2,
    the two-card change), the note states the TRUE under-bar count (not just the
    floor-cleared survivors), the rendered count, and the preview list when it differs."""
    reset_db()
    conn = db.get_connection()
    # 8 reels under the 800K bar; RTR1 clears it (top). RTR8/RTR9 are also under the 100K
    # floor, so the pool is 6 -> shown 5, truncated 1 — but 8 are under the bar. Max two
    # reels per ET day: a 3-reel day is a BURST day and the trial exclusion would eat the
    # surplus before the threshold ever saw it.
    reels = [("RTR1", 950_000, 900_000)] + [
        (f"RTR{i}", 700_000 - i * 50_000, 700_000 - i * 60_000) for i in range(2, 8)
    ] + [("RTR8", 60_000, 50_000), ("RTR9", 8_000, 6_000)]
    for i, (pid, v, rch) in enumerate(reels):
        add_post(conn, pid, "instagram", "INSTAGRAM_REEL",
                 published=f"2026-06-{14 + (i % 7)}T10:00:00+00:00")
        add_metric(conn, pid, views=v, reach=rch)
    conn.commit()
    conn.close()

    d = deck(platform="instagram", week="2026-W25")
    vid = d["performers"]["video"]
    bt = vid["bottom_threshold"]
    assert bt["below"] == 8 and bt["shown"] == 5 and bt["truncated"] == 1, bt
    assert vid["bottom_below_floor"] == 2, vid["bottom_below_floor"]
    note = next(n for n in d["notes"] if n.startswith("Bottom Reels:"))
    assert "8 under the 800K accounts-reached bar" in note, note
    assert "the slide renders the weakest 2" in note, note
    assert "the preview lists the weakest 5" in note, note
    assert "believed-in" in note, f"floor drops must be named so 8-vs-2 reads honestly: {note}"
    print("  ok: note counts ALL under-bar posts, names the 2 rendered + the 5 previewed + the floor")


def test_ig_bottom_note_fires_between_rendered_and_cap():
    """The two-card follow-up to the note: with 3 under the bar (no payload truncation at
    all) the slide still renders only 2 — the note must fire and name both counts. With
    exactly 2 under the bar, both render and NO note appears."""
    reset_db()
    conn = db.get_connection()
    statics = [("NT_S1", 1_500_000), ("NT_S2", 700_000), ("NT_S3", 400_000), ("NT_S4", 200_000)]
    for i, (pid, rch) in enumerate(statics):
        add_post(conn, pid, "instagram", "INSTAGRAM_MEDIA",
                 published=f"2026-06-{15 + i}T10:00:00+00:00")
        add_metric(conn, pid, impressions=rch * 2, reach=rch)
    conn.commit()
    conn.close()
    d = deck(platform="instagram", week="2026-W25")
    st = d["performers"]["static"]
    assert st["bottom_threshold"] == {"below_reach": 1_000_000, "below": 3,
                                      "overlap_excluded": 0, "shown": 3, "truncated": 0}, \
        st["bottom_threshold"]
    note = next(n for n in d["notes"] if n.startswith("Bottom in-feed posts:")), d["notes"]
    note = note[0]
    assert "3 under the 1M accounts-reached bar" in note, note
    assert "the slide renders the weakest 2; the preview lists the weakest 3" in note, note

    # exactly two under the bar -> both render -> no note
    reset_db()
    conn = db.get_connection()
    for i, (pid, rch) in enumerate([("NT2_S1", 1_500_000), ("NT2_S2", 700_000),
                                    ("NT2_S3", 400_000)]):
        add_post(conn, pid, "instagram", "INSTAGRAM_MEDIA",
                 published=f"2026-06-{15 + i}T10:00:00+00:00")
        add_metric(conn, pid, impressions=rch * 2, reach=rch)
    conn.commit()
    conn.close()
    d = deck(platform="instagram", week="2026-W25")
    assert not any(n.startswith("Bottom in-feed posts:") for n in d["notes"]), \
        "2 under the bar = both rendered = nothing to disclose"
    print("  ok: note fires at 3+ under the bar (2 rendered), silent at exactly 2")


def test_ig_bottom_threshold_membership():
    """The W31 regression pin: a <=5-post in-feed cohort must NEVER empty the Bottom slide
    again. Under threshold membership every measured post under the 1M accounts-reached bar
    is a bottom performer, weakest reach first; the displayed Top never repeats."""
    reset_db()
    conn = db.get_connection()
    # The real W31 shape: 4 in-feed posts, exactly one at/above 1M reach.
    statics = [("W31_S1", 1_762_303), ("W31_S2", 772_948), ("W31_S3", 252_855),
               ("W31_S4", 222_601)]
    for i, (pid, rch) in enumerate(statics):
        add_post(conn, pid, "instagram", "INSTAGRAM_MEDIA",
                 published=f"2026-06-{15 + i}T10:00:00+00:00")
        add_metric(conn, pid, impressions=rch * 2, reach=rch)
    conn.commit()
    conn.close()

    d = deck(platform="instagram", week="2026-W25")
    st = d["performers"]["static"]
    assert [x["post_id"] for x in st["top"]] == ["W31_S1"], st["top"]
    assert [x["post_id"] for x in st["bottom"]] == ["W31_S4", "W31_S3", "W31_S2"], \
        f"threshold membership, weakest first — the old rule emptied this: {st['bottom']}"
    bt = st["bottom_threshold"]
    assert bt == {"below_reach": 1_000_000, "below": 3, "overlap_excluded": 0,
                  "shown": 3, "truncated": 0}, bt
    assert "bottom_absence" not in st, "a populated bottom carries no absence block"
    print("  ok: threshold membership fills the bottom from a 4-post cohort (W31 pin)")


def test_ig_bottom_all_cleared_absence():
    """An empty IG Bottom slide must state WHICH emptiness is true. All-cleared week: every
    in-feed post at/above 1M -> the plural message; a single reel at/above 800K -> the
    singular one. Both land in notes AND on the payload block the renderer reads."""
    reset_db()
    conn = db.get_connection()
    add_post(conn, "AC_S1", "instagram", "INSTAGRAM_MEDIA", published="2026-06-15T10:00:00+00:00")
    add_metric(conn, "AC_S1", impressions=3_000_000, reach=1_500_000)
    add_post(conn, "AC_S2", "instagram", "INSTAGRAM_MEDIA", published="2026-06-16T10:00:00+00:00")
    add_metric(conn, "AC_S2", impressions=2_500_000, reach=1_200_000)
    add_post(conn, "AC_R1", "instagram", "INSTAGRAM_REEL", published="2026-06-17T10:00:00+00:00")
    add_metric(conn, "AC_R1", views=900_000, reach=850_000)
    conn.commit()
    conn.close()

    d = deck(platform="instagram", week="2026-W25")
    st, vid = d["performers"]["static"], d["performers"]["video"]
    assert len(st["top"]) == 2 and st["bottom"] == [], (st["top"], st["bottom"])
    assert st["bottom_absence"]["reason"] == "all_cleared", st["bottom_absence"]
    assert st["bottom_absence"]["message"] == (
        "All 2 in-feed posts cleared the 1M accounts-reached bar this week — no bottom "
        "performer to show."), st["bottom_absence"]["message"]
    assert vid["bottom"] == [] and vid["bottom_absence"]["reason"] == "all_cleared", vid
    assert vid["bottom_absence"]["message"] == (
        "The week's only Reel cleared the 800K accounts-reached bar — no bottom performer "
        "to show."), vid["bottom_absence"]["message"]
    for msg in (st["bottom_absence"]["message"], vid["bottom_absence"]["message"]):
        assert msg in d["notes"], f"absence message must ride the notes: {msg}"
    print("  ok: all-cleared week states its own emptiness (plural + singular voices)")


def test_ig_bottom_threshold_keys_on_reach_not_views():
    """The cross-metric pin (the wrong-type-read shape): the bar compares REACH — never the
    reel ranking value (= VIEWS). A 5M-view reel under 800K reach IS a bottom performer; a
    reach-gap reel (reach NULL) never qualifies on the strength of a gap, however low its
    views; a low-view reel at/above the bar is NOT a bottom."""
    reset_db()
    conn = db.get_connection()
    add_post(conn, "XM_TOP", "instagram", "INSTAGRAM_REEL", published="2026-06-15T10:00:00+00:00")
    add_metric(conn, "XM_TOP", views=600_000, reach=850_000)        # displayed top (>=800K)
    add_post(conn, "XM_BIGV", "instagram", "INSTAGRAM_REEL", published="2026-06-16T10:00:00+00:00")
    add_metric(conn, "XM_BIGV", views=5_000_000, reach=700_000)     # huge views, sub-bar reach
    add_post(conn, "XM_GAP", "instagram", "INSTAGRAM_REEL", published="2026-06-17T10:00:00+00:00")
    add_metric(conn, "XM_GAP", views=500_000)                       # reach NULL — a data gap
    add_post(conn, "XM_OKR", "instagram", "INSTAGRAM_REEL", published="2026-06-18T10:00:00+00:00")
    add_metric(conn, "XM_OKR", views=120_000, reach=820_000)        # low views, at/above bar
    conn.commit()
    conn.close()

    d = deck(platform="instagram", week="2026-W25")
    vid = d["performers"]["video"]
    assert vid["n"] == 4, vid["n"]   # the gap reel still counts in the cohort
    bottom_ids = [x["post_id"] for x in vid["bottom"]]
    assert bottom_ids == ["XM_BIGV"], bottom_ids
    assert "XM_GAP" not in bottom_ids, "a reach gap is not a measured sub-bar reach"
    assert "XM_OKR" not in bottom_ids, "at/above the bar is never a bottom"
    assert vid["bottom_threshold"]["below"] == 1, vid["bottom_threshold"]
    print("  ok: the bar keys on reach — 5M-view sub-bar reel IS a bottom; gap + at-bar are not")


def test_position_mode_untouched_off_instagram():
    """NON-INTERFERENCE pin: platforms without a BOTTOM_REACH_THRESHOLDS entry keep the
    position-based rule AND the exact payload shape — a <=5-reel YouTube cohort still
    empties its bottom (notional-top-5 absorption), and neither bottom_threshold nor
    bottom_absence may appear anywhere in its performers payload."""
    reset_db()
    conn = db.get_connection()
    for i, (pid, v) in enumerate([("YP1", 900_000), ("YP2", 500_000), ("YP3", 200_000),
                                  ("YP4", 90_000)]):
        add_post(conn, pid, "youtube", "YOUTUBE_VIDEO",
                 published=f"2026-06-{15 + i}T10:00:00+00:00")
        add_metric(conn, pid, views=v)   # YouTube reports no reach
    conn.commit()
    conn.close()

    d = deck(platform="youtube", week="2026-W25")
    vid = d["performers"]["video"]
    assert [x["post_id"] for x in vid["top"]] == ["YP1", "YP2", "YP3", "YP4"], vid["top"]
    assert vid["bottom"] == [], "position mode: a <=5 cohort still empties the bottom"
    for grp in (vid, d["performers"]["static"]):
        assert "bottom_threshold" not in grp and "bottom_absence" not in grp, \
            f"threshold keys must never appear off-threshold platforms: {sorted(grp)}"
    assert not any("accounts-reached bar" in n for n in d["notes"]), d["notes"]
    print("  ok: YouTube keeps position mode and its exact payload shape (no threshold keys)")


def main() -> int:
    tests = [
        test_week_defaults_to_latest_complete,
        test_post_counts_and_cadence,
        test_format_split_postside_reels_and_ticketside_bsu,
        test_performers_ranking_and_bottom,
        test_editor_bridge_on_performer,
        test_designer_credit_preferred_for_shoutout,
        test_wow_account_basis,
        test_wow_blanks_without_account_data,
        test_available_metrics_omits_absent,
        test_scope_excludes_alt_and_other_platforms,
        test_invalid_platform_400,
        test_default_skips_in_progress_and_future_dated,
        test_performers_exclude_stories,
        test_reel_bottom_floored_by_views,
        test_reel_bottom_degrades_when_few_clear_floor,
        test_reel_bottom_not_floored_when_platform_has_no_reach,
        test_performers_scoped_to_flagship_tier,
        test_reach_guard_excludes_zero_reach_static,
        test_fallback_credit_renders_its_provenance,
        test_confirmed_credit_never_marked_by_a_weaker_sibling_row,
        test_automated_agent_never_shouted_out,
        test_reach_line_never_renders_a_fabricated_zero,
        test_trial_card_drops_a_zero_reach_viewers_cell,
        test_posts_block_production_cadence,
        test_posts_block_coverage_gate_rejects_fragment,
        test_posts_block_ignores_untyped_subtype,
        test_posts_block_postside_fallback,
        test_trial_count_is_burst_surplus,
        test_trial_slots_exclude_all_ticketed_reels,
        test_benchmark_gates_top_with_honest_closest_miss,
        test_trials_never_in_performer_pools,
        test_ig_bottom_threshold_membership,
        test_ig_bottom_truncation_note_counts_all_under_bar,
        test_ig_bottom_note_fires_between_rendered_and_cap,
        test_ig_bottom_all_cleared_absence,
        test_ig_bottom_threshold_keys_on_reach_not_views,
        test_position_mode_untouched_off_instagram,
        test_posts_block_degrades_to_blank,
        test_no_platform_defaults_to_single_platform,
        test_classification_days_are_et,
        test_receipts_ride_trials_and_reel_performers,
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
    print("\n" + "=" * 52)
    print("ALL PASSED" if not failed else f"{failed} TEST(S) FAILED")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())

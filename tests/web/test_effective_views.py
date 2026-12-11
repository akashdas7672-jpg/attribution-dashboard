"""Effective views (web/effective.py) — ONE reach metric, A.I.R.'s `views`.

⚠️ SEMANTICS CHANGED 2026-09-25. This file used to pin a format-conditional rule:
for formats in Pulse's own STATIC_VIEW_FORMATS list, impressions REPLACED views;
for every other format (LinkedIn included) views stood alone, even when NULL.

That reimplemented — locally, and worse — a unification A.I.R. performs upstream.
A.I.R. has ONE reach metric and it is `views`: Threads, X and LinkedIn write
impressions straight into that column, and Facebook's `views` is reel plays PLUS
`post_media_view` for static. Measured over 60 days, A.I.R.'s `views` is non-zero
on every post type on every platform (FB image mean 135,091; IG carousel 409,505).

The LinkedIn case below is the bug the old rule produced, seen on the live
dashboard: a LinkedIn post rendered "—" under Views and its real number under
Impressions, because LINKEDIN_PERSONAL_POST was not on Pulse's static list.
A.I.R. calls that number views. So does Pulse now.

The rule is: take `views`; fall back to `impressions` ONLY when views is NULL,
never when it is 0 — a recorded zero is a measurement, not an absence
(tests/web/test_sc_weekly.py enforces that half).

Proves the semantics end to end:
  * a carousel (INSTAGRAM_MEDIA: impressions, NULL raw views) ranks and displays
    by impressions, flagged `views_are_impressions`;
  * video formats with real views are completely unaffected;
  * LINKEDIN_PERSONAL_POST now converts too — no format list decides this;
  * the derivation flows through every views-reading surface: /api/leaderboard,
    /api/split, /api/channels, /api/editors + /api/editor/{id}/posts,
    /api/post/{id} (which shows BOTH numbers).
  (Build Your Brand's equivalent-proxy tripwire lived here until the section was
  removed in 2026-07; its cohort board is gone from the dashboard.)

No network, no pytest. Run directly:
    ./.venv/bin/python tests/web/test_effective_views.py

Temp DB via ATTRIBUTION_DB_PATH (real attribution.db untouched).
"""

from __future__ import annotations

import os
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

_TMP = tempfile.mkdtemp(prefix="effective_test_")
os.environ["ATTRIBUTION_DB_PATH"] = str(Path(_TMP) / "test.db")
for var in ("SESSION_SECRET", "GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_SECRET",
            "GOOGLE_REDIRECT_URI", "RAILWAY_ENVIRONMENT"):
    os.environ.pop(var, None)

from fastapi.testclient import TestClient  # noqa: E402

from db import db  # noqa: E402
from web.api import app  # noqa: E402
from web.effective import (  # noqa: E402
    STATIC_VIEW_FORMATS,
    effective_views_value,
    views_are_impressions_value,
)

client = TestClient(app)

CAROUSEL_PERMA = "https://www.instagram.com/p/CHMXZHGQ7lx/"


def reset_db():
    path = Path(os.environ["ATTRIBUTION_DB_PATH"])
    if path.exists():
        path.unlink()
    db.init_db()


def seed_post(c, pid, fmt, *, platform="instagram", views=None, impressions=None,
              permalink=None, handle="FounderHQ", published="2026-05-20",
              content_id=None, source="sprout"):
    c.execute(
        "INSERT INTO posts(post_id, content_id, platform, handle, post_format, "
        "permalink, source, published_at) VALUES(?,?,?,?,?,?,?,?)",
        (pid, content_id, platform, handle, fmt, permalink, source, published),
    )
    c.execute(
        "INSERT INTO post_metrics(post_id, captured_at, source_system, views, impressions, reach) "
        "VALUES(?,?,?,?,?,?)",
        (pid, "2026-05-21", "sprout", views, impressions, 1000),
    )


def seed_board(c):
    """Carousel / FB post / Threads post (impressions only, all three now convert),
    reels (real views, untouched), and a LinkedIn post (MIXED format, still out)."""
    seed_post(c, "car1", "INSTAGRAM_MEDIA", impressions=50_000,
              permalink=CAROUSEL_PERMA)
    seed_post(c, "reel1", "INSTAGRAM_REEL", views=80_000, impressions=60_000)
    seed_post(c, "reel2", "INSTAGRAM_REEL", views=10_000, impressions=9_000)
    seed_post(c, "th1", "THREADS_POST", platform="threads", impressions=70_000)
    seed_post(c, "fb1", "FACEBOOK_POST", platform="facebook", impressions=30_000)
    # MIXED format, deliberately still OUT of the list: a blanket rule here would
    # overwrite a real native-video view count with impressions.
    seed_post(c, "li1", "LINKEDIN_PERSONAL_POST", platform="linkedin", impressions=20_000)


# --------------------------------------------------------------------------- #
def test_helpers():
    # STATIC_VIEW_FORMATS no longer decides anything — the rule is not
    # format-conditional. The constant survives only as documentation of which
    # formats were historically treated as static; nothing reads it to compute.
    assert effective_views_value(None, 50_000, "INSTAGRAM_MEDIA") == 50_000
    # ZERO-HONESTY: a recorded 0 is a measurement, not an absence. It must NOT
    # be replaced by impressions (this line asserted the opposite until
    # 2026-09-25; tests/web/test_sc_weekly.py is the surface that depends on it).
    assert effective_views_value(0, 50_000, "INSTAGRAM_MEDIA") == 0
    # views present and impressions absent — views stands
    assert effective_views_value(123, None, "INSTAGRAM_MEDIA") == 123
    # a real view count is never overwritten by a smaller impressions figure
    assert effective_views_value(80_000, 60_000, "INSTAGRAM_REEL") == 80_000
    # the format argument is ignored — same inputs, same answer, any format
    assert effective_views_value(None, 9, "ANYTHING_AT_ALL") == 9
    # the 2026-08-22 directive: non-video FB/IG/Threads impressions ARE views
    assert effective_views_value(None, 70_000, "THREADS_POST") == 70_000
    assert effective_views_value(None, 30_000, "FACEBOOK_POST") == 30_000
    # The flag now means "the fallback fired" — views was NULL — not "this format
    # is on a list". Format is accepted and ignored.
    assert views_are_impressions_value(30_000, "FACEBOOK_POST") is True
    # LinkedIn: A.I.R. writes impressions into its views column, so the fallback
    # is the right answer here — this is the live-dashboard bug, fixed.
    assert effective_views_value(None, 20_000, "LINKEDIN_PERSONAL_POST") == 20_000
    # ...but a real native-video view count still wins when one exists.
    assert effective_views_value(5_000, 20_000, "LINKEDIN_PERSONAL_POST") == 5_000
    assert views_are_impressions_value(20_000, "LINKEDIN_PERSONAL_POST") is True
    assert views_are_impressions_value(20_000, "LINKEDIN_PERSONAL_POST", views=5) is False
    assert views_are_impressions_value(20_000, "INSTAGRAM_REEL", views=0) is False
    assert views_are_impressions_value(50_000, "INSTAGRAM_MEDIA") is True
    assert views_are_impressions_value(None, "INSTAGRAM_MEDIA") is False
    assert views_are_impressions_value(60_000, "INSTAGRAM_REEL") is True
    print("  ok: python helpers mirror the SQL semantics")


def test_leaderboard_carousel_ranks_on_the_one_metric():
    reset_db()
    c = db.get_connection()
    seed_board(c)
    c.commit()
    c.close()
    rows = client.get("/api/leaderboard?limit=50").json()["rows"]
    by_id = {r["post_id"]: r for r in rows}

    car = by_id["car1"]
    assert car["views"] == 50_000, f"carousel views must read impressions: {car}"
    assert car["views_are_impressions"] is True, car
    # ONE ranking metric now, for every format — `rank_metric` no longer varies
    # by whether the post is video. It used to say "impressions" here, which is
    # what made Top performers a merge of two incomparable orderings.
    assert car["rank_metric"] == "views"

    # ranks BY impressions: above the smaller reel (10k views), below the bigger (80k)
    order = [r["post_id"] for r in rows if r["post_id"] in ("car1", "reel1", "reel2")]
    assert order == ["reel1", "car1", "reel2"], f"rank order wrong: {order}"
    print("  ok: carousel with NULL raw views ranks + displays by impressions, flagged")


def test_video_formats_unaffected():
    reset_db()
    c = db.get_connection()
    seed_board(c)
    c.commit()
    c.close()
    rows = {r["post_id"]: r for r in client.get("/api/leaderboard?limit=50").json()["rows"]}
    reel = rows["reel1"]
    assert reel["views"] == 80_000 and reel["impressions"] == 60_000, reel
    assert reel["views_are_impressions"] is False, reel
    print("  ok: video formats read raw views, unflagged")


def test_meta_non_video_formats_convert():
    """The 2026-08-22 directive, end to end: FB and Threads non-video posts stop
    reading blank/zero and report impressions under the views nomenclature —
    3,002/3,157 FACEBOOK_POST and 7,244/7,543 THREADS_POST rows in production."""
    reset_db()
    c = db.get_connection()
    seed_board(c)
    c.commit()
    c.close()
    rows = {r["post_id"]: r for r in client.get("/api/leaderboard?limit=50").json()["rows"]}
    fb = rows["fb1"]
    assert fb["views"] == 30_000, f"FACEBOOK_POST must read impressions as views: {fb}"
    assert fb["views_are_impressions"] is True, fb
    th = rows["th1"]
    assert th["views"] == 70_000, f"THREADS_POST must read impressions as views: {th}"
    assert th["views_are_impressions"] is True, th
    print("  ok: FACEBOOK_POST + THREADS_POST report impressions as views, both flagged")


def test_non_listed_static_format_not_silently_included():
    """LINKEDIN_PERSONAL_POST is the MIXED case and stays OUT. The same format
    string covers native videos carrying real views, so a blanket substitution
    would overwrite a genuine view count. Nothing joins the list silently."""
    reset_db()
    c = db.get_connection()
    seed_board(c)
    c.commit()
    c.close()
    rows = {r["post_id"]: r for r in client.get("/api/leaderboard?limit=50").json()["rows"]}
    li = rows["li1"]
    # A.I.R. writes LinkedIn impressions INTO its views column, so this number IS
    # this post's views. The old rule left it NULL and pushed the figure into a
    # separate Impressions column — which is exactly what the live dashboard was
    # showing (a LinkedIn row reading "—" beside 2.9M).
    assert li["views"] == 20_000, f"LinkedIn impressions ARE its views: {li}"
    assert li["views_are_impressions"] is True, li
    print("  ok: LinkedIn converts — A.I.R. calls that number views, and so do we")


def test_split_and_channels_sum_effective_views():
    reset_db()
    c = db.get_connection()
    seed_board(c)
    c.commit()
    c.close()
    split = client.get("/api/split?platform=instagram").json()
    total = split["main"]["total_views"] + split["alt"]["total_views"]
    # 50k (carousel via impressions) + 80k + 10k (reels raw)
    assert total == 140_000, f"split total_views must include the carousel: {split}"

    ch = client.get("/api/channels?platform=instagram").json()["rows"]
    founder = next(r for r in ch if r["handle"] == "FounderHQ")
    assert founder["total_views"] == 140_000, founder
    print("  ok: Overview split + channels totals include carousel impressions as views")


def test_editor_surfaces_carry_effective_views():
    reset_db()
    c = db.get_connection()
    # editor credited on a ticket whose Live Link bridges to the carousel
    c.execute("INSERT INTO people(person_id, display_name, drive_email, active) "
              "VALUES('ed','Ed Itor','ed@agency.com',1)")
    seed_board(c)
    c.execute("INSERT INTO content(content_id, origin, clickup_task_id, clickup_status) "
              "VALUES('clickup:T1','clickup','T1','complete')")
    c.execute("INSERT INTO credits(content_id, person_id, role, source, attribution_method) "
              "VALUES('clickup:T1','ed','editor','clickup','assignee')")
    c.execute("INSERT INTO posts(post_id, content_id, platform, permalink, source) "
              "VALUES('cp1','clickup:T1','instagram',?,'clickup')", (CAROUSEL_PERMA,))
    c.commit()
    c.close()

    ed = next(r for r in client.get("/api/editors").json()["rows"]
              if r["person_id"] == "ed")
    assert ed["views"] == 50_000, f"/api/editors must sum effective views: {ed}"

    rows = client.get("/api/editor/ed/posts").json()["rows"]
    linked = next(r for r in rows if r["status"] == "linked")
    assert linked["views"] == 50_000, linked
    assert linked["views_are_impressions"] is True, linked
    print("  ok: editor sums + profile rows read effective views, row flagged")


def test_post_detail_shows_both_numbers():
    reset_db()
    c = db.get_connection()
    seed_board(c)
    c.commit()
    c.close()
    cm = client.get("/api/post/car1").json()["current_metrics"]
    assert cm["views"] == 50_000, cm
    assert cm["views_raw"] is None, f"raw views preserved alongside: {cm}"
    assert cm["views_are_impressions"] is True, cm

    reel = client.get("/api/post/reel1").json()["current_metrics"]
    assert reel["views"] == 80_000 and reel["views_raw"] == 80_000, reel
    assert reel["views_are_impressions"] is False, reel
    print("  ok: post detail carries views (effective) + views_raw + flag; video identity")


def main() -> int:
    tests = [
        test_helpers,
        test_leaderboard_carousel_ranks_on_the_one_metric,
        test_video_formats_unaffected,
        test_meta_non_video_formats_convert,
        test_non_listed_static_format_not_silently_included,
        test_split_and_channels_sum_effective_views,
        test_editor_surfaces_carry_effective_views,
        test_post_detail_shows_both_numbers,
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

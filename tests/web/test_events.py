"""Tests for /api/events + /api/events/{task_id} (web/events.py) — the events
rollup over the parent_events registry.

Covers: the degrade-safe pre-migration read (never a 500), era filtering (live
default / archive / all), the clip funnel + by-origin split, BOTH metric match
paths (post_key Live-Link bridge; direct content_id), the shared-permalink
dedup (two clips, one Live Link -> the post counts ONCE at event grain), the
content_id-divergence guard on per-clip sums, coverage denominators, and the
zero-clip upcoming shape. Auth runs in the suite's unconfigured-open mode.
No network, no pytest:
    ./.venv/bin/python tests/web/test_events.py
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

os.environ["ATTRIBUTION_DB_PATH"] = str(Path(tempfile.mkdtemp(prefix="events_test_")) / "t.db")
os.environ["USAGE_DB_PATH"] = str(Path(tempfile.mkdtemp(prefix="usage_iso_")) / "usage.db")
for var in ("SESSION_SECRET", "GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_SECRET",
            "GOOGLE_REDIRECT_URI", "RAILWAY_ENVIRONMENT", "WRITE_ENABLED"):
    os.environ.pop(var, None)

from fastapi.testclient import TestClient  # noqa: E402

from db import db  # noqa: E402
from web.api import app  # noqa: E402
from web.events import clip_type  # noqa: E402

client = TestClient(app)

IG_A = "https://www.instagram.com/p/AAAAAAAAAAA/"          # bridge-matched
IG_A_VARIANT = "https://www.instagram.com/p/AAAAAAAAAAA/?img_index=1"  # same post
IG_B = "https://www.instagram.com/p/BBBBBBBBBBB/"          # published, no sprout post


def _seed():
    """Live event E1 with 4 clips, upcoming E2 (no clips), archive A1."""
    db.init_db()
    conn = db.get_connection()
    try:
        for t in ("post_metrics", "posts", "credits", "content", "parent_events"):
            conn.execute(f"DELETE FROM {t}")
        conn.executemany(
            "INSERT INTO parent_events (task_id, name, event_name, event_date, era, "
            "status, clickup_url, footage_link, footage_link_source, first_seen, last_seen) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            [
                ("E1", "2026-06-30 | Ed Mylett", "Ed Mylett", "2026-06-30", "live",
                 "complete", "https://app.clickup.com/t/E1",
                 "https://drive.google.com/drive/folders/1IjaenrlTskewqT0", "field",
                 "2026-07-01T00:00:00+00:00", "2026-07-07T00:00:00+00:00"),
                ("E2", "2026-08-15 | Future Summit", "Future Summit", "2026-08-15",
                 "live", "standby", None, None, None,
                 "2026-07-01T00:00:00+00:00", "2026-07-07T00:00:00+00:00"),
                ("A1", "2019-05-11 | Old Keynote", "Old Keynote", "2019-05-11",
                 "archive", "complete", None, None, None,
                 "2026-07-01T00:00:00+00:00", "2026-07-07T00:00:00+00:00"),
            ])
        # --- E1's clips ---------------------------------------------------- #
        # larry: title marker, standby, no posts
        conn.execute(
            "INSERT INTO content (content_id, title, pipeline, origin, clickup_task_id, "
            "top_level_parent, parent_event, clickup_status, created_by) "
            "VALUES ('clickup:L1', '[Larry Clip] Macro Patience', 'event', 'clickup', "
            "'L1', 'E1', '2026-06-30 | Ed Mylett', 'standby', 'minilab@founderprime.com')")
        # clickbot stub (typed pack), no posts
        conn.execute(
            "INSERT INTO content (content_id, title, pipeline, origin, clickup_task_id, "
            "top_level_parent, parent_event, clickup_status, created_by) "
            "VALUES ('clickup:B1', '[Podcast] Ed Mylett', 'event', 'clickup', "
            "'B1', 'E1', '2026-06-30 | Ed Mylett', 'in progress', 'clickbot@clickup.com')")
        # human platform clip H1 with CONTENT DIVERGENCE: the credit-style row
        # (clickup:H1) AND the drive-file row (drivefileH1) share clickup_task_id;
        # the published post hangs off the DRIVE row (the real-world shape).
        conn.execute(
            "INSERT INTO content (content_id, title, pipeline, origin, clickup_task_id, "
            "top_level_parent, parent_event, clickup_status, created_by) "
            "VALUES ('clickup:H1', '[IG Carousel] Patience pays', 'main', 'clickup', "
            "'H1', 'E1', '2026-06-30 | Ed Mylett', 'complete', 'nell@agency.com')")
        conn.execute(
            "INSERT INTO content (content_id, title, pipeline, origin, clickup_task_id, "
            "top_level_parent, parent_event, clickup_status, created_by) "
            "VALUES ('drivefileH1', '[IG Carousel] Patience pays', 'main', 'clickup', "
            "'H1', 'E1', '2026-06-30 | Ed Mylett', 'complete', 'nell@agency.com')")
        # second human clip H2, SAME Live Link as H1 (permalink variant) -> its
        # metrics must count ONCE at event grain. created_by NULL -> 'unknown'…
        # except its title has no [Larry] marker and created_by is NULL: origin
        # 'unknown' exercises the honest bucket.
        conn.execute(
            "INSERT INTO content (content_id, title, pipeline, origin, clickup_task_id, "
            "top_level_parent, parent_event, clickup_status) "
            "VALUES ('clickup:H2', '[IG Carousel] Patience pays (alt crop)', 'main', "
            "'clickup', 'H2', 'E1', '2026-06-30 | Ed Mylett', 'complete')")
        # ClickUp-side published posts
        conn.executemany(
            "INSERT INTO posts (post_id, content_id, platform, source, post_state, permalink, "
            "published_at) VALUES (?,?,?,?,?,?,?)",
            [
                ("instagram:cuH1", "drivefileH1", "instagram", "clickup", "published",
                 IG_A, "2026-07-01T10:00:00+00:00"),
                ("instagram:cuH2", "clickup:H2", "instagram", "clickup", "published",
                 IG_A_VARIANT, "2026-07-01T10:00:00+00:00"),
                ("instagram:cuB1", "clickup:B1", "instagram", "clickup", "published",
                 IG_B, "2026-07-02T10:00:00+00:00"),
            ])
        # Sprout side: ONE metric-bearing post for IG_A (bridge path). IG_B has no
        # sprout counterpart (published-but-unmatched). Plus a DIRECT-path post:
        # review-confirmed sprout row already pointing at L1's content.
        conn.executemany(
            "INSERT INTO posts (post_id, content_id, platform, handle, source, post_format, "
            "permalink, published_at) VALUES (?,?,?,?,?,?,?,?)",
            [
                ("instagram:igmed:1", None, "instagram", "founder pr-i-me", "sprout",
                 "INSTAGRAM_MEDIA", IG_A, "2026-07-01T10:00:00+00:00"),
                ("tiktok:sp2", "clickup:L1", "tiktok", "founderhq", "sprout",
                 "TIKTOK_VIDEO", "https://www.tiktok.com/@founderhq/video/123",
                 "2026-07-03T10:00:00+00:00"),
            ])
        conn.executemany(
            "INSERT INTO post_metrics (post_id, captured_at, source_system, impressions, views) "
            "VALUES (?,?,?,?,?)",
            [
                ("instagram:igmed:1", "2026-07-06T00:00:00+00:00", "sprout", 999910, None),
                ("tiktok:sp2", "2026-07-06T00:00:00+00:00", "sprout", None, 50000),
            ])
        conn.commit()
    finally:
        conn.close()


def test_degrade_safe_pre_migration():
    db.init_db()
    conn = db.get_connection()
    try:
        conn.execute("DROP TABLE IF EXISTS parent_events")
        conn.commit()
    finally:
        conn.close()
    r = client.get("/api/events")
    assert r.status_code == 200, r.text
    assert r.json() == {"ready": False, "events": [], "era": "live", "counts": {}}
    r = client.get("/api/events/whatever")
    assert r.status_code == 200 and r.json()["ready"] is False
    print("  ok: pre-migration reads degrade to ready:false (no 500)")


def test_index_live_default_and_era_filter():
    _seed()
    r = client.get("/api/events")
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["ready"] is True and d["era"] == "live"
    assert d["counts"] == {"live": 2, "archive": 1}
    names = [e["task_id"] for e in d["events"]]
    assert names == ["E2", "E1"], f"newest event_date first, live only: {names}"
    assert client.get("/api/events?era=archive").json()["events"][0]["task_id"] == "A1"
    assert len(client.get("/api/events?era=all").json()["events"]) == 3
    assert client.get("/api/events?era=bogus").status_code == 422
    print("  ok: era filter (live default | archive | all), newest-first")


def test_rollup_funnel_origins_metrics_and_dedup():
    _seed()
    ev = {e["task_id"]: e for e in client.get("/api/events").json()["events"]}
    e1 = ev["E1"]
    # funnel: 4 clip tickets (H1 counted once across its 2 content rows);
    # published = H1, H2, B1; with metrics = H1, H2 (bridge) + L1 (direct) = 3
    assert e1["clips"]["total"] == 4, e1["clips"]
    assert e1["clips"]["published"] == 3, e1["clips"]
    assert e1["clips"]["with_metrics"] == 3, e1["clips"]
    assert e1["clips"]["by_origin"] == {"larry": 1, "clickbot": 1, "human": 1, "unknown": 1}
    # posts: 3 clickup rows published; matched METRIC posts deduped: igmed:1 + sp2 = 2
    assert e1["posts"] == {"published": 3, "matched": 2}, e1["posts"]
    m = e1["metrics"]
    # THE dedup guard: H1 and H2 share IG_A -> 999,910 counts ONCE. Effective
    # views on the carousel = impressions (flagged) + 50,000 real tiktok views.
    assert m["impressions"] == 999910, m
    assert m["views"] == 999910 + 50000, m
    assert m["views_reported"] == 2 and m["impressions_reported"] == 1, m
    assert m["views_flagged_as_impressions"] == 1, m
    assert m["basis"] == "published & linked only"
    # footage passthrough
    assert e1["footage_link"].startswith("https://drive.google.com/drive/folders/")
    print("  ok: funnel/origins/coverage + shared-permalink dedup + effective views")


def test_zero_clip_upcoming_shape():
    _seed()
    e2 = {e["task_id"]: e for e in client.get("/api/events").json()["events"]}["E2"]
    assert e2["clips"]["total"] == 0 and e2["clips"]["published"] == 0
    assert e2["posts"] == {"published": 0, "matched": 0}
    assert e2["metrics"]["views"] is None, "no data is NULL, never a fabricated 0"
    assert e2["metrics"]["impressions"] is None
    assert e2["status"] == "standby"
    print("  ok: clip-less upcoming events roll up as zeros with NULL metrics")


def test_detail_clips_and_per_clip_metrics():
    _seed()
    r = client.get("/api/events/E1")
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["ready"] is True and d["event"]["task_id"] == "E1"
    clips = {c["task_id"]: c for c in d["clips"]}
    assert set(clips) == {"L1", "B1", "H1", "H2"}, set(clips)
    # types from the bracket prefix
    assert clips["L1"]["type"] == "Larry Clip" and clips["B1"]["type"] == "Podcast"
    assert clips["L1"]["origin"] == "larry" and clips["B1"]["origin"] == "clickbot"
    assert clips["H1"]["origin"] == "human" and clips["H2"]["origin"] == "unknown"
    # H1: ONE matched post (999,910 once — the divergence guard: its 2 content
    # rows must not double the sum); H2 shares the same real post; B1 published
    # but unmatched; L1 direct-matched with real views.
    assert clips["H1"]["posts_published"] == 1 and clips["H1"]["posts_matched"] == 1
    assert clips["H1"]["views"] == 999910, clips["H1"]
    assert clips["H2"]["views"] == 999910
    assert clips["B1"]["posts_published"] == 1 and clips["B1"]["posts_matched"] == 0
    assert clips["B1"]["views"] is None and clips["B1"]["views_reported"] == 0
    assert clips["L1"]["posts_published"] == 0 and clips["L1"]["posts_matched"] == 1
    assert clips["L1"]["views"] == 50000
    assert clips["H1"]["platforms"] == ["instagram"] and clips["L1"]["platforms"] == []
    # event totals still deduped even though H1+H2 each show the shared post
    assert d["event"]["metrics"]["views"] == 999910 + 50000
    # 404 on unknown id; archive detail works
    assert client.get("/api/events/NOPE").status_code == 404
    assert client.get("/api/events/A1").json()["event"]["era"] == "archive"
    print("  ok: per-clip list (types/origins/platforms) + divergence-guarded sums")


def test_facebook_shared_story_counts_once():
    # The London Summit lesson, FB edition (the fb: spine's dedup gate): two clip
    # tickets whose Live Links are DIFFERENT URL forms of ONE Facebook post (page
    # segments from different id namespaces) bridge to the SAME metric-bearing Sprout
    # post — its numbers count ONCE at event grain, while each clip still shows them.
    _seed()
    conn = db.get_connection()
    try:
        sid = "1899999999999002"
        for task in ("F1", "F2"):
            conn.execute(
                "INSERT INTO content (content_id, title, pipeline, origin, clickup_task_id, "
                "top_level_parent, parent_event, clickup_status, created_by) "
                "VALUES (?, ?, 'main', 'clickup', ?, 'E1', '2026-06-30 | Ed Mylett', "
                "'complete', 'nell@agency.com')",
                (f"clickup:{task}", f"[FB Clip] {task}", task))
        conn.executemany(
            "INSERT INTO posts (post_id, content_id, platform, source, post_state, permalink, "
            "published_at) VALUES (?,?,?,?,?,?,?)",
            [
                ("facebook:cuF1", "clickup:F1", "facebook", "clickup", "published",
                 f"https://www.facebook.com/founder/posts/{sid}", "2026-07-01T10:00:00+00:00"),
                ("facebook:cuF2", "clickup:F2", "facebook", "clickup", "published",
                 f"https://www.facebook.com/179999999999999022/posts/{sid}",
                 "2026-07-01T10:00:00+00:00"),
            ])
        # ONE Sprout post, a THIRD page segment (permalink-space id) — all three URL
        # forms must reduce to fb:p:<sid>.
        conn.execute(
            "INSERT INTO posts (post_id, content_id, platform, handle, source, post_format, "
            "permalink, published_at) VALUES (?,?,?,?,?,?,?,?)",
            ("facebook:spF", None, "facebook", "Founder Prime", "sprout", "FACEBOOK_REEL",
             f"https://www.facebook.com/649999999999006/posts/{sid}",
             "2026-07-01T10:00:00+00:00"))
        conn.execute(
            "INSERT INTO post_metrics (post_id, captured_at, source_system, impressions, views) "
            "VALUES (?,?,?,?,?)",
            ("facebook:spF", "2026-07-06T00:00:00+00:00", "sprout", 777777, 777777))
        conn.commit()
    finally:
        conn.close()
    e1 = {e["task_id"]: e for e in client.get("/api/events").json()["events"]}["E1"]
    # event grain: the FB post's 777,777 joins ONCE on top of the seeded 999,910 + 50,000
    assert e1["metrics"]["views"] == 999910 + 50000 + 777777, e1["metrics"]
    assert e1["metrics"]["impressions"] == 999910 + 777777, e1["metrics"]
    assert e1["posts"]["matched"] == 3, e1["posts"]   # igmed:1 + sp2 + spF (deduped)
    # per-clip grain: F1 and F2 EACH show the shared FB post's numbers
    d = client.get("/api/events/E1").json()
    clips = {c["task_id"]: c for c in d["clips"]}
    assert clips["F1"]["views"] == 777777 and clips["F2"]["views"] == 777777, clips
    assert d["event"]["metrics"]["views"] == 999910 + 50000 + 777777, "event total stays deduped"
    print("  ok: FB shared story (3 URL forms, 3 page namespaces) counts ONCE at event grain")


def test_clip_type_parser():
    assert clip_type("[Larry Clip] hook") == "Larry Clip"
    assert clip_type("  [IG Carousel] x") == "IG Carousel"
    assert clip_type("no bracket") is None
    assert clip_type("[]") is None and clip_type(None) is None
    print("  ok: clip_type bracket parser")


def test_by_status_counts():
    _seed()
    ev = {e["task_id"]: e for e in client.get("/api/events").json()["events"]}
    # E1's clip tickets: L1 standby, B1 in progress, H1 + H2 complete.
    assert ev["E1"]["clips"]["by_status"] == {
        "standby": 1, "in progress": 1, "complete": 2}, ev["E1"]["clips"]
    assert ev["E2"]["clips"]["by_status"] == {}
    # detail carries the same counts
    d = client.get("/api/events/E1").json()
    assert d["event"]["clips"]["by_status"] == {"standby": 1, "in progress": 1, "complete": 2}
    print("  ok: by_status clip counts (index + detail)")


def test_efficiency_null_honest():
    _seed()
    # E3: one PUBLISHED clip, but no metric-bearing post matched -> views is
    # None -> efficiency must be None (a dash), never a fabricated 0.
    conn = db.get_connection()
    try:
        conn.execute(
            "INSERT INTO parent_events (task_id, name, event_name, event_date, era, "
            "status, first_seen, last_seen) VALUES ('E3', '2026-07-15 | Pub No Metrics', "
            "'Pub No Metrics', '2026-07-15', 'live', 'complete', "
            "'2026-07-08T00:00:00+00:00', '2026-07-08T00:00:00+00:00')")
        conn.execute(
            "INSERT INTO content (content_id, title, pipeline, origin, clickup_task_id, "
            "top_level_parent, parent_event, clickup_status, created_by) "
            "VALUES ('clickup:P1', '[YT] unmatched', 'main', 'clickup', 'P1', 'E3', "
            "'2026-07-15 | Pub No Metrics', 'complete', 'someone@agency.com')")
        conn.execute(
            "INSERT INTO posts (post_id, content_id, platform, source, post_state, "
            "permalink, published_at) VALUES ('youtube:cuP1', 'clickup:P1', 'youtube', "
            "'clickup', 'published', 'https://youtu.be/XXXX', '2026-07-16T10:00:00+00:00')")
        conn.commit()
    finally:
        conn.close()
    ev = {e["task_id"]: e for e in client.get("/api/events").json()["events"]}
    # E1's numerator counts only the PUBLISHED clips' views: the shared 999,910
    # carousel post. L1's 50,000 direct-path views (unpublished clip) stay in
    # the event total but OUT of the per-published-clip ratio — the denominator
    # must describe the population that earned the numerator.
    assert ev["E1"]["metrics"]["views_per_published_clip"] == round(999910 / 3)
    assert ev["E1"]["metrics"]["views"] == 999910 + 50000, "event total unchanged"
    b = ev["E1"]["metrics"]["views_per_published_clip_basis"]
    assert b == {"views": 999910, "views_reported": 1, "posts_matched": 1,
                 "published_clips": 3}, b
    # E2: nothing published -> None. E3: published but unmatched -> None, NOT 0.
    assert ev["E2"]["metrics"]["views_per_published_clip"] is None
    assert ev["E3"]["clips"]["published"] == 1
    assert ev["E3"]["metrics"]["views"] is None
    assert ev["E3"]["metrics"]["views_per_published_clip"] is None
    print("  ok: views_per_published_clip (published-clips-only numerator + NULL-honesty)")


def test_sort_params_and_null_last():
    _seed()
    # views desc: E1 (has views) first; E2 (NULL) last. asc: NULLs STILL last.
    ids = [e["task_id"] for e in client.get("/api/events?sort=views").json()["events"]]
    assert ids == ["E1", "E2"], ids
    ids = [e["task_id"] for e in client.get("/api/events?sort=views&dir=asc").json()["events"]]
    assert ids == ["E1", "E2"], f"NULL metrics sort last in BOTH directions: {ids}"
    # funnel asc: E2 (0 clips) before E1 (4 clips)
    ids = [e["task_id"] for e in client.get("/api/events?sort=funnel&dir=asc").json()["events"]]
    assert ids == ["E2", "E1"], ids
    # default order unchanged (newest event_date first)
    ids = [e["task_id"] for e in client.get("/api/events").json()["events"]]
    assert ids == ["E2", "E1"], ids
    assert client.get("/api/events?sort=bogus").status_code == 422
    assert client.get("/api/events?sort=views&dir=sideways").status_code == 422
    print("  ok: sort/dir params, NULLs-last, 422 on bad values")


def test_sort_events_deterministic_tiebreaks():
    from web.events import sort_events

    def ev(task_id, date_, name, views=None, total=0):
        return {"task_id": task_id, "event_date": date_, "name": name,
                "clips": {"total": total, "published": 0, "with_metrics": 0,
                          "by_origin": {"human": 0, "larry": 0, "clickbot": 0, "unknown": 0}},
                "metrics": {"views": views, "impressions": None,
                            "views_per_published_clip": None}}

    # Equal views -> later event_date first; equal date -> name ASC; equal
    # name -> task_id ASC. NULL views last regardless of direction.
    evs = [ev("b", "2026-01-01", "same", views=10),
           ev("a", "2026-01-01", "same", views=10),
           ev("c", "2026-02-01", "same", views=10),
           ev("n", "2026-03-01", "zzz", views=None)]
    got = [e["task_id"] for e in sort_events(list(evs), "views", "desc")]
    assert got == ["c", "a", "b", "n"], got
    got = [e["task_id"] for e in sort_events(list(evs), "views", "asc")]
    assert got == ["c", "a", "b", "n"], f"ties + NULL-last identical under asc: {got}"
    # date sort: asc = oldest first (NULL views row participates — date never NULL)
    got = [e["task_id"] for e in sort_events(list(evs), "date", "asc")]
    assert got == ["a", "b", "c", "n"], got
    # funnel: clip totals order; tie falls back to event_date DESC
    evs2 = [ev("x", "2026-01-01", "x", total=2), ev("y", "2026-05-01", "y", total=1),
            ev("z", "2026-04-01", "z", total=2)]
    got = [e["task_id"] for e in sort_events(evs2, "funnel", "desc")]
    assert got == ["z", "x", "y"], got
    # a NULL event_date rides the NULLs-last partition on the DATE sort too —
    # unknown dates never lead the list under asc
    evs3 = [ev("d1", "2026-01-01", "a", views=1), ev("dn", None, "b", views=2)]
    assert [e["task_id"] for e in sort_events(list(evs3), "date", "asc")] == ["d1", "dn"]
    assert [e["task_id"] for e in sort_events(list(evs3), "date", "desc")] == ["d1", "dn"]
    print("  ok: sort_events deterministic tie-breaks (date DESC, name, task_id, NULL date last)")


def main() -> int:
    tests = [
        test_degrade_safe_pre_migration,
        test_index_live_default_and_era_filter,
        test_rollup_funnel_origins_metrics_and_dedup,
        test_zero_clip_upcoming_shape,
        test_detail_clips_and_per_clip_metrics,
        test_facebook_shared_story_counts_once,
        test_clip_type_parser,
        test_by_status_counts,
        test_efficiency_null_honest,
        test_sort_params_and_null_last,
        test_sort_events_deterministic_tiebreaks,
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

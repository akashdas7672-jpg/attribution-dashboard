"""Tests for ingest/air_insights.py — the A.I.R. feature store (Path A, part 2).

No network, no pytest. Run directly:
    ./.venv/bin/python tests/ingest/test_air_insights.py

The Postgres fetchers are monkeypatched at run()-level granularity by stubbing
_pg_conn/_fetch_* — no psycopg2 anywhere. Covers: the no-op without the DSN, the id
resolution tiers (native exact, fb:p:/fb:v: derivations, tt:/yt: numeric prefixes,
post_url fallback via the url map), unmapped rows counted-not-guessed, snapshot
idempotency, and the sprout-only scope of the our-side index.
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

_TMP = tempfile.mkdtemp(prefix="air_insights_test_")
os.environ["ATTRIBUTION_DB_PATH"] = str(Path(_TMP) / "test.db")
os.environ.pop("AIR_DATABASE_URL", None)

from db import db  # noqa: E402
from ingest import air_insights  # noqa: E402


def reset_db():
    path = Path(os.environ["ATTRIBUTION_DB_PATH"])
    for suffix in ("", "-wal", "-shm"):
        p = Path(str(path) + suffix)
        if p.exists():
            p.unlink()
    db.init_db()


def seed_posts():
    c = db.get_connection()
    rows = [
        # FB /posts/ shape: native {page}_{story}
        ("facebook:s1", "facebook", "109999999999016_1899999999999002",
         "https://www.facebook.com/649999999999006/posts/1899999999999002"),
        # FB reel: URL carries the VIDEO id, native carries the STORY id
        ("facebook:s2", "facebook", "1529841537760207_144516691564041042",
         "https://www.facebook.com/reel/3799999999999014/"),
        ("tiktok:s3", "tiktok", "7599999999999999004",
         "https://www.tiktok.com/@founderhq/video/7599999999999999004?utm_campaign=tj8j_oooy"),
        ("threads:s4", "threads", None,
         "https://www.threads.com/@founderhq/post/DFakeFak047"),
        ("youtube:s5", "youtube", "QFakeFak050",
         "https://www.youtube.com/watch?v=QFakeFak050"),
    ]
    for pid, plat, native, url in rows:
        c.execute("INSERT INTO posts(post_id, platform, source, native_post_id, permalink) "
                  "VALUES(?,?, 'sprout', ?, ?)", (pid, plat, native, url))
    # a CLICKUP row sharing s1's permalink — must never appear in the feature tables
    c.execute("INSERT INTO posts(post_id, platform, source, permalink) "
              "VALUES('facebook:mirror','facebook','clickup',"
              "'https://www.facebook.com/649999999999006/posts/1899999999999002')")
    c.commit()
    c.close()


class _StubCursor:
    description = [("platform",), ("post_id",), ("estimated_minutes_watched",),
                   ("for_you",), ("follow",), ("hashtag",), ("profile",),
                   ("sound",), ("other",)]

    def execute(self, *a, **k):
        pass

    def fetchall(self):
        return []


def _stub_fetchers(*, url_map=None, daily=None, traffic=None, perf=None):
    """Patch every AIR read; returns the originals for restore."""
    orig = (air_insights._pg_conn, air_insights._fetch_url_map, air_insights._fetch_daily,
            air_insights._fetch_traffic, air_insights._fetch_sprout_perf)

    class _StubPg:
        def cursor(self):
            return _StubCursor()

        def close(self):
            pass

    air_insights._pg_conn = lambda dsn: _StubPg()
    air_insights._fetch_url_map = lambda cur: (url_map or {})
    air_insights._fetch_daily = lambda cur, table, since: (daily or {}).get(table, [])
    air_insights._fetch_traffic = lambda cur, since: (traffic or [])
    air_insights._fetch_sprout_perf = lambda cur: (perf or [])
    return orig


def _restore(orig):
    (air_insights._pg_conn, air_insights._fetch_url_map, air_insights._fetch_daily,
     air_insights._fetch_traffic, air_insights._fetch_sprout_perf) = orig


def run_with(**stubs):
    orig = _stub_fetchers(**stubs)
    os.environ["AIR_DATABASE_URL"] = "postgres://stub"
    try:
        return air_insights.run()
    finally:
        _restore(orig)
        os.environ.pop("AIR_DATABASE_URL", None)


def q(sql):
    c = db.get_connection()
    try:
        return [tuple(r) for r in c.execute(sql).fetchall()]
    finally:
        c.close()


def test_noop_without_dsn():
    reset_db()
    seed_posts()
    os.environ.pop("AIR_DATABASE_URL", None)
    assert air_insights.run() == 0
    assert q("SELECT * FROM post_daily_views") == []
    print("  ok: missing AIR_DATABASE_URL -> clean no-op")


def test_daily_views_resolution_tiers():
    reset_db()
    seed_posts()
    daily = {
        # underscore id, no URL needed (fb:p: suffix derivation across page namespaces)
        "fb_post_daily_views": [
            ("539999999999020_1899999999999002", "2026-07-01", 100),
            # bare reel/video id -> fb:v: via OUR reel permalink
            ("3799999999999014", "2026-07-01", 200),
            # unknown post -> unmapped, never guessed
            ("999888777", "2026-07-01", 300),
        ],
        # numeric tiktok id via the tt: prefix tier
        "tt_post_daily_views": [("7599999999999999004", "2026-07-02", 400)],
        # threads id resolvable ONLY through AIR's own url map -> th:<code>
        "th_post_daily_views": [("18055000000000001", "2026-07-02", 500)],
    }
    url_map = {("threads", "18055000000000001"):
               "https://www.threads.net/@founderhq/post/DFakeFak047"}
    assert run_with(daily=daily, url_map=url_map) == 0
    rows = dict((r[0], r) for r in q(
        "SELECT post_id, metric_date, views FROM post_daily_views"))
    assert rows["facebook:s1"] == ("facebook:s1", "2026-07-01", 100), rows
    assert rows["facebook:s2"] == ("facebook:s2", "2026-07-01", 200), rows
    assert rows["tiktok:s3"] == ("tiktok:s3", "2026-07-02", 400), rows
    assert rows["threads:s4"] == ("threads:s4", "2026-07-02", 500), rows
    assert len(rows) == 4, f"unmapped AIR ids must not land: {rows}"
    assert "facebook:mirror" not in rows
    print("  ok: all four resolution tiers land; unmapped rows are skipped")


def test_traffic_and_perf_families():
    reset_db()
    seed_posts()
    traffic = [("QFakeFak050", "2026-07-01", "SHORTS", 1000),
               ("QFakeFak050", "2026-07-01", "YT_SEARCH", 50),
               ("nope12345678", "2026-07-01", "SHORTS", 7)]
    perf = [
        {"platform": "tt", "post_id": "7599999999999999004",
         "estimated_minutes_watched": 0,
         "for_you": 900, "follow": 50, "hashtag": 10, "profile": 5, "sound": 1, "other": 0},
        {"platform": "yt", "post_id": "QFakeFak050",
         "estimated_minutes_watched": 1234.5,
         "for_you": 0, "follow": 0, "hashtag": 0, "profile": 0, "sound": 0, "other": 0},
    ]
    assert run_with(traffic=traffic, perf=perf) == 0
    t = q("SELECT post_id, source_label, views FROM post_traffic_sources ORDER BY source_label")
    assert t == [("youtube:s5", "SHORTS", 1000), ("youtube:s5", "YT_SEARCH", 50)], t
    i = q("SELECT post_id, source_label, impressions FROM post_impression_sources "
          "WHERE impressions > 0 ORDER BY impressions DESC")
    assert i[0] == ("tiktok:s3", "for_you", 900), i
    w = q("SELECT post_id, minutes_watched FROM post_watch_time")
    assert w == [("youtube:s5", 1234.5)], w
    print("  ok: YT traffic sources, TT impression mix, YT watch time all land keyed to ours")


def test_per_platform_incremental_watermarks():
    # One AIR platform lagging >3 days must keep ITS OWN floor — a single global
    # MAX would let the freshest platform mask the laggard's gap forever.
    reset_db()
    seed_posts()
    run_with(daily={
        "fb_post_daily_views": [("539999999999020_1899999999999002", "2026-07-08", 1)],
        "tt_post_daily_views": [("7599999999999999004", "2026-07-01", 2)],
    })
    seen = {}
    orig = _stub_fetchers()
    air_insights._fetch_daily = lambda cur, table, since: (seen.setdefault(table, since), [])[1]
    os.environ["AIR_DATABASE_URL"] = "postgres://stub"
    try:
        air_insights.run()
    finally:
        _restore(orig)
        os.environ.pop("AIR_DATABASE_URL", None)
    assert seen["fb_post_daily_views"] == "2026-07-05", seen
    assert seen["tt_post_daily_views"] == "2026-06-28", seen
    assert seen["ig_post_daily_views"] is None and seen["th_post_daily_views"] is None, seen
    print("  ok: per-platform watermarks — a lagging platform keeps its own floor")


def test_snapshot_idempotent_rerun():
    reset_db()
    seed_posts()
    daily = {"fb_post_daily_views": [("539999999999020_1899999999999002", "2026-07-01", 100)]}
    run_with(daily=daily)
    daily2 = {"fb_post_daily_views": [("539999999999020_1899999999999002", "2026-07-01", 150)]}
    run_with(daily=daily2)
    rows = q("SELECT post_id, metric_date, views FROM post_daily_views")
    assert rows == [("facebook:s1", "2026-07-01", 150)], f"re-run must upsert in place: {rows}"
    print("  ok: same-day re-run upserts, never duplicates")


def _seed_typed_posts():
    """Posts across platform x format, so metric_kind can be asserted per branch."""
    c = db.get_connection()
    rows = [
        ("facebook:v", "facebook", "FACEBOOK_REEL", "111_222", "https://fb.com/reel/222/"),
        ("facebook:p", "facebook", "FACEBOOK_POST", "333_444", "https://fb.com/674/posts/444"),
        ("instagram:v", "instagram", "INSTAGRAM_REEL", "17900000000000001", "https://instagram.com/reel/AAA/"),
        ("instagram:p", "instagram", "INSTAGRAM_MEDIA", "17900000000000002", "https://instagram.com/p/BBB/"),
        ("tiktok:x", "tiktok", "TIKTOK_VIDEO", "7412345678900000001", "https://tiktok.com/@g/video/7412345678900000001"),
        ("threads:x", "threads", "THREADS_POST", "18055000000000009", "https://threads.com/@g/post/CCC"),
    ]
    for pid, plat, fmt, native, url in rows:
        c.execute("INSERT INTO posts(post_id, platform, source, post_format, native_post_id, permalink) "
                  "VALUES(?,?, 'sprout', ?, ?, ?)", (pid, plat, fmt, native, url))
    c.commit()
    c.close()


def test_metric_kind_honesty_labels():
    """The daily value is labelled by what it actually IS (air_meta's measured
    verdicts), and source_system is the A.I.R. feed — never 'meta' for TikTok."""
    reset_db()
    _seed_typed_posts()
    daily = {
        "fb_post_daily_views": [("111_222", "2026-07-01", 10), ("333_444", "2026-07-01", 20)],
        "ig_post_daily_views": [("17900000000000001", "2026-07-01", 30),
                                ("17900000000000002", "2026-07-01", 40)],
        "tt_post_daily_views": [("7412345678900000001", "2026-07-01", 50)],
        "th_post_daily_views": [("18055000000000009", "2026-07-01", 60)],
    }
    assert run_with(daily=daily) == 0
    got = dict((r[0], (r[1], r[2])) for r in q(
        "SELECT post_id, source_system, metric_kind FROM post_daily_views"))
    # every row's source is the feed, never the platform's parent company
    assert all(v[0] == "air" for v in got.values()), got
    assert got["facebook:v"][1] == "plays", got        # FB video = total plays (1.70x)
    assert got["facebook:p"][1] == "impressions", got  # FB non-video ≈ impressions
    assert got["instagram:v"][1] == "views", got       # IG video = measured-equivalent views
    assert got["instagram:p"][1] == "impressions", got # IG static ≈ impressions
    assert got["tiktok:x"][1] == "views", got          # native TikTok views (NOT 'meta' source)
    assert got["threads:x"][1] == "views", got         # native Threads views
    print("  ok: metric_kind labels views/impressions/plays per platform+format; source='air'")


def test_relabel_existing_rows():
    """Rows written before the honesty pass (source='meta', metric_kind NULL) are
    healed idempotently on the next run — no re-fetch of their dates required."""
    reset_db()
    _seed_typed_posts()
    c = db.get_connection()
    # simulate the OLD ingest: hardcoded 'meta', no metric_kind, on an old date the
    # incremental floor will NOT re-read.
    for pid in ("facebook:v", "tiktok:x"):
        c.execute("INSERT INTO post_daily_views(post_id, metric_date, views, source_system) "
                  "VALUES(?, '2026-01-01', 5, 'meta')", (pid,))
    c.commit(); c.close()
    # a run touching only a RECENT date must still relabel the old rows
    assert run_with(daily={"th_post_daily_views": [("18055000000000009", "2026-07-09", 9)]}) == 0
    old = dict((r[0], (r[1], r[2])) for r in q(
        "SELECT post_id, source_system, metric_kind FROM post_daily_views WHERE metric_date='2026-01-01'"))
    assert old["facebook:v"] == ("air", "plays"), old
    assert old["tiktok:x"] == ("air", "views"), old
    # and it's a no-op the second time (nothing left to relabel)
    assert run_with(daily={}) == 0
    assert q("SELECT COUNT(*) FROM post_daily_views WHERE source_system <> 'air' OR metric_kind IS NULL") == [(0,)]
    print("  ok: pre-honesty rows relabelled source->air + metric_kind, idempotently")


def main() -> int:
    tests = [
        test_noop_without_dsn,
        test_daily_views_resolution_tiers,
        test_traffic_and_perf_families,
        test_per_platform_incremental_watermarks,
        test_snapshot_idempotent_rerun,
        test_metric_kind_honesty_labels,
        test_relabel_existing_rows,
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

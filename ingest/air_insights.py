"""A.I.R. feature store (Path A, part 2) — the honest driver-modelling feature
candidates from the 2026-07-09 AIR recon, read over `AIR_DATABASE_URL` (read-only)
into local feature tables keyed by OUR post_id:

  * {fb,ig,tt,th}_post_daily_views  -> post_daily_views      (daily view trajectories)
  * post_traffic_sources (YT-only)  -> post_traffic_sources  (SHORTS / SEARCH / ...)
  * sprout_post_performance         -> post_impression_sources (TikTok impression mix)
                                    -> post_watch_time         (YouTube minutes watched)

Id normalization mirrors ingest/air_meta.py: exact native id, then the platform key
(fb:p:/fb:v: via the underscore-suffix and bare-video-id derivations, tt:/yt: by
prefixing the numeric id, anything else via A.I.R.'s own post_url reduced through
web.api.post_key), scoped to OUR sprout-source posts only. Unmapped A.I.R. rows are
counted and reported, never guessed.

Traps deliberately skipped (recon-verified): page_daily_metrics.followers_count is
all-zeros on every platform; A.I.R.'s X/LinkedIn post rows are 100% Sprout mirrors
(zero independent signal) — X/LI are never read; Sprout stays the source of truth for
everything our own Sprout ingest already captures.

HONESTY of post_daily_views (2026-07-10): this is a PER-DAY FLOW (delta) feed, and it
does NOT inherit ingest/air_meta.py's measured-equivalence guard — so the raw daily
`views` value means different things per platform. Rather than DROP the untrusted FB
data (which would gut a delta feed of real signal), each row carries a `metric_kind`
label (see `_metric_kind`): 'views' only for IG-video / TikTok / Threads; FB is
'plays' (video) or 'impressions' (non-video); IG non-video is 'impressions'. Any
cross-platform "views" comparison must filter metric_kind='views'. `source_system` is
'air' (the feed we read), never the platform's parent company — the old hardcoded
'meta' literal was wrong for TikTok and conflated feed-with-origin; existing rows are
relabelled idempotently on run (`_relabel_existing`).

Safe no-op (returns 0) when `AIR_DATABASE_URL` is unset. Incremental: daily tables
re-read from 3 days before the local max date (late-arriving corrections), snapshots
land under today's UTC-midnight captured_at (the sprout.py convention).
"""
from __future__ import annotations

import os
import sys
from datetime import date, datetime, timedelta, timezone
from typing import Optional

from db import db

# AIR daily-view tables and the platform each one carries (AIR codes X/LI have no
# post-level daily tables; YT is channel-level only — none of those are read).
_DAILY_TABLES = {
    "fb_post_daily_views": "facebook",
    "ig_post_daily_views": "instagram",
    "tt_post_daily_views": "tiktok",
    "th_post_daily_views": "threads",
}
_IMPRESSION_SOURCES = ("for_you", "follow", "hashtag", "profile", "sound", "other")
_PLAT_CODES = {"fb": "facebook", "ig": "instagram", "tt": "tiktok", "th": "threads",
               "yt": "youtube", "facebook": "facebook", "instagram": "instagram",
               "tiktok": "tiktok", "threads": "threads", "youtube": "youtube"}
_KEY_PREFIX = {"tiktok": "tt", "youtube": "yt"}  # numeric-id platforms; fb handled per-space


def _is_video_fmt(post_format: Optional[str]) -> bool:
    """REEL/VIDEO in the post_format — the exact test ingest/air_meta.py uses to
    decide is_video, so post_daily_views' honesty label matches the spine's guard."""
    fmt = (post_format or "").upper()
    return "REEL" in fmt or "VIDEO" in fmt


def _metric_kind(platform: str, is_video: bool) -> Optional[str]:
    """What A.I.R.'s daily `views` value actually IS, per air_meta's measured
    verdicts (2026-07-09). This feed does NOT inherit the air_meta guard, so the
    honesty lives here as a per-row LABEL rather than by dropping the FB data:
      * FB video       -> 'plays'       (1.70x Sprout views — total plays, not 3s)
      * FB non-video   -> 'impressions' (0.994 vs Sprout impressions)
      * IG video       -> 'views'       (0.94, measured equivalent)
      * IG non-video   -> 'impressions' (a static post's "views" ≈ impressions)
      * TikTok/Threads -> 'views'       (native platform view counts)
    Only metric_kind='views' rows are Sprout-comparable views. None = unknown
    platform (left unlabelled rather than guessed)."""
    if platform == "facebook":
        return "plays" if is_video else "impressions"
    if platform == "instagram":
        return "views" if is_video else "impressions"
    if platform in ("tiktok", "threads"):
        return "views"
    return None


def _video_index(conn) -> dict:
    """post_id -> is_video, from posts.post_format (one query, reused per daily row)."""
    return {r["post_id"]: _is_video_fmt(r["post_format"])
            for r in conn.execute("SELECT post_id, post_format FROM posts")}


def _relabel_existing(conn, video_idx: dict) -> dict:
    """Idempotent one-time relabel of rows written before this honesty pass existed:
    source_system 'meta' (the old hardcoded literal) -> 'air' (the true feed), and
    metric_kind for any row still NULL (from the joined post's platform + format).
    A no-op once everything is labelled — every later sync matches zero rows."""
    relabelled_src = conn.execute(
        "UPDATE post_daily_views SET source_system = 'air' WHERE source_system <> 'air'"
    ).rowcount
    # DISTINCT post — metric_kind is constant across a post's dates, so one UPDATE
    # per post relabels all its rows.
    posts = conn.execute(
        "SELECT DISTINCT d.post_id AS post_id, lower(p.platform) AS platform, p.post_format "
        "FROM post_daily_views d JOIN posts p ON p.post_id = d.post_id "
        "WHERE d.metric_kind IS NULL"
    ).fetchall()
    kind_backfilled = 0
    for r in posts:
        kind = _metric_kind(r["platform"], _is_video_fmt(r["post_format"]))
        if kind is None:
            continue
        conn.execute(
            "UPDATE post_daily_views SET metric_kind = ? "
            "WHERE post_id = ? AND metric_kind IS NULL",
            (kind, r["post_id"]))
        kind_backfilled += 1
    return {"source_relabelled": relabelled_src, "kind_backfilled": kind_backfilled}


def _captured_at_utc_midnight() -> str:
    now = datetime.now(timezone.utc)
    return now.replace(hour=0, minute=0, second=0, microsecond=0).isoformat(timespec="seconds")


# --------------------------------------------------------------------------- #
# A.I.R. reads (each one patchable in tests; all read-only)
# --------------------------------------------------------------------------- #
def _pg_conn(dsn: str):
    import psycopg2  # local import: only needed on this optional path

    conn = psycopg2.connect(dsn, connect_timeout=15)
    conn.set_session(readonly=True, autocommit=True)
    return conn


def _fetch_url_map(cur) -> dict:
    """(platform, air_post_id) -> post_url, from post_performance (the id->url map —
    source doesn't matter here, it's identity data, not metrics)."""
    cur.execute(
        """
        SELECT lower(platform) AS platform, post_id, post_url
        FROM post_performance
        WHERE lower(platform) IN ('fb', 'ig', 'tt', 'th', 'yt')
          AND post_id IS NOT NULL AND post_url IS NOT NULL
        """
    )
    out = {}
    for plat_code, pid, url in cur.fetchall():
        plat = _PLAT_CODES.get(plat_code)
        if plat:
            out.setdefault((plat, str(pid)), url)
    return out


def _fetch_daily(cur, table: str, since: str | None) -> list[tuple]:
    """(post_id, metric_date, views) rows from one AIR daily table."""
    q = f"SELECT post_id, metric_date, views FROM {table}"
    if since:
        q += " WHERE metric_date >= %s"
        cur.execute(q, (since,))
    else:
        cur.execute(q)
    return cur.fetchall()


def _fetch_traffic(cur, since: str | None) -> list[tuple]:
    """(post_id, metric_date, source_label, views) — YT-only in AIR."""
    q = ("SELECT post_id, metric_date, source_label, views FROM post_traffic_sources "
         "WHERE lower(platform) IN ('yt', 'youtube')")
    if since:
        q += " AND metric_date >= %s"
        cur.execute(q, (since,))
    else:
        cur.execute(q)
    return cur.fetchall()


def _fetch_sprout_perf(cur) -> list[dict]:
    """TikTok impression sources + YouTube watch time from AIR's sprout_post_performance
    (lifetime snapshot per post). Only the two column families our own Sprout ingest
    does NOT capture — everything else there mirrors data we already hold."""
    cur.execute(
        """
        SELECT lower(platform) AS platform, post_id,
               estimated_minutes_watched,
               impression_source_for_you  AS for_you,
               impression_source_follow   AS follow,
               impression_source_hashtag  AS hashtag,
               impression_source_profile  AS profile,
               impression_source_sound    AS sound,
               impression_source_other    AS other
        FROM sprout_post_performance
        WHERE lower(platform) IN ('tt', 'yt', 'tiktok', 'youtube')
          AND post_id IS NOT NULL
        """
    )
    cols = [d[0] for d in cur.description]
    return [dict(zip(cols, r)) for r in cur.fetchall()]


# --------------------------------------------------------------------------- #
# Id resolution — OUR sprout posts indexed by native id and post_key
# --------------------------------------------------------------------------- #
def _our_index(conn) -> dict:
    from web.api import post_key  # noqa: PLC0415 — single source of truth for the key

    idx: dict = {}
    rows = conn.execute(
        "SELECT post_id, lower(platform) AS platform, native_post_id, permalink "
        "FROM posts WHERE source = 'sprout' "
        "AND lower(platform) IN ('facebook', 'instagram', 'tiktok', 'threads', 'youtube')"
    ).fetchall()
    for p in rows:
        plat = p["platform"]
        if p["native_post_id"]:
            idx.setdefault((plat, str(p["native_post_id"])), p["post_id"])
        if p["permalink"]:
            k = post_key(p["permalink"])
            if k:
                idx.setdefault((plat, k), p["post_id"])
    return idx


def _resolver(idx: dict, url_map: dict):
    from web.api import post_key  # noqa: PLC0415

    def resolve(plat: str, air_id) -> str | None:
        pid = str(air_id)
        hit = idx.get((plat, pid))
        if hit:
            return hit
        if plat == "facebook":
            if "_" in pid:
                suffix = pid.rsplit("_", 1)[-1]
                if suffix.isdigit():
                    hit = idx.get((plat, f"fb:p:{suffix}"))
            elif pid.isdigit():
                hit = idx.get((plat, f"fb:v:{pid}"))
            if hit:
                return hit
        prefix = _KEY_PREFIX.get(plat)
        if prefix and pid.isdigit():
            hit = idx.get((plat, f"{prefix}:{pid}"))
            if hit:
                return hit
        url = url_map.get((plat, pid))
        if url:
            k = post_key(url)
            if k:
                return idx.get((plat, k))
        return None

    return resolve


def _since(conn, table: str, col: str) -> str | None:
    try:
        r = conn.execute(f"SELECT MAX({col}) FROM {table}").fetchone()
    except Exception:  # noqa: BLE001 — pre-migration DB: full fetch
        return None
    if r and r[0]:
        return (date.fromisoformat(str(r[0])[:10]) - timedelta(days=3)).isoformat()
    return None


def _since_platform(conn, platform: str) -> str | None:
    """Per-PLATFORM incremental floor for post_daily_views. A single global MAX would
    let one current AIR platform mask another platform's stall: a table lagging >3
    days behind the freshest one would have its gap permanently skipped."""
    try:
        r = conn.execute(
            "SELECT MAX(d.metric_date) FROM post_daily_views d "
            "JOIN posts p ON p.post_id = d.post_id WHERE lower(p.platform) = ?",
            (platform,),
        ).fetchone()
    except Exception:  # noqa: BLE001 — pre-migration DB: full fetch
        return None
    if r and r[0]:
        return (date.fromisoformat(str(r[0])[:10]) - timedelta(days=3)).isoformat()
    return None


# --------------------------------------------------------------------------- #
def run() -> int:
    dsn = (os.environ.get("AIR_DATABASE_URL") or "").strip()
    if not dsn:
        print("[air_insights] AIR_DATABASE_URL not set — skipping feature store (no-op).",
              file=sys.stderr)
        return 0

    db.init_db()  # self-heal the feature tables (CREATE IF NOT EXISTS) for partial syncs
    conn = db.get_connection()
    try:
        daily_since = {t: _since_platform(conn, plat) for t, plat in _DAILY_TABLES.items()}
        traffic_since = _since(conn, "post_traffic_sources", "metric_date")

        try:
            pg = _pg_conn(dsn)
            try:
                cur = pg.cursor()
                url_map = _fetch_url_map(cur)
                daily = {t: _fetch_daily(cur, t, daily_since[t]) for t in _DAILY_TABLES}
                traffic = _fetch_traffic(cur, traffic_since)
                perf = _fetch_sprout_perf(cur)
            finally:
                pg.close()
        except Exception as exc:  # surface as a failed source, never crash the sync
            print(f"[air_insights] A.I.R. read failed: {exc!r}", file=sys.stderr)
            return 1

        resolve = _resolver(_our_index(conn), url_map)
        captured_at = _captured_at_utc_midnight()
        video_idx = _video_index(conn)
        relabel = _relabel_existing(conn, video_idx)  # heal pre-honesty rows (idempotent)
        stats = {"daily": 0, "daily_unmapped": 0, "traffic": 0, "traffic_unmapped": 0,
                 "impr": 0, "watch": 0, "perf_unmapped": 0}

        for table, plat in _DAILY_TABLES.items():
            for air_id, mdate, views in daily.get(table, []):
                pid = resolve(plat, air_id)
                if not pid:
                    stats["daily_unmapped"] += 1
                    continue
                # metric_kind is the honesty label (see _metric_kind): the daily
                # value is a Sprout-comparable 'view' only for IG-video / TT / Threads;
                # FB is 'plays'/'impressions', IG non-video 'impressions'.
                row_kind = _metric_kind(plat, video_idx.get(pid, False))
                conn.execute(
                    "INSERT INTO post_daily_views "
                    "(post_id, metric_date, views, source_system, metric_kind) "
                    "VALUES (?, ?, ?, 'air', ?) "
                    "ON CONFLICT(post_id, metric_date) DO UPDATE SET "
                    "views = excluded.views, metric_kind = excluded.metric_kind",
                    (pid, str(mdate)[:10], views, row_kind),
                )
                stats["daily"] += 1

        for air_id, mdate, label, views in traffic:
            pid = resolve("youtube", air_id)
            if not pid:
                stats["traffic_unmapped"] += 1
                continue
            conn.execute(
                "INSERT INTO post_traffic_sources (post_id, metric_date, source_label, views) "
                "VALUES (?, ?, ?, ?) "
                "ON CONFLICT(post_id, metric_date, source_label) DO UPDATE SET views = excluded.views",
                (pid, str(mdate)[:10], label, views),
            )
            stats["traffic"] += 1

        for r in perf:
            plat = _PLAT_CODES.get((r.get("platform") or "").lower())
            if not plat:
                continue
            pid = resolve(plat, r["post_id"])
            if not pid:
                stats["perf_unmapped"] += 1
                continue
            if plat == "tiktok":
                for label in _IMPRESSION_SOURCES:
                    v = r.get(label)
                    if v is None:
                        continue
                    conn.execute(
                        "INSERT INTO post_impression_sources "
                        "(post_id, captured_at, source_label, impressions) VALUES (?, ?, ?, ?) "
                        "ON CONFLICT(post_id, captured_at, source_label) "
                        "DO UPDATE SET impressions = excluded.impressions",
                        (pid, captured_at, label, v),
                    )
                    stats["impr"] += 1
            elif plat == "youtube" and r.get("estimated_minutes_watched") is not None:
                conn.execute(
                    "INSERT INTO post_watch_time (post_id, captured_at, minutes_watched) "
                    "VALUES (?, ?, ?) "
                    "ON CONFLICT(post_id, captured_at) "
                    "DO UPDATE SET minutes_watched = excluded.minutes_watched",
                    (pid, captured_at, r["estimated_minutes_watched"]),
                )
                stats["watch"] += 1

        conn.commit()
    finally:
        conn.close()

    print(
        "[air_insights] daily views {daily} rows ({daily_unmapped} unmapped), "
        "traffic {traffic} ({traffic_unmapped} unmapped), impression-mix {impr}, "
        "watch-time {watch} ({perf_unmapped} perf rows unmapped).".format(**stats),
        file=sys.stderr,
    )
    if relabel["source_relabelled"] or relabel["kind_backfilled"]:
        print("[air_insights] honesty relabel: {source_relabelled} rows source_system->air, "
              "{kind_backfilled} posts metric_kind backfilled.".format(**relabel),
              file=sys.stderr)
    return 0


if __name__ == "__main__":  # manual run: python -m ingest.air_insights
    raise SystemExit(run())

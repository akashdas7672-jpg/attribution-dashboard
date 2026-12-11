"""The ONE A.I.R.-derived writer of posts and post_metrics (Gate 2 of the clean-up).

OPERATOR DIRECTION (2026-09-24)
-------------------------------
Pulse must not maintain a duplicative posts database. It sits DOWNSTREAM of
A.I.R.'s master post dataset for ticket reconciliation and for every post/handle
stat it shows. A.I.R. owns post stats; Pulse owns per-creator output tracking
fuelled by A.I.R.'s data. The sequence agreed: (1) the served matcher runs for a
week; (2) THIS writer runs beside the old ones with a parity report; (3) the 862
permalink links are re-keyed to A.I.R. identities; (4) the Sprout / Kliper /
Publer post writers and their data are deleted (R2 export first).

WHAT THIS WRITES, AND WHY THIS SHAPE
------------------------------------
Every post of EVERY portfolio handle on every platform A.I.R. tracks, and
A.I.R.'s metrics for it. Scope widened from the single "FounderHQ" portfolio to
all of them on 2026-09-24 (operator): A.I.R.'s Portfolio -> Brand -> Handle
hierarchy is the ground truth and Pulse reflects it whole, with the dashboard
choosing which portfolios a VIEW shows. Restricting the INGEST was what made
"also show me Willow Market" a backfill instead of a checkbox — and what left
Pulse's name heuristic to file Willow Market handles as FounderHQ `alt`.

  posts          one row per real post, keyed `<platform>:air:<native id>` (the key
                 `ingest/air_posts.py` already uses, so the 20k rows it wrote are
                 UPDATED in place, never duplicated). `post_key` is derived from
                 A.I.R.'s post_url through the same `web.post_key.post_key` the
                 editor matcher joins on — that join is how a ticket's Live Link
                 reaches its metrics, so the key must be right on every row.
  post_metrics   source_system='air': the CURRENT state (views, likes, comments,
                 shares, saves, reach, impressions, engagement_rate) at today's
                 capture; source_system='air_daily': one row per day of
                 `lifetime_views` from A.I.R.'s post_snapshots (the SOURCE of
                 A.I.R.'s daily views; its per-day tables are derived from it).

THE KEY-HOLDER RULE. `uq_posts_post_key_metric_src` allows ONE metric-bearing row
(source sprout|air) per post_key. While the old writers still run, a Sprout row
may already hold a post's key. This writer never fights that index: it attaches
A.I.R.'s metrics to WHICHEVER row holds the key (the Sprout row today, the A.I.R.
row after the re-key), and inserts an A.I.R. row only for keys nobody holds. The
stats say how many keys each source holds — that number is the re-key workload.

METRIC DEFINITIONS ARE A.I.R.'S. `views` per platform means what A.I.R. says it
means (A.I.R. CLAUDE.md gotchas: native FB views are plays incl. replays and read
~70% above Sprout's by definition). Nothing here re-derives a metric. The parity
diagnostic (`/api/diag/air-parity`) measures what changes per editor when A.I.R.'s
metrics are added and when Sprout's are removed; that report gates the cut-over.

READ-ONLY against A.I.R. (`set_session(readonly=True)`). Writes only our own
SQLite. OFF unless AIR_REPLICA_ENABLED is truthy; a dry run reads and counts.
"""
from __future__ import annotations

import os
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from typing import Optional

from db import db
from ingest.air_posts import (  # the vocabulary translation is ONE place
    _PLAT_MAP, _post_format, _tier_from_brand,
)
from web import duration as duration_rule
from web.handles import AIR_BRAND_IDS, AIR_BRAND_TIERS, norm_brand
from web.post_key import post_key

SOURCE = "air"
SOURCE_SYSTEM = "air"              # the CURRENT state, captured today
SOURCE_SYSTEM_DAILY = "air_daily"  # one lifetime_views row per snapshot day (A.I.R.'s post_snapshots)
# EVERY PORTFOLIO A.I.R. HAS (operator, 2026-09-24). This used to be the single
# string "FounderHQ", which is why Willow Market and ValleyPals posts never arrived
# here — and why Pulse's own name heuristic ended up filing Willow Market
# handles ("FounderHQ Early Days", "Sniffy Sniff", "Willow Market TV") as FounderHQ
# `alt`. A.I.R.'s hierarchy is the ground truth; the replica carries all of it
# and the DASHBOARD decides which portfolios a view shows. An empty
# AIR_PORTFOLIOS env means "whatever A.I.R. has", which is the point.
AIR_PORTFOLIO = "FounderHQ"          # legacy default for single-portfolio callers


def _portfolio_filter() -> Optional[list[str]]:
    """Portfolio names to restrict to, or None for every portfolio A.I.R. has.
    An escape hatch, not the normal path: unset is the intended configuration."""
    raw = (os.environ.get("AIR_PORTFOLIOS") or "").strip()
    if not raw:
        return None
    names = [n.strip() for n in raw.split(",") if n.strip()]
    return names or None
DEFAULT_SINCE = "2025-01-01"        # posts published from here (A.I.R. holds the portfolio from 2025)
SNAPSHOT_BACKFILL_DAYS = 120       # first run: this many days of daily lifetime_views
SNAPSHOT_OVERLAP_DAYS = 2          # later runs: re-read this far back (late-arriving snapshot rows)


def enabled() -> bool:
    return (os.environ.get("AIR_REPLICA_ENABLED") or "").strip().lower() in ("1", "true", "yes", "on")


def _dsn() -> str:
    return (os.environ.get("AIR_DATABASE_URL") or "").strip()


def _fetch_posts(dsn: str, since: str) -> list[dict]:
    """Every portfolio post published since `since`, with the handle's name and brand.
    Replies (post_category = COMMENT) are not posts and are left out."""
    import psycopg2
    import psycopg2.extras

    conn = psycopg2.connect(dsn, connect_timeout=20)
    try:
        conn.set_session(readonly=True, autocommit=True)
        only = _portfolio_filter()
        lower_names = [n.lower() for n in only] if only else None
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(
                """
                SELECT pp.id, pp.platform, pp.post_id::text AS post_id, pp.post_url, pp.post_type,
                       pp.post_format, pp.caption, pp.caption_description, pp.published_at,
                       pp.duration_seconds, pp.hashtags, pp.mentions, pp.tags, pp.url_dead,
                       pp.thumbnail_url, pp.last_updated_at,
                       pp.views, pp.likes, pp.comments, pp.shares, pp.saves, pp.reach,
                       pp.impressions, pp.engagement_rate,
                       h.handle_name AS handle, b.id AS air_brand_id, b.name AS brand_name,
                       pf.name AS portfolio_name
                FROM post_performance pp
                JOIN handles h ON h.handle_id = pp.handle_id
                JOIN portfolios pf ON pf.id = h.portfolio_id
                LEFT JOIN brands b ON b.id = COALESCE(pp.brand_id, h.brand_id)
                WHERE pp.published_at >= %s
                  AND COALESCE(pp.post_category, 'POST') <> 'COMMENT'
                  AND (%s::text[] IS NULL OR LOWER(pf.name) = ANY(%s::text[]))
                ORDER BY pp.published_at, pp.id
                """,
                (since, lower_names, lower_names),
            )
            return [dict(r) for r in cur.fetchall()]
    finally:
        conn.close()


def _audit_brands(dsn: str) -> dict:
    """Compare web/handles.AIR_BRAND_IDS against A.I.R.'s LIVE brands table.

    The four dashboard tiers ARE A.I.R.'s four FounderHQ brands, so the map that
    names them is a claim about another system's data — the exact shape of claim
    that rots silently. A rename, a re-seed, or a fifth brand would otherwise
    show up as a tile quietly reading zero, which is precisely how the previous
    tiering broke and stayed broken.

    This does not guess and does not repair. It reports three facts per run:
    ids we map that A.I.R. no longer has, brands A.I.R. has in the portfolio
    that we do not map, and any name that has moved off the id we recorded.
    """
    import psycopg2
    import psycopg2.extras

    out: dict = {"checked": False, "air_brands": {}, "missing_in_air": [],
                 "unmapped_in_air": [], "renamed": [], "drift": []}
    conn = psycopg2.connect(dsn, connect_timeout=20)
    try:
        conn.set_session(readonly=True, autocommit=True)
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(
                """
                SELECT b.id, b.name, pf.name AS portfolio FROM brands b
                JOIN portfolios pf ON pf.id = b.portfolio_id
                WHERE b.is_active AND LOWER(pf.name) = LOWER(%s)
                """,
                (AIR_PORTFOLIO,),
            )
            live = {int(r["id"]): r["name"] for r in cur.fetchall()}
    finally:
        conn.close()
    out["checked"] = True
    out["air_brands"] = {str(k): v for k, v in sorted(live.items())}
    for bid, tier_name in AIR_BRAND_IDS.items():
        if bid not in live:
            out["missing_in_air"].append(f"{bid} ({tier_name})")
        elif norm_brand(live[bid]) not in AIR_BRAND_TIERS:
            # the id still resolves, so the tier is right; the NAME path would miss
            out["renamed"].append(f"{bid} is now {live[bid]!r}")
    for bid, name in live.items():
        if bid not in AIR_BRAND_IDS:
            out["unmapped_in_air"].append(f"{bid} {name!r}")
    for key, label in (("missing_in_air", "mapped brand id absent from A.I.R."),
                       ("unmapped_in_air", "A.I.R. portfolio brand we do not tier"),
                       ("renamed", "brand renamed — name lookup would miss it")):
        if out[key]:
            out["drift"].append(f"{label}: " + ", ".join(out[key]))
    for msg in out["drift"]:
        print(f"[air_replica] BRAND DRIFT: {msg}", file=sys.stderr)
    return out


def _fetch_snapshots(dsn: str, since_date: str) -> list[dict]:
    """Daily lifetime_views per portfolio post from A.I.R.'s post_snapshots (the source)."""
    import psycopg2
    import psycopg2.extras

    conn = psycopg2.connect(dsn, connect_timeout=20)
    try:
        conn.set_session(readonly=True, autocommit=True)
        only = _portfolio_filter()
        lower_names = [n.lower() for n in only] if only else None
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(
                """
                SELECT s.platform, s.post_id::text AS post_id, s.snapshot_date::text AS snapshot_date,
                       s.lifetime_views
                FROM post_snapshots s
                JOIN handles h ON h.handle_id = s.handle_id
                JOIN portfolios pf ON pf.id = h.portfolio_id
                WHERE s.snapshot_date >= %s AND s.lifetime_views IS NOT NULL
                  AND (%s::text[] IS NULL OR LOWER(pf.name) = ANY(%s::text[]))
                """,
                (since_date, lower_names, lower_names),
            )
            return [dict(r) for r in cur.fetchall()]
    finally:
        conn.close()


# A.I.R.'s post_type -> the `content_category` vocabulary already documented on
# db/schema.sql:126 (TEXT | PHOTO | VIDEO | LINK | ALBUM | POLL | DOCUMENT).
# Open vocabulary by design: an unmapped A.I.R. type is carried through
# UPPERCASED rather than dropped, so a value A.I.R. adds later lands instead of
# silently becoming NULL.
_CONTENT_CATEGORY = {
    "text": "TEXT", "image": "PHOTO", "photo": "PHOTO", "video": "VIDEO",
    "reel": "VIDEO", "short": "VIDEO", "carousel": "ALBUM", "album": "ALBUM",
    "link": "LINK", "poll": "POLL", "document": "DOCUMENT",
}


def _content_category(post_type):
    t = (post_type or "").strip().lower()
    if not t:
        return None
    return _CONTENT_CATEGORY.get(t, t.upper())


def air_row_key(platform_code: Optional[str], native_id: Optional[str], url: Optional[str]) -> Optional[str]:
    """The post_key for an A.I.R. row. post_key(url) when the url has a keyable shape; for
    FACEBOOK rows whose url is an opaque `pfbid` permalink (post_key abstains), the key is
    derived from A.I.R.'s native id instead — `fb:p:<story id>`, the bare id or the suffix of
    a `{page}_{story}` Graph id — which is exactly the key Sprout's numeric `/posts/<id>`
    permalink reduces to. Same rule ingest/air_meta._index used; without it the first
    re-key plan reported 4 linked Facebook posts as "not held by A.I.R." that A.I.R. held,
    and 616 replica rows carried no key at all."""
    key = post_key(url) if url else None
    if key:
        return key
    if (platform_code or "").upper() == "FB" and native_id:
        story = str(native_id).rsplit("_", 1)[-1]
        if story.isdigit():
            return f"fb:p:{story}"
    return None


def _iso(v) -> Optional[str]:
    """A.I.R.'s timestamp as an UNAMBIGUOUS ISO string.

    A.I.R. stores published_at timezone-NAIVE on a database running Etc/UTC, so
    the value IS UTC but says so nowhere. Written bare, every consumer has to
    guess, and JavaScript's Date.parse guesses LOCAL — a silent 4-5 hour shift
    on an Eastern laptop. The offset is stamped here so nobody downstream
    infers it.
    """
    if v is None:
        return None
    if hasattr(v, "isoformat"):
        if getattr(v, "tzinfo", None) is None:
            v = v.replace(tzinfo=timezone.utc)
        return v.isoformat()
    return str(v)


def _today_midnight() -> str:
    return datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0) \
        .isoformat(timespec="seconds")


def _snapshot_since(conn) -> str:
    """Where to resume the daily views: the newest A.I.R. capture we hold, minus an
    overlap; else a first-run backfill window."""
    row = conn.execute(
        "SELECT MAX(captured_at) FROM post_metrics WHERE source_system = ?",
        (SOURCE_SYSTEM_DAILY,)).fetchone()
    newest = (row[0] or "")[:10] if row else ""
    if newest:
        d = datetime.fromisoformat(newest).date() - timedelta(days=SNAPSHOT_OVERLAP_DAYS)
    else:
        d = datetime.now(timezone.utc).date() - timedelta(days=SNAPSHOT_BACKFILL_DAYS)
    return d.isoformat()


def run(since: str = DEFAULT_SINCE, dry_run: bool = False) -> dict:
    """Refresh the replica. Returns a stats dict; a dry run reads A.I.R. and counts only."""
    stats: dict = {"since": since, "dry_run": dry_run, "enabled": enabled(),
                   "air_posts_read": 0, "unknown_platform": 0, "unkeyable": 0,
                   "holders": {"sprout": 0, "air": 0, "none": 0},
                   "duplicate_key": 0,   # a second A.I.R. post with the SAME url key (metrics go to the first)
                   "posts_upserted": 0, "metrics_current": 0,
                   "snapshots_read": 0, "snapshots_since": None, "snapshot_rows": 0,
                   "snapshot_rows_unmatched": 0, "by_platform": {}, "by_portfolio": {},
                   "portfolio_filter": _portfolio_filter(), "skipped": None}
    dsn = _dsn()
    if not dsn:
        stats["skipped"] = "AIR_DATABASE_URL not set"
        print(f"[air_replica] {stats['skipped']} — skipped.", file=sys.stderr)
        return stats
    # A DIAGNOSTIC, never a gate. If A.I.R.'s brands table cannot be read the
    # replica still runs: the tier map is checked here so drift gets reported,
    # not so a reporting question can stop post data from arriving.
    try:
        stats["brand_audit"] = _audit_brands(dsn)
    except Exception as exc:  # noqa: BLE001 — any read failure is the same non-event here
        stats["brand_audit"] = {"checked": False, "error": f"{type(exc).__name__}: {exc}"}
        print(f"[air_replica] brand audit skipped: {stats['brand_audit']['error']}", file=sys.stderr)
    rows = _fetch_posts(dsn, since)
    stats["air_posts_read"] = len(rows)
    # What share of the replica carries a brand the dashboard can tier. This is
    # the honest measure of how much of the four-tier view is A.I.R.'s fact
    # rather than the name heuristic; it should be 1.0 and stay there.
    tierable = sum(1 for r in rows
                   if norm_brand(r.get("brand_name")) in AIR_BRAND_TIERS
                   or r.get("air_brand_id") in AIR_BRAND_IDS)
    stats["brand_tierable"] = tierable
    stats["brand_untierable"] = len(rows) - tierable

    conn = db.get_connection()
    try:
        # Who holds each key today: the ONE metric-bearing row per post_key.
        holder_by_key: dict[str, tuple[str, str]] = {}
        for r in conn.execute("SELECT post_key, post_id, source FROM posts "
                              "WHERE post_key IS NOT NULL AND source IN ('sprout', 'air')"):
            holder_by_key[r[0]] = (r[1], r[2])
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        captured = _today_midnight()
        target_by_native: dict[tuple[str, str], str] = {}   # (plat, native) -> metric-bearing post_id
        seen_keys: set = set()                               # keys an earlier A.I.R. row in THIS run claimed
        plan_posts: list[dict] = []
        plan_brands: list[dict] = []   # A.I.R.'s taxonomy stamped onto rows ANOTHER source holds
        plan_metrics: list[dict] = []
        for r in rows:
            plat = _PLAT_MAP.get(str(r.get("platform") or "").strip().lower())
            if not plat:
                stats["unknown_platform"] += 1
                continue
            native = str(r["post_id"])
            url = r.get("post_url")
            key = air_row_key(r.get("platform"), native, url)
            if key is None:
                stats["unkeyable"] += 1
            elif key in seen_keys:
                # Two A.I.R. rows reduce to one key (361 of 84,824 on 2026-09-24: the same url
                # under two native ids). One metric-bearing row per key: the FIRST keeps it,
                # its metrics and its daily views; the duplicate writes nothing.
                stats["duplicate_key"] += 1
                continue
            else:
                seen_keys.add(key)
            holder = holder_by_key.get(key) if key else None
            air_post_id = f"{plat}:air:{native}"
            if holder and holder[0] != air_post_id:
                # ANOTHER row holds this key — a Sprout row, or an A.I.R. row written under a
                # different id (the first production run hit exactly that). The holder keeps
                # the key and receives the metrics; no second row is written.
                #
                # But it DOES receive A.I.R.'s taxonomy. Until 2026-09-24 this branch wrote
                # nothing to the post row, so a Sprout-held row kept brand/portfolio NULL even
                # though A.I.R. holds the very same post and knows exactly which brand it
                # belongs to — which is why the Channels table read "unregistered" against
                # rows A.I.R. was actively supplying metrics for. Only the TAXONOMY is
                # stamped (brand, portfolio, handle_type): post_id, post_key and handle stay
                # the holder's, because those are identity and identity is the re-key's job
                # (ingest/rekey_to_air), not this writer's.
                stats["holders"][holder[1] if holder[1] in stats["holders"] else "air"] += 1
                target = holder[0]
                plan_brands.append({
                    "post_id": holder[0],
                    "brand": r.get("brand_name"),
                    "portfolio": r.get("portfolio_name"),
                    "handle_type": _tier_from_brand(r.get("brand_name"), r.get("handle"),
                                                    r.get("air_brand_id")),
                })
            else:
                stats["holders"]["air" if holder else "none"] += 1
                target = air_post_id
                plan_posts.append({
                    "post_id": air_post_id,
                    "content_id": f"air:{plat}:{native}",
                    "platform": plat,
                    "handle": r.get("handle"),
                    "handle_type": _tier_from_brand(r.get("brand_name"), r.get("handle"),
                                                    r.get("air_brand_id")),
                    "brand": r.get("brand_name"),
                    "portfolio": r.get("portfolio_name"),
                    "post_format": _post_format(plat, r.get("post_type"), url, set()),
                    # A.I.R.'S OWN MEDIA CLASS, PRESERVED. `post_format` collapses
                    # every X post to 'TWEET' (ingest/air_posts._FORMAT_DEFAULT),
                    # which threw away the one thing A.I.R. knows and Sprout does
                    # not: whether a tweet is text, video or image. Pulse then
                    # scraped a weekly CSV to recover it. `content_category` is the
                    # existing column for exactly this vocabulary (TEXT | PHOTO |
                    # VIDEO | ...), so A.I.R.'s answer lands there instead.
                    "content_category": _content_category(r.get("post_type")),
                    "permalink": url,
                    "post_key": key,
                    "native_post_id": native,
                    "published_at": _iso(r.get("published_at")),
                    "ingested_at": now,
                    "duration_secs": duration_rule.secs(r.get("duration_seconds")),
                    "hashtags": r.get("hashtags"),
                    "mentions": r.get("mentions"),
                    "tags": r.get("tags"),
                    "caption_description": r.get("caption_description"),
                    "url_dead": None if r.get("url_dead") is None else int(bool(r.get("url_dead"))),
                    "caption": r.get("caption"),
                })
                if key:
                    holder_by_key[key] = (air_post_id, "air")
            target_by_native[(plat, native)] = target
            plan_metrics.append({
                "post_id": target, "captured_at": captured, "source_system": SOURCE_SYSTEM,
                "impressions": r.get("impressions"), "views": r.get("views"), "reach": r.get("reach"),
                "likes": r.get("likes"), "comments": r.get("comments"), "shares": r.get("shares"),
                "saves": r.get("saves"), "engagements": None, "watch_time_seconds": None,
                "engagement_rate": r.get("engagement_rate"),
            })
            stats["by_platform"][plat] = stats["by_platform"].get(plat, 0) + 1
            pf = r.get("portfolio_name") or "(none)"
            stats["by_portfolio"][pf] = stats["by_portfolio"].get(pf, 0) + 1

        snap_since = _snapshot_since(conn)
        stats["snapshots_since"] = snap_since
        snaps = _fetch_snapshots(dsn, snap_since)
        stats["snapshots_read"] = len(snaps)
        plan_snaps: list[dict] = []
        for s in snaps:
            plat = _PLAT_MAP.get(str(s.get("platform") or "").strip().lower())
            target = target_by_native.get((plat, str(s["post_id"]))) if plat else None
            if not target:
                stats["snapshot_rows_unmatched"] += 1
                continue
            plan_snaps.append({"post_id": target, "captured_at": f"{s['snapshot_date']}T00:00:00+00:00",
                               "source_system": SOURCE_SYSTEM_DAILY, "views": s["lifetime_views"]})

        stats["posts_upserted"] = len(plan_posts)
        stats["brands_stamped"] = len(plan_brands)
        stats["metrics_current"] = len(plan_metrics)
        stats["snapshot_rows"] = len(plan_snaps)
        if dry_run or not enabled():
            if not dry_run:
                stats["skipped"] = "AIR_REPLICA_ENABLED is not set"
                print(f"[air_replica] {stats['skipped']} — counted, nothing written.", file=sys.stderr)
            return stats

        stats["key_conflicts"] = 0
        for p in plan_posts:
            conn.execute(
                "INSERT INTO content (content_id, title, pipeline, origin, permalink_missing) "
                "VALUES (:content_id, :caption, 'alt', 'air', 0) "
                "ON CONFLICT(content_id) DO UPDATE SET title = COALESCE(excluded.title, content.title)",
                p)
            try:
                conn.execute("SAVEPOINT post_row")
                _upsert_post_row(conn, p)
                conn.execute("RELEASE SAVEPOINT post_row")
            except sqlite3.IntegrityError:
                # BACKSTOP for a key the holder map did not know (a row written since the map
                # was read, or a key held under a source the map excludes): the holder keeps
                # the key, this post's metrics go to it, and the conflict is COUNTED.
                conn.execute("ROLLBACK TO SAVEPOINT post_row")
                conn.execute("RELEASE SAVEPOINT post_row")
                stats["key_conflicts"] += 1
                hold = conn.execute("SELECT post_id FROM posts WHERE post_key = ? AND source IN ('sprout','air')",
                                    (p["post_key"],)).fetchone()
                if hold:
                    for m in plan_metrics:
                        if m["post_id"] == p["post_id"]:
                            m["post_id"] = hold[0]
                    for m in plan_snaps:
                        if m["post_id"] == p["post_id"]:
                            m["post_id"] = hold[0]
        # A.I.R.'s taxonomy onto rows another source holds. COALESCE on the incoming
        # side, so a brand A.I.R. does not name never blanks one already recorded.
        for b in plan_brands:
            conn.execute(
                "UPDATE posts SET brand = COALESCE(:brand, brand), "
                "                 portfolio = COALESCE(:portfolio, portfolio), "
                "                 handle_type = COALESCE(:handle_type, handle_type) "
                "WHERE post_id = :post_id", b)
        _write_metrics(conn, plan_metrics)
        _write_metrics(conn, plan_snaps, views_only=True)
        conn.commit()
    finally:
        conn.close()
    print(f"[air_replica] portfolios: {stats['by_portfolio']}")
    print(f"[air_replica] read {stats['air_posts_read']} A.I.R. posts; keys held by "
          f"{stats['holders']}; upserted {stats['posts_upserted']} A.I.R. rows "
          f"({stats['key_conflicts']} key conflicts resolved to the holder); "
          f"{stats['brands_stamped']} held rows stamped with A.I.R.'s brand/portfolio; "
          f"{stats['metrics_current']} current metric rows; {stats['snapshot_rows']} daily view rows "
          f"since {stats['snapshots_since']} ({stats['snapshot_rows_unmatched']} unmatched).")
    return stats


def _upsert_post_row(conn, p: dict) -> None:
    conn.execute(
                """
                INSERT INTO posts (post_id, content_id, platform, handle, handle_type, brand, portfolio,
                    post_format, content_category, permalink, post_key, native_post_id, source,
                    published_at, ingested_at,
                    duration_secs, hashtags, mentions, tags, caption_description, url_dead)
                VALUES (:post_id, :content_id, :platform, :handle, :handle_type, :brand, :portfolio,
                    :post_format, :content_category, :permalink, :post_key, :native_post_id, 'air',
                    :published_at, :ingested_at,
                    :duration_secs, :hashtags, :mentions, :tags, :caption_description, :url_dead)
                ON CONFLICT(post_id) DO UPDATE SET
                    content_id   = COALESCE(posts.content_id, excluded.content_id),
                    platform     = excluded.platform,
                    handle       = excluded.handle,
                    handle_type  = excluded.handle_type,
                    brand        = excluded.brand,
                    content_category = COALESCE(excluded.content_category, posts.content_category),
                    portfolio    = excluded.portfolio,
                    post_format  = excluded.post_format,
                    permalink    = excluded.permalink,
                    post_key     = COALESCE(excluded.post_key, posts.post_key),
                    native_post_id = excluded.native_post_id,
                    published_at = COALESCE(excluded.published_at, posts.published_at),
                    ingested_at  = excluded.ingested_at,
                    duration_secs = COALESCE(excluded.duration_secs, posts.duration_secs),
                    hashtags     = excluded.hashtags,
                    mentions     = excluded.mentions,
                    tags         = excluded.tags,
                    caption_description = excluded.caption_description,
                    url_dead     = excluded.url_dead
                """, p)


def _write_metrics(conn, rows: list[dict], views_only: bool = False) -> None:
    if views_only:
        conn.executemany(
            "INSERT INTO post_metrics (post_id, captured_at, source_system, views) "
            "VALUES (:post_id, :captured_at, :source_system, :views) "
            "ON CONFLICT(post_id, captured_at, source_system) DO UPDATE SET "
            "views = COALESCE(excluded.views, post_metrics.views)", rows)
        return
    conn.executemany(
        """
        INSERT INTO post_metrics (post_id, captured_at, source_system, impressions, views, reach,
            likes, comments, shares, saves, engagements, watch_time_seconds, engagement_rate)
        VALUES (:post_id, :captured_at, :source_system, :impressions, :views, :reach,
            :likes, :comments, :shares, :saves, :engagements, :watch_time_seconds, :engagement_rate)
        ON CONFLICT(post_id, captured_at, source_system) DO UPDATE SET
            impressions = excluded.impressions, views = excluded.views, reach = excluded.reach,
            likes = excluded.likes, comments = excluded.comments, shares = excluded.shares,
            saves = excluded.saves, engagement_rate = excluded.engagement_rate
        """, rows)


def main() -> int:
    import argparse
    import json

    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--since", default=DEFAULT_SINCE)
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()
    st = run(since=a.since, dry_run=a.dry_run)
    print(json.dumps(st, indent=2, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main())

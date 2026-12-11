"""Events rollup API (events v1) — read-only.

    /api/events           — live-era parent_events registry, each with its clip
                            funnel, by-origin split, and tracked metrics
    /api/events/{task_id} — one event: rollup + per-clip list + coverage strip

The clip universe for an event is `content.top_level_parent = task_id` (the walked
parent chain written by the clickup ingest's post-pass) — direct children AND
stub-/bucket-nested descendants, one unit per ClickUp ticket. Metrics ride the SAME
two match paths the recon demoed and /api/editors uses:
  (1) the post_key Live-Link bridge: clip ticket -> its ClickUp post's permalink ->
      post_key -> a metric-bearing Sprout post (post_key keys numeric FB shapes as
      fb:p:/fb:v: but ABSTAINS on opaque pfbid//share/ forms —
      a known miss beats a false credit), and
  (2) the direct content_id union: a metric-bearing post row already pointed at the
      clip's content (the review-queue confirm flow writes those).
Metric sums are DEDUPED BY POST before summing, so two clips sharing one Live Link
can never double a view. Views are EFFECTIVE views (web/effective.py): static
formats carry impressions, flagged via views_are_impressions counts.

COVERAGE DISCIPLINE: numbers are never silently partial — every metric travels with
its denominator (clips_total / clips_published / clips_with_metrics, posts_matched,
views_reported / impressions_reported). The UI labels metric columns
"published & linked only".

Reads ride the injected query-only db_conn and DEGRADE SAFELY pre-migration
(ready:false + empty lists, never a 500 — the /api/pipeline discipline). This module
writes nothing; the registry is populated by ingest/clickup.py.
"""
from __future__ import annotations

import re
import sqlite3
from typing import Callable, Optional

from fastapi import FastAPI, HTTPException

# ---------------------------------------------------------------------------- #
# Clip-origin classification — ONE definition for both endpoints.
# Larry: the "[Larry Clip]" title marker (robust; Larry titles are hook text) or
# the LarryAlt ClickUp creator (minilab@ — also creates the [larry - …] episode
# buckets). ClickBot: any @clickup.com automation account — clickbot@clickup.com
# spawns the typed platform packs under events; services+agency@clickup.com is the
# GVTV-thumbnail automation (verified 2026-07-07: 0 of its 2,257 clips sit under a
# live event, but the marker keeps any future service account honest). Everything
# else with a creator = human; rows ingested before content.created_by existed =
# 'unknown' (honest, heals on the next sync).
# ---------------------------------------------------------------------------- #
LARRY_CREATORS = ("minilab@founderprime.com",)

_LARRY_IN = ", ".join(f"'{c}'" for c in LARRY_CREATORS)
ORIGIN_CASE = f"""
CASE
  WHEN lower(coalesce({{t}}.title, '')) LIKE '%[larry clip]%'
       OR lower(coalesce({{t}}.created_by, '')) IN ({_LARRY_IN}) THEN 'larry'
  WHEN lower(coalesce({{t}}.created_by, '')) LIKE '%clickbot%'
       OR lower(coalesce({{t}}.created_by, '')) LIKE '%@clickup.com' THEN 'clickbot'
  WHEN {{t}}.created_by IS NULL OR {{t}}.created_by = '' THEN 'unknown'
  ELSE 'human'
END
"""

_TYPE_RE = re.compile(r"^\s*\[([^\]]{1,40})\]")


def clip_type(title: Optional[str]) -> Optional[str]:
    """The bracket type prefix of a clip title ('[Podcast] …' -> 'Podcast')."""
    m = _TYPE_RE.match(title or "")
    return m.group(1).strip() or None if m else None


def events_ready(conn: sqlite3.Connection) -> bool:
    """parent_events exists AND content carries top_level_parent. Probed per
    request (cheap) so a pre-migration DB serves empty results instead of a 500."""
    if not conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='parent_events'"
    ).fetchone():
        return False
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(content)")}
    return "top_level_parent" in cols


# ---------------------------------------------------------------------------- #
# The rollup CTE chain. `ev` must be defined by the caller (the scoped registry
# selection); everything downstream hangs off it.
# ---------------------------------------------------------------------------- #
def _rollup_ctes() -> str:
    from web import api  # noqa: PLC0415 — request-time: single source of truth, no cycle
    from web.effective import effective_views_sql, views_are_impressions_sql

    origin = ORIGIN_CASE.format(t="c")
    return f"""
clips AS (  -- one row per clip TICKET under an event (content_id divergence collapsed).
            -- MIN(origin) deliberately picks the INFORMED label when sibling rows
            -- disagree: 'unknown' (a created_by-less row, e.g. attribute.py's bare
            -- content-ref) sorts alphabetically after clickbot/human/larry.
  SELECT c.top_level_parent AS ev_id, c.clickup_task_id AS task_id,
         MIN(c.title) AS title,
         MIN(c.created_by) AS created_by,
         MIN(c.clickup_status) AS status,
         MIN({origin}) AS origin
  FROM content c
  WHERE c.top_level_parent IN (SELECT task_id FROM ev)
    AND c.clickup_task_id IS NOT NULL
  GROUP BY c.top_level_parent, c.clickup_task_id
),
crows AS (  -- every content row reachable from a clip ticket (file-id siblings too)
  SELECT clips.ev_id, clips.task_id, cc.content_id
  FROM clips JOIN content cc ON cc.clickup_task_id = clips.task_id
),
cu AS (  -- the clips' PUBLISHED ClickUp posts (a Live Link is ground truth; legacy
         -- rows may carry post_state NULL — only explicit 'scheduled' is excluded)
  SELECT DISTINCT crows.ev_id, crows.task_id, p.post_id, p.permalink
  FROM crows
  JOIN posts p ON p.content_id = crows.content_id AND p.source = 'clickup'
  WHERE COALESCE(p.post_state, 'published') != 'scheduled'
),
mp AS (  -- metric-bearing posts keyed by post_key; views are EFFECTIVE views
  SELECT post_key(sp.permalink) AS link, sp.post_id, sp.content_id,
         {effective_views_sql("lm", "sp")} AS views,
         {views_are_impressions_sql("lm", "sp")} AS views_are_impressions,
         lm.impressions AS impressions
  FROM posts sp
  JOIN lm ON lm.post_id = sp.post_id
),
matched AS (  -- clip -> metric post, by EITHER path (UNION dedups the overlap)
  SELECT cu.ev_id, cu.task_id, mp.post_id, mp.views, mp.views_are_impressions,
         mp.impressions
  FROM cu JOIN mp ON mp.link IS NOT NULL AND mp.link = post_key(cu.permalink)
  UNION
  SELECT crows.ev_id, crows.task_id, mp.post_id, mp.views, mp.views_are_impressions,
         mp.impressions
  FROM crows JOIN mp ON mp.content_id = crows.content_id
),
post_dedup AS (  -- METRIC GRAIN: one row per (event, post) — two clips sharing a
                 -- Live Link contribute that post's numbers ONCE to the event
  SELECT ev_id, post_id, MAX(views) AS views, MAX(impressions) AS impressions,
         MAX(views_are_impressions) AS views_are_impressions
  FROM matched GROUP BY ev_id, post_id
),
pub_dedup AS (  -- the EFFICIENCY basis: matched posts restricted to PUBLISHED
                -- clips (cu), post-deduped. Kept separate from post_dedup so the
                -- "views ÷ published clips" numerator counts only views the
                -- published clips actually earned — direct-path views on
                -- unpublished clips (e.g. review-confirmed Larry posts) stay in
                -- the event total but OUT of the per-published-clip ratio.
  SELECT m.ev_id, m.post_id, MAX(m.views) AS views
  FROM matched m
  JOIN (SELECT DISTINCT ev_id, task_id FROM cu) pc
    ON pc.ev_id = m.ev_id AND pc.task_id = m.task_id
  GROUP BY m.ev_id, m.post_id
)"""


_EV_AGGREGATES = """
SELECT ev.*,
       COALESCE(cl.clips_total, 0)        AS clips_total,
       COALESCE(cl.larry, 0)              AS origin_larry,
       COALESCE(cl.clickbot, 0)           AS origin_clickbot,
       COALESCE(cl.human, 0)              AS origin_human,
       COALESCE(cl.unknown, 0)            AS origin_unknown,
       COALESCE(pub.clips_published, 0)   AS clips_published,
       COALESCE(pub.posts_published, 0)   AS posts_published,
       COALESCE(met.clips_with_metrics, 0) AS clips_with_metrics,
       COALESCE(pm.posts_matched, 0)      AS posts_matched,
       pm.views                            AS views,
       COALESCE(pm.views_reported, 0)      AS views_reported,
       COALESCE(pm.views_flagged, 0)       AS views_flagged,
       pm.impressions                      AS impressions,
       COALESCE(pm.impressions_reported, 0) AS impressions_reported,
       pv.pub_views                        AS pub_views,
       COALESCE(pv.pub_posts, 0)           AS pub_posts,
       COALESCE(pv.pub_views_reported, 0)  AS pub_views_reported
FROM ev
LEFT JOIN (
  SELECT ev_id, COUNT(*) AS clips_total,
         SUM(origin = 'larry')    AS larry,
         SUM(origin = 'clickbot') AS clickbot,
         SUM(origin = 'human')    AS human,
         SUM(origin = 'unknown')  AS unknown
  FROM clips GROUP BY ev_id
) cl ON cl.ev_id = ev.task_id
LEFT JOIN (
  SELECT ev_id, COUNT(DISTINCT task_id) AS clips_published,
         COUNT(DISTINCT post_id) AS posts_published
  FROM cu GROUP BY ev_id
) pub ON pub.ev_id = ev.task_id
LEFT JOIN (
  SELECT ev_id, COUNT(DISTINCT task_id) AS clips_with_metrics
  FROM matched GROUP BY ev_id
) met ON met.ev_id = ev.task_id
LEFT JOIN (
  SELECT ev_id, COUNT(*) AS posts_matched,
         SUM(views) AS views, COUNT(views) AS views_reported,
         SUM(views_are_impressions) AS views_flagged,
         SUM(impressions) AS impressions, COUNT(impressions) AS impressions_reported
  FROM post_dedup GROUP BY ev_id
) pm ON pm.ev_id = ev.task_id
LEFT JOIN (
  SELECT ev_id, SUM(views) AS pub_views, COUNT(*) AS pub_posts,
         COUNT(views) AS pub_views_reported
  FROM pub_dedup GROUP BY ev_id
) pv ON pv.ev_id = ev.task_id
"""


def _event_dict(r: sqlite3.Row, by_status: Optional[dict] = None) -> dict:
    """One event row + rollup, coverage denominators attached to every metric."""
    views = int(r["views"]) if r["views"] is not None else None
    published = r["clips_published"]
    # Efficiency — views per PUBLISHED clip. The numerator is pub_views: views
    # from posts matched to the PUBLISHED clips only, so the denominator
    # (clips_published) describes exactly the population that earned the views —
    # direct-path views on unpublished clips stay in metrics.views but never
    # inflate this ratio. NULL-honest: None whenever no published clip's post
    # reported views or nothing is published — a dash, never a fabricated 0.
    # The basis dict carries numerator + reported/matched so the UI can mark a
    # partial numerator as an honest "≥" floor.
    pub_views = int(r["pub_views"]) if r["pub_views"] is not None else None
    views_per_clip = int(round(pub_views / published)) if pub_views is not None and published else None
    return {
        "task_id": r["task_id"],
        "name": r["name"],
        "event_name": r["event_name"],
        "event_date": r["event_date"],
        "era": r["era"],
        "status": r["status"],
        "clickup_url": r["clickup_url"],
        "footage_link": r["footage_link"],
        "footage_link_source": r["footage_link_source"],
        "clips": {
            "total": r["clips_total"],
            "published": published,
            "with_metrics": r["clips_with_metrics"],
            "by_origin": {
                "larry": r["origin_larry"],
                "clickbot": r["origin_clickbot"],
                "human": r["origin_human"],
                "unknown": r["origin_unknown"],
            },
            # Raw ClickUp status -> clip-ticket count ('unknown' for status-less
            # rows, same vocabulary as the origin bucket). Feeds the funnel-state
            # filters ("has standby clips" etc.) without hardcoding a status list.
            "by_status": by_status or {},
        },
        "posts": {"published": r["posts_published"], "matched": r["posts_matched"]},
        # Tracked metrics — "published & linked only". NULL (not 0) when nothing
        # reported; *_reported = posts that actually carried the metric.
        "metrics": {
            "views": views,
            "views_reported": r["views_reported"],
            "views_flagged_as_impressions": r["views_flagged"],
            "impressions": int(r["impressions"]) if r["impressions"] is not None else None,
            "impressions_reported": r["impressions_reported"],
            "views_per_published_clip": views_per_clip,
            "views_per_published_clip_basis": {
                "views": pub_views,                       # numerator (published clips only)
                "views_reported": r["pub_views_reported"] or 0,
                "posts_matched": r["pub_posts"] or 0,
                "published_clips": published,             # denominator
            },
            "basis": "published & linked only",
        },
    }


# Per-event clip-status counts, over the SAME clips CTE the rollup uses (one row
# per clip ticket, MIN(clickup_status) collapsed) — the by_status funnel source.
_STATUS_COUNTS_SQL = """
SELECT ev_id, COALESCE(NULLIF(TRIM(LOWER(status)), ''), 'unknown') AS s,
       COUNT(*) AS n
FROM clips GROUP BY ev_id, s
"""


# ---------------------------------------------------------------------------- #
# Sorting — server-side so tie-breaks are deterministic AND testable. NULL
# metrics sort LAST in BOTH directions (a missing number is unknown, not small —
# dash rows never interleave with real ones). Ties fall back to the default
# ordering: event_date DESC, name ASC, task_id ASC (task_id is unique -> total
# order, stable across requests).
# ---------------------------------------------------------------------------- #
EVENT_SORTS = ("date", "funnel", "origin", "views", "impressions", "efficiency")

_SORT_KEYS = {
    # None (not "") so a NULL event_date rides the NULLs-last partition below —
    # unknown dates never lead the list under asc.
    "date": lambda e: e["event_date"],
    # funnel depth: total, then how far down the funnel the event is
    "funnel": lambda e: (e["clips"]["total"], e["clips"]["published"],
                         e["clips"]["with_metrics"]),
    # origin: human-made clips first-class, then larry/clickbot/unknown —
    # "who is actually clipping this event" is the human count question.
    "origin": lambda e: (e["clips"]["by_origin"]["human"],
                         e["clips"]["by_origin"]["larry"],
                         e["clips"]["by_origin"]["clickbot"],
                         e["clips"]["by_origin"]["unknown"]),
    "views": lambda e: e["metrics"]["views"],
    "impressions": lambda e: e["metrics"]["impressions"],
    "efficiency": lambda e: e["metrics"]["views_per_published_clip"],
}


def sort_events(events: list, sort: str, direction: str) -> list:
    """Deterministic ordering of event dicts (see the block comment above)."""
    # Base tie-break first (stable sorts preserve it through the primary pass):
    # task_id ASC, then name ASC, then event_date DESC.
    events = sorted(events, key=lambda e: e["task_id"])
    events.sort(key=lambda e: (e["name"] or "").lower())
    events.sort(key=lambda e: e["event_date"] or "", reverse=True)
    key = _SORT_KEYS[sort]
    with_val = [e for e in events if key(e) is not None]
    null_val = [e for e in events if key(e) is None]
    with_val.sort(key=key, reverse=(direction == "desc"))
    return with_val + null_val


# ---------------------------------------------------------------------------- #
# attach — wired from web.api by injection (import-cycle-free, like registry/deck)
# ---------------------------------------------------------------------------- #
def attach(app: FastAPI, db_conn: Callable, post_key: Callable) -> None:

    def _prep(conn: sqlite3.Connection) -> str:
        from web import api  # noqa: PLC0415

        conn.create_function("post_key", 1, post_key, deterministic=True)
        return api.LATEST_METRICS_CTE

    @app.get("/api/events")
    def events_index(era: str = "live", sort: str = "date", dir: str = "desc") -> dict:
        """Every registry event (era='live' default | 'archive' | 'all'), each with
        its clip funnel (incl. by_status), by-origin split, and tracked metrics.
        `sort` (date|funnel|origin|views|impressions|efficiency) + `dir` (asc|desc)
        order server-side with deterministic tie-breaks; the default is unchanged
        (newest event_date first). Upcoming/clip-less events roll up as zeros —
        the UI renders them as "upcoming / no clips yet"."""
        era = (era or "live").strip().lower()
        if era not in ("live", "archive", "all"):
            raise HTTPException(status_code=422, detail="era must be live|archive|all")
        sort = (sort or "date").strip().lower()
        if sort not in EVENT_SORTS:
            raise HTTPException(status_code=422,
                                detail="sort must be " + "|".join(EVENT_SORTS))
        direction = (dir or "desc").strip().lower()
        if direction not in ("asc", "desc"):
            raise HTTPException(status_code=422, detail="dir must be asc|desc")
        ev_where = "" if era == "all" else "WHERE era = ?"
        args = [] if era == "all" else [era]
        with db_conn() as conn:
            if not events_ready(conn):
                return {"ready": False, "events": [], "era": era, "counts": {}}
            lm = _prep(conn)
            head = f"""
            {lm},
            ev AS (SELECT * FROM parent_events {ev_where}),
            {_rollup_ctes()}
            """
            rows = conn.execute(head + _EV_AGGREGATES, args).fetchall()
            status_counts: dict[str, dict] = {}
            for r in conn.execute(head + _STATUS_COUNTS_SQL, args):
                status_counts.setdefault(r["ev_id"], {})[r["s"]] = r["n"]
            era_counts = {r["era"]: r["n"] for r in conn.execute(
                "SELECT era, COUNT(*) AS n FROM parent_events GROUP BY era")}
        events = sort_events([_event_dict(r, status_counts.get(r["task_id"])) for r in rows],
                             sort, direction)
        return {"ready": True, "era": era, "counts": era_counts, "events": events}

    @app.get("/api/events/{task_id}")
    def event_detail(task_id: str) -> dict:
        """One event (any era): the same rollup plus the per-clip list. Per-clip
        metrics are deduped by post WITHIN the clip; the event totals dedupe
        across clips (a shared Live Link counts once at event grain)."""
        with db_conn() as conn:
            if not events_ready(conn):
                return {"ready": False, "event": None, "clips": []}
            lm = _prep(conn)
            head = f"""
            {lm},
            ev AS (SELECT * FROM parent_events WHERE task_id = ?),
            {_rollup_ctes()}
            """
            row = conn.execute(head + _EV_AGGREGATES, [task_id]).fetchone()
            if not row:
                raise HTTPException(status_code=404, detail=f"unknown event: {task_id}")
            ev_status_counts = {r["s"]: r["n"] for r in
                                conn.execute(head + _STATUS_COUNTS_SQL, [task_id])}
            # Per-clip aggregates are each pre-collapsed to ONE ROW PER TICKET before
            # the final join — joining multi-row content (the content_id divergence)
            # or cu directly against pd would multiply SUM() rows and double metrics.
            clip_rows = conn.execute(head + """
            SELECT b.task_id, b.title, b.status, b.origin, b.created_by,
                   b.clickup_url, b.platforms,
                   COALESCE(pub.posts_published, 0) AS posts_published,
                   COALESCE(pm.posts_matched, 0)    AS posts_matched,
                   pm.views                          AS views,
                   COALESCE(pm.views_reported, 0)    AS views_reported,
                   pm.impressions                    AS impressions,
                   COALESCE(pm.impressions_reported, 0) AS impressions_reported
            FROM (
              SELECT clips.task_id, clips.title, clips.status, clips.origin,
                     clips.created_by,
                     MIN(ct.clickup_url) AS clickup_url,
                     GROUP_CONCAT(DISTINCT pl.platform) AS platforms
              FROM clips
              JOIN content ct ON ct.clickup_task_id = clips.task_id
              LEFT JOIN posts pl ON pl.content_id = ct.content_id
                                AND pl.source = 'clickup'
              GROUP BY clips.task_id, clips.title, clips.status, clips.origin,
                       clips.created_by
            ) b
            LEFT JOIN (
              SELECT task_id, COUNT(DISTINCT post_id) AS posts_published
              FROM cu GROUP BY task_id
            ) pub ON pub.task_id = b.task_id
            LEFT JOIN (  -- per-clip metric grain: posts deduped WITHIN the clip
              SELECT task_id, COUNT(*) AS posts_matched,
                     SUM(views) AS views, COUNT(views) AS views_reported,
                     SUM(impressions) AS impressions,
                     COUNT(impressions) AS impressions_reported
              FROM (SELECT task_id, post_id, MAX(views) AS views,
                           MAX(impressions) AS impressions
                    FROM matched GROUP BY task_id, post_id)
              GROUP BY task_id
            ) pm ON pm.task_id = b.task_id
            ORDER BY posts_matched DESC, posts_published DESC, b.title
            """, [task_id]).fetchall()

        clips = []
        for r in clip_rows:
            clips.append({
                "task_id": r["task_id"],
                "title": r["title"],
                "type": clip_type(r["title"]),
                "status": r["status"],
                "origin": r["origin"],
                "created_by": r["created_by"],
                "clickup_url": r["clickup_url"],
                "platforms": sorted(set((r["platforms"] or "").split(","))) if r["platforms"] else [],
                "posts_published": r["posts_published"],
                "posts_matched": r["posts_matched"],
                "views": int(r["views"]) if r["views"] is not None else None,
                "views_reported": r["views_reported"],
                "impressions": int(r["impressions"]) if r["impressions"] is not None else None,
                "impressions_reported": r["impressions_reported"],
            })
        return {"ready": True, "event": _event_dict(row, ev_status_counts), "clips": clips}

"""A.I.R. ↔ Pulse candidate-corpus coverage — the measurement that sizes link recovery.

THE QUESTION THIS ANSWERS
-------------------------
Pulse's matcher can only ever find a published post that exists in OUR `posts`
table. That table is fed by Sprout on a 90-day rolling window (ingest/sprout.py
DEFAULT_DAYS), and its observed floor is 2026-03-10 — a ticket whose post
published before that has no right-hand side, so no matcher improvement can
reach it.

A.I.R. is a different corpus. It pulls owned accounts through NATIVE platform
APIs with arbitrary since/until bounds (fetch_meta.py fetch_fb_page_posts takes
since_ts/until_ts; `--days 90` is a default, not a ceiling), so for owned
accounts it can reach back further than Sprout's rolling window.

`ingest/air_meta.py` already reads A.I.R.'s Postgres — but ONLY as a metrics
overlay: it matches A.I.R. rows onto posts we ALREADY have and writes into
`post_metrics`. It never inserts a post. So every post A.I.R. holds that Sprout
never carried is invisible to the matcher.

This endpoint measures that gap before anyone builds against it. Two numbers
decide the link-recovery project:

  1. FLOOR    — does A.I.R.'s history start earlier than ours, and by how much?
  2. DELTA    — how many A.I.R. posts carry a key our `posts` table does not?

If the delta is material, the fix is not a better matcher. It is promoting
air_meta from a metrics overlay to a CANDIDATE SOURCE — an extension of a reader
that already exists and already holds the DSN.

READ-ONLY on both sides: `PRAGMA query_only` locally, `set_session(readonly=True)`
on A.I.R.'s Postgres. Writes nothing anywhere.

SAFE NO-OP: returns `available: false` with a reason when `AIR_DATABASE_URL` is
unset or psycopg2 is missing, matching air_meta.py's contract — a diagnostic must
never be the thing that takes a page down.
"""
from __future__ import annotations

import os
from collections import Counter
from typing import Callable, Optional

from fastapi import FastAPI, Query

# A.I.R. stores platform as short codes, not full names. air_meta.py learned this
# the hard way — a full-name filter matched nothing and Path A silently never
# landed a row. Accept both spellings, for every platform we track.
_PLAT_MAP = {
    "fb": "facebook", "facebook": "facebook",
    "ig": "instagram", "instagram": "instagram",
    "tt": "tiktok", "tiktok": "tiktok",
    "yt": "youtube", "youtube": "youtube",
    "th": "threads", "threads": "threads",
    "x": "x", "twitter": "x",
    "li": "linkedin", "linkedin": "linkedin",
}

MAX_ROWS = 400_000


def _air_dsn() -> str:
    return (os.environ.get("AIR_DATABASE_URL") or "").strip()


def attach(app: FastAPI, db_conn: Callable, post_key: Callable) -> None:

    @app.get("/api/diag/air-coverage")
    def air_coverage(
        source: str = Query(
            "all",
            description="A.I.R. `source` filter: 'native' (platform APIs — the rows "
                        "Sprout may not have), 'sprout' (A.I.R.'s own Sprout mirror), "
                        "or 'all'.",
        ),
        since: Optional[str] = Query(
            None, description="Only A.I.R. posts published on/after this ISO date."
        ),
        sample: int = Query(
            25, ge=0, le=500,
            description="How many example A.I.R.-only posts to return per platform.",
        ),
    ) -> dict:
        """Floor + delta between A.I.R.'s post corpus and ours.

        Both sides are reduced through the SAME `post_key()` the matcher uses, so
        'A.I.R. has it, we don't' means exactly what the matcher would mean by it.
        Rows A.I.R. holds whose URL post_key() abstains on (opaque FB forms) are
        reported separately — they are neither a match nor a clean miss, and
        folding them into either bucket would misstate the opportunity.
        """
        dsn = _air_dsn()
        if not dsn:
            return {"available": False, "reason": "AIR_DATABASE_URL is not set"}
        try:
            import psycopg2  # noqa: PLC0415 — optional path, mirrors air_meta.py
            import psycopg2.extras
        except ImportError:
            return {"available": False, "reason": "psycopg2 is not installed"}

        where = ["post_id IS NOT NULL"]
        params: list = []
        if source and source.lower() != "all":
            where.append("lower(source) = %s")
            params.append(source.lower())
        if since:
            where.append("published_at >= %s")
            params.append(since)
        clause = " AND ".join(where)

        air_rows: list[dict] = []
        floors: dict = {}
        try:
            conn = psycopg2.connect(dsn, connect_timeout=15)
        except Exception as exc:  # noqa: BLE001 — surface the reason, never 500 a diagnostic
            return {"available": False, "reason": f"A.I.R. connection failed: {exc.__class__.__name__}"}
        try:
            conn.set_session(readonly=True, autocommit=True)
            with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
                # The floor question, answered by aggregate rather than by scanning.
                cur.execute(
                    f"SELECT lower(platform) AS platform, MIN(published_at) AS earliest,"
                    f" MAX(published_at) AS latest, COUNT(*) AS n"
                    f" FROM post_performance WHERE {clause} GROUP BY 1 ORDER BY 1",
                    params,
                )
                for r in cur.fetchall():
                    plat = _PLAT_MAP.get((r["platform"] or "").lower(), r["platform"])
                    f = floors.setdefault(plat, {"earliest": None, "latest": None, "air_rows": 0})
                    e, l = r["earliest"], r["latest"]
                    if e and (f["earliest"] is None or str(e) < f["earliest"]):
                        f["earliest"] = str(e)
                    if l and (f["latest"] is None or str(l) > f["latest"]):
                        f["latest"] = str(l)
                    f["air_rows"] += int(r["n"] or 0)

                cur.execute(
                    f"SELECT lower(platform) AS platform, post_id, post_url, published_at"
                    f" FROM post_performance WHERE {clause} LIMIT {MAX_ROWS}",
                    params,
                )
                air_rows = [dict(r) for r in cur.fetchall()]
        finally:
            conn.close()

        # Our side, reduced through the same key. `ours_meta` keeps enough of each
        # row to DESCRIBE the ones A.I.R. does not have, because a bare count of
        # "Pulse-only" is the kind of loose end nobody can act on — the whole
        # point of this diagnostic is that both directions are enumerable.
        ours: set = set()
        ours_meta: dict = {}
        our_floor: dict = {}
        with db_conn() as c:
            for plat, perma, pub, fmt, handle, src, pid in c.execute(
                "SELECT platform, permalink, published_at, post_format, handle, source, post_id"
                " FROM posts WHERE permalink IS NOT NULL"
            ):
                k = post_key(perma)
                if k:
                    ours.add((plat, k))
                    ours_meta.setdefault((plat, k), {
                        "post_id": pid, "handle": handle, "post_format": fmt,
                        "source": src, "published_at": pub, "permalink": perma,
                    })
                if pub:
                    cur_min = our_floor.get(plat)
                    if cur_min is None or pub < cur_min:
                        our_floor[plat] = pub

        only_air = Counter()
        both = Counter()
        unkeyable = Counter()
        by_month = Counter()
        samples: dict = {}
        for r in air_rows:
            plat = _PLAT_MAP.get((r.get("platform") or "").lower())
            if not plat:
                continue
            key = post_key(r.get("post_url")) if r.get("post_url") else None
            if key is None:
                # post_key abstained (opaque FB pfbid / share slug). Not a miss and
                # not a match — counted on its own so neither number is inflated.
                unkeyable[plat] += 1
                continue
            if (plat, key) in ours:
                both[plat] += 1
            else:
                only_air[plat] += 1
                month = str(r.get("published_at") or "")[:7]
                if month:
                    by_month[month] += 1
                if sample and len(samples.setdefault(plat, [])) < sample:
                    samples[plat].append({
                        "post_id": str(r.get("post_id")),
                        "post_url": r.get("post_url"),
                        "published_at": str(r.get("published_at") or ""),
                        "post_key": key,
                    })

        # THE OTHER DIRECTION: keyed rows WE hold that A.I.R. does not. Small by
        # design — if it is not small, Pulse is carrying a population A.I.R.
        # cannot reconcile, which is the condition Gate 4 must not close over.
        air_keys = set()
        for r in air_rows:
            pl = _PLAT_MAP.get((r.get("platform") or "").lower())
            if not pl:
                continue
            k = post_key(r.get("post_url")) if r.get("post_url") else None
            if k:
                air_keys.add((pl, k))
        only_ours = [dict(ours_meta[k], platform=k[0], post_key=k[1])
                     for k in (ours - air_keys) if k in ours_meta]
        vo_by = Counter()
        vo_fmt = Counter()
        vo_src = Counter()
        vo_year = Counter()
        for r in only_ours:
            vo_by[r["platform"]] += 1
            vo_fmt[r["post_format"] or "(none)"] += 1
            vo_src[r["source"] or "(none)"] += 1
            vo_year[str(r["published_at"] or "")[:4] or "(none)"] += 1
        pulse_only = {
            "count": len(only_ours),
            "by_platform": dict(vo_by.most_common()),
            "by_format": dict(vo_fmt.most_common()),
            "by_source": dict(vo_src.most_common()),
            "by_year": dict(sorted(vo_year.items())),
            "samples": sorted(only_ours,
                              key=lambda r: str(r.get("published_at") or ""),
                              reverse=True)[:sample or 10],
        }

        platforms = sorted(set(list(floors) + list(only_air) + list(both)))
        per_platform = {
            p: {
                "air_rows": floors.get(p, {}).get("air_rows", 0),
                "air_earliest": floors.get(p, {}).get("earliest"),
                "air_latest": floors.get(p, {}).get("latest"),
                "pulse_earliest": our_floor.get(p),
                "in_both": both.get(p, 0),
                "air_only": only_air.get(p, 0),
                "air_unkeyable": unkeyable.get(p, 0),
            }
            for p in platforms
        }

        return {
            "available": True,
            "source_filter": source,
            "since": since,
            "air_rows_scanned": len(air_rows),
            "air_scan_truncated": len(air_rows) >= MAX_ROWS,
            "pulse_keyed_posts": len(ours),
            "totals": {
                "in_both": sum(both.values()),
                "air_only": sum(only_air.values()),
                "air_unkeyable": sum(unkeyable.values()),
            },
            # THE headline: posts A.I.R. has, keyed cleanly, that our matcher cannot
            # currently see. If this is material, promote air_meta to a candidate source.
            "air_only_by_month": dict(sorted(by_month.items())),
            "per_platform": per_platform,
            "samples": samples,
            # The inverse, broken out: what WE hold that A.I.R. does not.
            "pulse_only": pulse_only,
        }


# --------------------------------------------------------------------------- #
# A.I.R.-as-post-source PREVIEW — the dry run, as a URL.
#
# `python -m ingest.air_posts --dry-run` answers this, but only where the
# PRODUCTION database is: run locally and it compares A.I.R. against an empty
# SQLite and cheerfully reports every row as new. Confidently wrong is worse
# than an error. This route runs the same code path inside the container that
# owns /data/attribution.db, so the numbers mean something.
#
# HARDCODED dry_run=True. There is no parameter that makes this write; the
# writing path stays with the CLI and the AIR_POSTS_ENABLED flag.
# --------------------------------------------------------------------------- #
def attach_preview(app: FastAPI) -> None:

    @app.get("/api/diag/air-posts-preview")
    def air_posts_preview(
        since: str = Query("2025-01-01", description="ISO date floor for A.I.R. rows."),
    ) -> dict:
        """What `ingest/air_posts.py` WOULD insert, without inserting anything."""
        from ingest import air_posts  # noqa: PLC0415 — optional psycopg2 path

        return air_posts.run(since=since, dry_run=True)

"""post_key collision diagnostics — what is blocking the dedup constraint.

`db/db.py:_backfill_post_key` creates a UNIQUE index over `posts.post_key`
scoped to metric-bearing sources (`sprout`, `air`), which is what makes promoting
A.I.R. to a post source safe: without it, an A.I.R. insert of a post Sprout
already holds forks into two rows, and `LATEST_METRICS_CTE` groups by `post_id`,
so both survive and every aggregate double-counts.

That index FAILS OPEN. If the live table already holds colliding keys it logs a
warning and falls back to a plain index rather than failing the deploy (the
entrypoint runs under `set -e`). Production hit exactly that on 2026-08-21:

    [post_key] WARNING: 1 duplicate key(s) across metric sources —
    unique index NOT created. Sample: x:2299999999999999005x2

This endpoint shows the offending ROWS, because the answer changes the design:
an ARTEFACT (one post ingested twice) means reconcile the rows and keep the
constraint; a LEGITIMATE pattern means the constraint is too strict and would
break the nightly sync. Guessing between those and forcing the index anyway is
how you turn a one-row anomaly into a recurring ingest failure.

WHAT IT ACTUALLY WAS (read 2026-08-21) — neither of the two cases anticipated:

    post_key x:2299999999999999005, 2 rows, ONE handle ("Founder Prime"),
    same permalink, same native_post_id, same published_at, 13 metric rows each:
        x:t:<id>   post_format TWEET
        x:rc:<id>  post_format RETWEET_COMMENT

Sprout classifies one X status under two formats and the ingest namespaces the
post_id accordingly. It is deliberate, and `api.EXCLUDED_FORMATS` already keeps
TWITTER_REPLY/RETWEET_COMMENT out of every default aggregate — so the pair never
double-counts anything displayed. The constraint was too strict; the index (and
this endpoint) now exempt those formats. See db/db.py:_backfill_post_key for why
scoping to (post_key, post_format) instead would have been actively worse.

READ-ONLY. Same auth gate as every other /api route.
"""
from __future__ import annotations

from typing import Callable

from fastapi import FastAPI, Query

# Sources whose rows carry post_metrics, and therefore the ones a duplicate
# actually double-counts. Mirrors the index predicate in db/db.py.
METRIC_SOURCES = ("sprout", "air")

# Formats the app already keeps out of every default aggregate
# (api.EXCLUDED_FORMATS). Sprout reports one X status under BOTH `TWEET` and
# `RETWEET_COMMENT`, so a pair under one key there is legitimate and never
# double-counts anything displayed — the unique index exempts them, and this
# endpoint must agree or its `index_blocked_by` count will disagree with reality.
EXCLUDED_FORMATS = ("TWITTER_REPLY", "RETWEET_COMMENT")
_FMT_OK = ("post_format IS NULL OR post_format NOT IN "
           "('" + "','".join(EXCLUDED_FORMATS) + "')")

MAX_GROUPS = 200


def attach(app: FastAPI, db_conn: Callable) -> None:

    @app.get("/api/diag/post-key-dupes")
    def post_key_dupes(
        scope: str = Query(
            "metric",
            description="'metric' = only sources the unique index covers (the ones that "
                        "block it). 'all' = every source, including the ClickUp link rows "
                        "that share a key with their Sprout post BY DESIGN.",
        ),
        limit: int = Query(50, ge=1, le=MAX_GROUPS),
    ) -> dict:
        """Every post_key held by more than one row, with the rows themselves.

        `index_blocked` is the number that matters: while it is non-zero the
        unique index cannot be created and A.I.R.-as-a-post-source is unsafe.
        """
        src_filter = ""
        params: list = []
        if scope != "all":
            marks = ", ".join("?" for _ in METRIC_SOURCES)
            src_filter = f" AND source IN ({marks}) AND ({_FMT_OK})"
            params = list(METRIC_SOURCES)

        with db_conn() as conn:
            # Does the constraint exist yet? The whole point of the endpoint is to
            # explain its ABSENCE, so report it rather than leaving it inferred.
            idx = conn.execute(
                "SELECT name FROM sqlite_master WHERE type='index' "
                "AND name='uq_posts_post_key_metric_src'"
            ).fetchone()

            groups = conn.execute(
                f"""
                SELECT post_key, COUNT(*) AS n
                FROM posts
                WHERE post_key IS NOT NULL{src_filter}
                GROUP BY post_key HAVING n > 1
                ORDER BY n DESC, post_key
                LIMIT ?
                """,
                params + [limit],
            ).fetchall()

            out = []
            for g in groups:
                rows = conn.execute(
                    f"""
                    SELECT p.post_id, p.source, p.platform, p.handle, p.handle_type,
                           p.post_format, p.permalink, p.native_post_id, p.published_at,
                           p.ingested_at, p.content_id,
                           (SELECT COUNT(*) FROM post_metrics m WHERE m.post_id = p.post_id)
                               AS metric_rows,
                           (SELECT GROUP_CONCAT(DISTINCT m.source_system)
                              FROM post_metrics m WHERE m.post_id = p.post_id)
                               AS metric_sources
                    FROM posts p
                    WHERE p.post_key = ?{src_filter}
                    ORDER BY p.source, p.post_id
                    """,
                    [g["post_key"]] + params,
                ).fetchall()
                rows = [dict(r) for r in rows]
                permalinks = {r["permalink"] for r in rows}
                handles = {r["handle"] for r in rows if r["handle"]}
                out.append({
                    "post_key": g["post_key"],
                    "row_count": g["n"],
                    # The discriminator. Same permalink + same handle = one post
                    # ingested twice (an artefact). Differing handles = Sprout
                    # reporting one status under two profiles, which would make the
                    # constraint too strict rather than the data wrong.
                    "same_permalink": len(permalinks) == 1,
                    "distinct_handles": sorted(handles),
                    "carries_metrics": sum(1 for r in rows if r["metric_rows"]),
                    "rows": rows,
                })

            blocked = conn.execute(
                f"""
                SELECT COUNT(*) FROM (
                  SELECT post_key FROM posts
                  WHERE post_key IS NOT NULL AND source IN (?, ?)
                    AND ({_FMT_OK})
                  GROUP BY post_key HAVING COUNT(*) > 1
                )
                """,
                METRIC_SOURCES,
            ).fetchone()[0]

            keyed = conn.execute(
                "SELECT COUNT(*) FROM posts WHERE post_key IS NOT NULL"
            ).fetchone()[0]
            unkeyed = conn.execute(
                "SELECT COUNT(*) FROM posts WHERE post_key IS NULL AND permalink IS NOT NULL"
            ).fetchone()[0]

        return {
            "unique_index_present": idx is not None,
            "index_blocked_by": blocked,
            "safe_to_enable_air_posts": idx is not None and blocked == 0,
            "keyed_posts": keyed,
            "unkeyed_with_permalink": unkeyed,
            "scope": scope,
            "group_count": len(out),
            "groups": out,
        }

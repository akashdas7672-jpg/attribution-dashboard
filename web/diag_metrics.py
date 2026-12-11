"""Metric coverage — NULL is not zero, and the difference is the whole point.

WHY THIS EXISTS
---------------
`web/effective.py` substitutes impressions for views on static formats, on the
strength of a 2026-06-11 measurement quoted in its docstring ("3,002/3,157
FACEBOOK_POST impressions-no-views"). That number was never reproducible: the
query that produced it does not live in the repo, so its predicate — impressions
present and views absent? both absent? both explicitly zero? — could only be
inferred from prose. A substitution rule resting on an unreproducible count is
exactly the shape of thing that silently rots.

More importantly, the prose collapses three states the system must keep apart:

    measured_nonzero  a source returned a value > 0.
    measured_zero     a source returned 0. The post really did get no exposure.
    unmeasured        NO source has a value. NULL. We do not know.

`measured_zero` and `unmeasured` are not the same fact and must never be summed
as if they were. A post that genuinely reached nobody SHOULD drag an average
down; a post nobody ever measured must not — it should shrink the denominator
instead. Coalescing NULL to 0 anywhere in an aggregate silently converts "we
never got data" into "it performed terribly", and the more coverage gaps a
handle has, the worse its editor looks. That is a determinism defect, not a
display preference.

WHAT THIS ENDPOINT ANSWERS
--------------------------
Per (platform, post_format), and per metric family, the exact split across
those three states — plus, for each post, which SOURCES contributed. That makes
four questions answerable from data instead of from a docstring:

  1. How many posts read blank today, and is it because the number is missing
     (fixable by substitution) or because it is genuinely zero (not fixable,
     and not broken)?
  2. Which posts have NO source at all — the set where A.I.R. is not merely a
     better number but the ONLY possible number?
  3. Where Sprout and A.I.R. both have a value, how far apart are they? (The
     like-for-like question, per family, reproducible on demand.)
  4. Does adding a format to STATIC_VIEW_FORMATS actually recover posts, and
     how many — measured before the change, not asserted after it.

READ-ONLY. No writes, no mutation, same auth gate as every other /api route.
"""
from __future__ import annotations

from typing import Callable

from fastapi import FastAPI, Query

# Formats the app keeps out of every default aggregate (api.EXCLUDED_FORMATS).
# Mirrored rather than imported: web/api.py imports THIS module, and a cycle
# would be a deploy-time crash for a diagnostic.
EXCLUDED_FORMATS = ("TWITTER_REPLY", "RETWEET_COMMENT")

# Sources whose rows are SUPPOSED to carry metrics. ClickUp mirror rows are not:
# ingest/clickup.py banks one per ticket to hold the Live Link, and it never has
# a post_metrics row. Counting them made 795 Facebook rows read as `dark` —
# "nobody measured this" — when the honest reading is "this is not a measurable
# object". They are reported separately as `non_metric_rows` instead.
METRIC_SOURCES = ("sprout", "air")

# The metric families worth splitting. views/impressions are the primary pair
# (the north-star KPI and its non-video counterpart); the rest ride along so a
# coverage gap in any of them is visible without a second endpoint.
FAMILIES = ("views", "impressions", "reach", "likes", "comments", "shares", "saves")

MAX_ROWS = 500


def _state_sql(col: str, prefix: str) -> str:
    """The three-state split for one metric family, as SUM(CASE) columns.

    Deliberately distinguishes NULL from 0 at the SQL level rather than in
    Python, so the counts cannot be flattened by a COALESCE upstream.
    """
    return (
        f"SUM(CASE WHEN lm.{col} IS NULL THEN 1 ELSE 0 END) AS {prefix}_unmeasured, "
        f"SUM(CASE WHEN lm.{col} = 0 THEN 1 ELSE 0 END) AS {prefix}_measured_zero, "
        f"SUM(CASE WHEN lm.{col} > 0 THEN 1 ELSE 0 END) AS {prefix}_measured_nonzero"
    )


def attach(app: FastAPI, db_conn: Callable, latest_metrics_cte: str) -> None:

    @app.get("/api/diag/metric-coverage")
    def metric_coverage(
        platform: str = Query("", description="Filter to one platform. Empty = all."),
        include_excluded: bool = Query(
            False,
            description="Include TWITTER_REPLY / RETWEET_COMMENT, which every "
                        "default aggregate excludes.",
        ),
    ) -> dict:
        """Per (platform, post_format): unmeasured vs measured-zero vs measured-nonzero.

        `substitutable` is the number the effective-views rule acts on: posts with
        NO views but a real impressions figure. `dark` is its complement and the
        one that matters more — posts where NEITHER family has a value from ANY
        source, so no substitution can help and A.I.R. is the only way the number
        ever appears.
        """
        marks_src = ", ".join("?" for _ in METRIC_SOURCES)
        where = [f"p.source IN ({marks_src})"]
        params: list = list(METRIC_SOURCES)
        if platform:
            where.append("lower(p.platform) = lower(?)")
            params.append(platform)
        if not include_excluded:
            marks = ", ".join("?" for _ in EXCLUDED_FORMATS)
            where.append(f"(p.post_format IS NULL OR p.post_format NOT IN ({marks}))")
            params.extend(EXCLUDED_FORMATS)
        w = " AND ".join(where)

        states = ", ".join(_state_sql(f, f) for f in FAMILIES)

        with db_conn() as conn:
            rows = conn.execute(
                f"""
                {latest_metrics_cte}
                SELECT p.platform, p.post_format, COUNT(*) AS posts, {states},
                       SUM(CASE WHEN COALESCE(lm.views, 0) = 0
                                 AND lm.impressions > 0 THEN 1 ELSE 0 END)
                           AS substitutable,
                       SUM(CASE WHEN lm.views IS NULL AND lm.impressions IS NULL
                                THEN 1 ELSE 0 END) AS dark,
                       SUM(CASE WHEN lm.views = 0 AND lm.impressions = 0
                                THEN 1 ELSE 0 END) AS true_zero,
                       SUM(CASE WHEN lm.post_id IS NULL THEN 1 ELSE 0 END)
                           AS no_metric_row
                FROM posts p
                LEFT JOIN lm ON lm.post_id = p.post_id
                WHERE {w}
                GROUP BY p.platform, p.post_format
                ORDER BY posts DESC
                LIMIT {MAX_ROWS}
                """,
                params,
            ).fetchall()

            # Which source_systems actually supply each family. Answers "is A.I.R.
            # the SOLE support here, or a second opinion?" — the distinction that
            # decides whether a coverage gap is closable at all.
            # EVERY column here is at POST grain. The first version counted
            # `posts` with COUNT(DISTINCT post_id) but the rest with a raw
            # SUM(CASE) over post_metrics — which is SNAPSHOT grain, one row per
            # capture per source. Facebook read `sprout: posts 13,636,
            # views_nonzero 256,030`, a ratio of 19:1 that looked like a metric
            # and was an artefact of counting different things in one row.
            by_source = conn.execute(
                f"""
                SELECT p.platform, m.source_system,
                       COUNT(DISTINCT m.post_id) AS posts,
                       COUNT(DISTINCT CASE WHEN m.views > 0 THEN m.post_id END)
                           AS posts_with_views,
                       COUNT(DISTINCT CASE WHEN m.impressions > 0 THEN m.post_id END)
                           AS posts_with_impressions,
                       COUNT(*) AS metric_rows
                FROM post_metrics m
                JOIN posts p ON p.post_id = m.post_id
                WHERE {w.replace('lm.', 'm.')}
                GROUP BY p.platform, m.source_system
                ORDER BY posts DESC
                """,
                params,
            ).fetchall()

        # What was excluded, so the scope is stated rather than implied.
        with db_conn() as conn2:
            nonmetric = conn2.execute(
                f"SELECT p.source, COUNT(*) AS n FROM posts p "
                f"WHERE p.source NOT IN ({marks_src}) "
                f"{'AND lower(p.platform) = lower(?)' if platform else ''} "
                f"GROUP BY p.source ORDER BY n DESC",
                list(METRIC_SOURCES) + ([platform] if platform else []),
            ).fetchall()

        out = [dict(r) for r in rows]
        totals: dict = {"posts": 0, "substitutable": 0, "dark": 0, "true_zero": 0}
        for r in out:
            for k in totals:
                totals[k] += r[k] or 0
        return {
            "platform": platform or "(all)",
            "excluded_formats_included": include_excluded,
            "totals": totals,
            "by_format": out,
            "by_source": [dict(r) for r in by_source],
            "metric_sources": list(METRIC_SOURCES),
            "non_metric_rows": {
                "rows": [dict(r) for r in nonmetric],
                "note": "posts rows from sources that never carry metrics — the "
                        "ClickUp mirror row banked per ticket to hold its Live "
                        "Link. Excluded from the coverage split above; counting "
                        "them reported 795 Facebook rows as 'dark'.",
            },
            "legend": {
                "unmeasured": "NULL — no source has a value. NOT zero.",
                "measured_zero": "0 — a source explicitly reported no exposure.",
                "measured_nonzero": "> 0.",
                "substitutable": "no views but real impressions — effective-views "
                                 "substitution recovers these.",
                "dark": "neither views nor impressions from any source — no "
                        "substitution can help; needs a source that has the data.",
                "true_zero": "both families explicitly 0 — legitimately no exposure, "
                             "and correctly displayed as 0 rather than blank.",
            },
        }

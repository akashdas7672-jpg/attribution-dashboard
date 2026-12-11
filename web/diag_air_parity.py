"""A.I.R. parity — what per-editor numbers do when A.I.R.'s metrics replace Sprout's.

Gate 2 of the clean-up (docs/LIVE-LINK-MATCHER-2026-08-24.md §14.2): ingest/air_replica
runs beside the old writers, and THIS report decides whether the old ones can go. It
runs the product's OWN editor matcher (web.api._editor_match_cte, the post_key bridge
from a credit's Live Link to the metric-bearing post) three times, changing only which
metric sources feed the `lm` CTE:

    current      every source, as the product serves today (Sprout + Meta overlay + A.I.R.)
    air_only     A.I.R.'s sources only ('air' current state, 'air_daily' lifetime views)
    without_air  everything but A.I.R.'s — what the product showed before the replica

Per editor: linked posts and effective views under each mode, and the deltas. Plus
coverage: of the posts the matcher links today, how many carry ANY A.I.R. metric —
the gap A.I.R. must close (or that must be accepted) before Sprout's rows are deleted.

READ-ONLY. No writes, no network. A diagnosis for the operator, not a UI surface.
"""
from __future__ import annotations

from typing import Callable

from fastapi import FastAPI

from web.post_key import post_key

AIR_SOURCES = ("air", "air_daily")

MODES = {
    "current": {},
    "air_only": {"sources": AIR_SOURCES},
    "without_air": {"exclude": AIR_SOURCES},
}


def attach(app: FastAPI, db_conn: Callable, latest_metrics_cte: Callable,
           editor_match_cte: Callable) -> None:

    def _totals(conn, mode: dict) -> dict:
        sql = (latest_metrics_cte(**mode) + "," + editor_match_cte("lm.post_id IS NOT NULL") +
               " SELECT m.person_id, pe.display_name, COUNT(DISTINCT m.post_id) AS linked_posts, "
               "        SUM(COALESCE(m.views, 0)) AS views "
               " FROM matched m JOIN people pe ON pe.person_id = m.person_id "
               " GROUP BY m.person_id, pe.display_name")
        return {r["person_id"]: {"name": r["display_name"], "linked_posts": r["linked_posts"],
                                 "views": r["views"]} for r in conn.execute(sql)}

    @app.get("/api/diag/air-parity")
    def air_parity() -> dict:
        with db_conn() as conn:
            # The matcher's post_key() SQL function, registered exactly as /api/editors does.
            conn.create_function("post_key", 1, post_key, deterministic=True)
            per_mode = {name: _totals(conn, mode) for name, mode in MODES.items()}
            # Coverage of today's linked posts by A.I.R.'s metrics.
            linked_sql = (latest_metrics_cte() + "," + editor_match_cte("lm.post_id IS NOT NULL") +
                          " SELECT DISTINCT post_id FROM matched")
            linked = {r["post_id"] for r in conn.execute(linked_sql)}
            with_air = set()
            if linked:
                marks = ",".join("?" * len(linked))
                with_air = {r[0] for r in conn.execute(
                    f"SELECT DISTINCT post_id FROM post_metrics WHERE source_system IN ('air','air_daily') "
                    f"AND post_id IN ({marks})", list(linked))}
            uncovered = []
            gap = sorted(linked - with_air)
            if gap:
                marks = ",".join("?" * len(gap[:200]))
                uncovered = [dict(r) for r in conn.execute(
                    f"SELECT post_id, platform, handle, source, substr(published_at,1,10) AS published, permalink "
                    f"FROM posts WHERE post_id IN ({marks}) ORDER BY platform, published_at", gap[:200])]
            sources = [tuple(r) for r in conn.execute(
                "SELECT source_system, COUNT(*), COUNT(DISTINCT post_id) FROM post_metrics GROUP BY 1 ORDER BY 1")]
            replica = [tuple(r) for r in conn.execute(
                "SELECT source, COUNT(*) FROM posts WHERE source IN ('sprout','air','kliper','clickup') GROUP BY 1 ORDER BY 1")]
        people = sorted(set().union(*[set(m) for m in per_mode.values()]))
        rows = []
        for pid in people:
            cur = per_mode["current"].get(pid, {})
            air = per_mode["air_only"].get(pid, {})
            wo = per_mode["without_air"].get(pid, {})
            name = cur.get("name") or air.get("name") or wo.get("name")
            rows.append({
                "person_id": pid, "name": name,
                "linked_posts": {"current": cur.get("linked_posts", 0), "air_only": air.get("linked_posts", 0),
                                 "without_air": wo.get("linked_posts", 0)},
                "views": {"current": cur.get("views", 0), "air_only": air.get("views", 0),
                          "without_air": wo.get("views", 0)},
                "views_delta_air_vs_without": (air.get("views", 0) or 0) - (wo.get("views", 0) or 0),
            })
        rows.sort(key=lambda r: -(r["views"]["current"] or 0))
        return {
            "READ_ONLY": "measures; writes nothing",
            "modes": {k: (v or "all sources") for k, v in MODES.items()},
            "coverage": {"linked_posts_today": len(linked), "with_air_metrics": len(with_air),
                         "without_air_metrics": len(linked - with_air),
                         # the gap, NAMED (first 200): posts to add to A.I.R., never a reason to keep Sprout rows
                         "uncovered": uncovered},
            "metric_sources": [{"source_system": s, "rows": n, "posts": p} for s, n, p in sources],
            "post_rows_by_source": [{"source": s, "rows": n} for s, n in replica],
            "totals": {m: {"linked_posts": sum(v.get("linked_posts", 0) or 0 for v in per_mode[m].values()),
                           "views": sum(v.get("views", 0) or 0 for v in per_mode[m].values())} for m in MODES},
            "editors": rows,
        }

"""Ticket-close to post-publish lag — is A.I.R.'s 30-minute window worth anything?

`matcher/ticket_adapter` sends NO timestamp for the ticket side, and this
endpoint is the measurement behind that. `went_live_at` is `ms_to_iso(ClickUp date_done)`, and
ClickUp sets `date_done` when an EDITOR MARKED THE TICKET, not when the platform
published the post. Those coincide only if editors close tickets as they post.
If they close in end-of-day batches, the lag is hours and A.I.R.'s 30-minute
ramp (link_posts.py:106, `_TIME_PROXIMITY_MIN_MINUTES`) captures nothing.

Rather than guess, measure: every ticket ALREADY linked to a post is a labelled
pair whose true answer is known. This endpoint reports the distribution of
|went_live_at - published_at| over all of them.

THE JOIN IS NOT content_id, AND THE FIRST VERSION OF THIS FILE GOT IT WRONG.
A ClickUp ticket ALSO owns a mirror row in `posts` with source='clickup', and
ingest/clickup.py:914 sets that row's `published_at` to the ticket's own
`went_live_at`. Joining `posts ON posts.content_id = content.content_id`
therefore compares went_live_at to ITSELF: the first run returned 828 pairs at
exactly 0.0 minutes, 100% inside every bucket, `by_source: {"clickup": 828}` —
a perfect result that measured nothing.

The real pairing bridges the mirror row to the metric-bearing row through
`post_key`, which is what makes a ClickUp Live Link and a Sprout permalink
resolve to the same post despite differing URL forms (?hl=en suffixes,
m.facebook story_fbid vs /reel/). So: content -> its clickup mirror (for the
key) -> the sprout/air row carrying the same key. `source='clickup'` is excluded
from the measured side by construction, and `self_paired_excluded` reports how
many mirror rows were skipped so the exclusion is visible rather than implied.

HOW TO READ IT
--------------
  `within_30m` is the share of genuine pairs the signal can fire on AT ALL.
  Near zero -> the bonus is dead weight for ticket->post and should be dropped
  from the composite rather than left to look wired.
  Substantial -> it is a real corroborator and the window is calibrated for us,
  not just for A.I.R.'s post<->post case.
  `median_minutes` says which way to move the window if it is worth moving.

  NEGATIVE lag (ticket closed BEFORE the post went live) is reported separately.
  It is not noise: it means the editor closed on schedule-and-forget, and the
  absolute-value view would hide the asymmetry.

READ-ONLY.
"""
from __future__ import annotations

from typing import Callable

from fastapi import FastAPI, Query

# Bucket edges in minutes. The first is A.I.R.'s own window, so the answer to
# "does the transcribed constant fit our data" is the first row of the table.
BUCKETS = (5, 15, 30, 60, 120, 360, 720, 1440, 4320)

MAX_SAMPLE = 20000


def attach(app: FastAPI, db_conn: Callable) -> None:

    @app.get("/api/diag/ticket-post-lag")
    def ticket_post_lag(
        status: str = Query("complete", description="Ticket status to measure."),
        limit: int = Query(MAX_SAMPLE, ge=1, le=MAX_SAMPLE),
    ) -> dict:
        """Distribution of ticket-close -> post-publish lag over LINKED pairs."""
        from web.vocab import status_sql  # noqa: PLC0415 — leaf module

        with db_conn() as conn:
            base_where = (
                f"c.origin = 'clickup' AND {status_sql('c.clickup_status', (status,))} "
                "AND c.went_live_at IS NOT NULL AND length(c.went_live_at) > 10"
            )
            rows = conn.execute(
                f"""
                SELECT c.content_id,
                       c.went_live_at,
                       p.published_at,
                       p.source,
                       p.post_id,
                       (julianday(replace(substr(p.published_at, 1, 19), 'T', ' '))
                        - julianday(replace(substr(c.went_live_at, 1, 19), 'T', ' ')))
                       * 1440.0 AS lag_minutes
                FROM content c
                JOIN posts cu ON cu.content_id = c.content_id
                             AND cu.source = 'clickup'
                             AND cu.post_key IS NOT NULL
                JOIN posts p ON p.post_key = cu.post_key
                            AND p.source IN ('sprout', 'air')
                WHERE {base_where}
                  AND p.published_at IS NOT NULL
                  AND length(p.published_at) > 10
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
            # How many tickets have ONLY their own mirror row and no metric-bearing
            # partner. Reported, because "the ticket is linked" and "we can measure
            # its lag" are different facts and the first version conflated them.
            self_only = conn.execute(
                f"""
                SELECT COUNT(*) FROM content c
                WHERE {base_where}
                  AND EXISTS (SELECT 1 FROM posts cu WHERE cu.content_id = c.content_id
                                AND cu.source = 'clickup')
                  AND NOT EXISTS (
                      SELECT 1 FROM posts cu2
                      JOIN posts p2 ON p2.post_key = cu2.post_key
                                   AND p2.source IN ('sprout', 'air')
                      WHERE cu2.content_id = c.content_id AND cu2.source = 'clickup'
                        AND cu2.post_key IS NOT NULL)
                """
            ).fetchone()[0]

        lags = [r["lag_minutes"] for r in rows if r["lag_minutes"] is not None]
        n = len(lags)
        if not n:
            return {"status": status, "pairs": 0,
                    "self_paired_excluded": {"n": self_only},
                    "note": "no ticket bridges through post_key to a sprout/air post "
                            "carrying a published_at — the signal cannot be evaluated "
                            "yet. A non-zero self_paired_excluded means the tickets "
                            "ARE linked, just not to a metric-bearing row."}

        absl = sorted(abs(x) for x in lags)

        def pct(p: float) -> float:
            return round(absl[min(n - 1, int(p * n))], 1)

        within = {}
        for b in BUCKETS:
            hits = sum(1 for x in absl if x <= b)
            within[f"within_{b}m"] = {"n": hits, "share": round(hits / n, 4)}

        ahead = sum(1 for x in lags if x < 0)
        return {
            "status": status,
            "pairs": n,
            "air_window_minutes": 30,
            "verdict_key": "within_30m.share — the fraction of genuine pairs the "
                           "proximity bonus can fire on at all",
            "within": within,
            "median_minutes": pct(0.50),
            "p25_minutes": pct(0.25),
            "p75_minutes": pct(0.75),
            "p90_minutes": pct(0.90),
            "max_minutes": round(absl[-1], 1),
            "post_published_BEFORE_ticket_closed": {
                "n": ahead, "share": round(ahead / n, 4),
                "note": "editor closed the ticket after the post went live — the "
                        "expected direction",
            },
            "post_published_AFTER_ticket_closed": {
                "n": n - ahead, "share": round((n - ahead) / n, 4),
                "note": "editor closed on schedule-and-forget; the absolute-value "
                        "view would hide this asymmetry",
            },
            "self_paired_excluded": {
                "n": self_only,
                "note": "tickets whose only posts row is their own ClickUp mirror "
                        "(published_at == went_live_at by construction, "
                        "ingest/clickup.py:914). Measuring these would return a "
                        "perfect 0.0 lag that means nothing.",
            },
            "by_source": _by_source(rows),
        }


def _by_source(rows) -> dict:
    out: dict = {}
    for r in rows:
        if r["lag_minutes"] is None:
            continue
        k = r["source"] or "(none)"
        b = out.setdefault(k, {"n": 0, "within_30m": 0})
        b["n"] += 1
        if abs(r["lag_minutes"]) <= 30:
            b["within_30m"] += 1
    for b in out.values():
        b["share_within_30m"] = round(b["within_30m"] / b["n"], 4) if b["n"] else 0.0
    return out

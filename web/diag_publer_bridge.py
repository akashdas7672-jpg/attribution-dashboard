"""Can Publer's scheduling metadata resolve ticket -> post? — READ-ONLY census.

THE IDEA BEING TESTED (operator, 2026-09-26)
--------------------------------------------
A ticket is assigned to a person. Publer records which SEAT actually published a
given post, and Publer handles the bulk of FounderHQ posting. So the assignee and
the publisher agreeing is evidence — independent of caption text and independent
of the visual fingerprint, which matters because those are the only two signals
A.I.R. scores and 990 of 1,224 unlinked tickets are text-only.

But `publer_posts` carries something stronger than the seat: the SCHEDULED
CAPTION (`text`), the scheduled time, and the resulting `post_link`. That is a
potential EXACT bridge rather than a score —

    ticket --caption--> publer_post --post_link--> our post --> A.I.R. identity

where the middle hop is an identity, not a guess. If the ticket's hook appears
in the caption someone actually scheduled, the post that caption became is known
outright.

WHAT THIS MEASURES, BEFORE ANYTHING IS BUILT
--------------------------------------------
Whether that bridge has any load-bearing capacity:
  * does publer_posts have rows at all (PUBLER_API_TOKEN is set, but the source
    was scheduled by nothing until 2026-09-26);
  * how many carry a caption and a resolvable link;
  * how many resolve to a post we hold, and of those, how many are ALREADY
    ticket-linked (no value) versus NOT (the opportunity);
  * seat -> person coverage, since an unmapped seat attributes to nobody;
  * how many unlinked tickets have an assignee at all — the person signal is
    worthless without one on both sides.

Read-only. No network, no A.I.R. call, nothing written.
"""
from __future__ import annotations

from typing import Callable

from fastapi import FastAPI, Query


def _table_exists(conn, name: str) -> bool:
    return bool(conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone())


def attach(app: FastAPI, db_conn: Callable) -> None:
    @app.get("/api/diag/publer-bridge")
    def publer_bridge(samples: int = Query(5, ge=0, le=40)) -> dict:
        with db_conn() as conn:
            if not _table_exists(conn, "publer_posts"):
                return {"available": False, "note": "publer_posts table does not exist"}

            def one(sql, *p):
                r = conn.execute(sql, p).fetchone()
                return int(r[0] or 0) if r else 0

            total = one("SELECT COUNT(*) FROM publer_posts")
            if not total:
                return {"available": True, "publer_posts": 0,
                        "note": ("No Publer rows. PUBLER_API_TOKEN is set and the source is on "
                                 "the daily tick as of 2026-09-26, but it had never been "
                                 "scheduled — so this is 'has not run yet', not 'no data "
                                 "exists'. Re-read after a tick.")}

            published = one("SELECT COUNT(*) FROM publer_posts WHERE state LIKE 'published%'")
            # `source='sync'` is Publer's own history import, ALWAYS stamped with
            # the owner seat — its user is meaningless for attribution and every
            # consumer must skip it.
            real = one("SELECT COUNT(*) FROM publer_posts WHERE state LIKE 'published%' "
                       "AND COALESCE(source,'') <> 'sync'")
            with_text = one("SELECT COUNT(*) FROM publer_posts WHERE state LIKE 'published%' "
                            "AND COALESCE(source,'') <> 'sync' AND TRIM(COALESCE(text,'')) <> ''")
            with_link = one("SELECT COUNT(*) FROM publer_posts WHERE state LIKE 'published%' "
                            "AND COALESCE(source,'') <> 'sync' AND TRIM(COALESCE(post_link,'')) <> ''")

            linked = (one("SELECT COUNT(*) FROM publer_post_links")
                      if _table_exists(conn, "publer_post_links") else 0)

            attributed = attributable = 0
            by_method: dict = {}
            if _table_exists(conn, "post_attribution"):
                attributed = one("SELECT COUNT(*) FROM post_attribution")
                attributable = one("SELECT COUNT(*) FROM post_attribution WHERE person_id IS NOT NULL")
                by_method = {r[0]: r[1] for r in conn.execute(
                    "SELECT method, COUNT(*) FROM post_attribution GROUP BY method "
                    "ORDER BY COUNT(*) DESC")}

            # THE OPPORTUNITY: a Publer-resolved post that NO ticket links yet.
            opportunity = 0
            samples_out: list = []
            if _table_exists(conn, "publer_post_links"):
                opportunity = one(
                    """SELECT COUNT(DISTINCT l.post_id) FROM publer_post_links l
                       JOIN posts p ON p.post_id = l.post_id
                       WHERE p.post_key IS NOT NULL
                         AND p.post_key NOT IN (SELECT post_key FROM posts
                                                WHERE source='clickup' AND post_key IS NOT NULL)""")
                if samples:
                    samples_out = [dict(r) for r in conn.execute(
                        """SELECT pp.publer_id, pp.network, pp.user_name,
                                  substr(COALESCE(pp.text,''), 1, 90) AS caption,
                                  pp.scheduled_at
                           FROM publer_post_links l
                           JOIN publer_posts pp ON pp.publer_id = l.publer_id
                           JOIN posts p ON p.post_id = l.post_id
                           WHERE p.post_key IS NOT NULL
                             AND p.post_key NOT IN (SELECT post_key FROM posts
                                                    WHERE source='clickup' AND post_key IS NOT NULL)
                           LIMIT ?""", (samples,)).fetchall()]

            # The PERSON signal needs an assignee on the ticket side too.
            tickets_unlinked = one(
                """SELECT COUNT(*) FROM content c
                   WHERE c.clickup_status = 'complete'
                     AND NOT EXISTS (SELECT 1 FROM posts p
                                     WHERE p.content_id = c.content_id AND p.source='clickup')""")
            tickets_with_person = one(
                """SELECT COUNT(DISTINCT c.content_id) FROM content c
                   JOIN credits cr ON cr.content_id = c.content_id
                   WHERE c.clickup_status = 'complete'
                     AND NOT EXISTS (SELECT 1 FROM posts p
                                     WHERE p.content_id = c.content_id AND p.source='clickup')""")

        return {
            "READ_ONLY": "counts only; no network, no A.I.R. call, nothing written",
            "available": True,
            "publer_posts": {
                "total": total, "published": published,
                "published_excl_sync_import": real,
                "with_caption": with_text, "with_post_link": with_link,
            },
            "resolved_to_our_posts": linked,
            "post_attribution": {"rows": attributed, "with_person": attributable,
                                 "by_method": by_method},
            # The number that decides whether this is worth building.
            "publer_posts_no_ticket_links_yet": opportunity,
            "opportunity_samples": samples_out,
            "ticket_side": {"unlinked_complete": tickets_unlinked,
                            "of_those_with_a_credited_person": tickets_with_person},
            "note": ("`publer_posts_no_ticket_links_yet` is the population a Publer bridge "
                     "could newly resolve. If it is ~0 the bridge adds nothing the Live Link "
                     "does not already carry. The person signal additionally needs an "
                     "assignee on the TICKET side — see ticket_side."),
        }

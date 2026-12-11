"""Unlinked-ticket diagnostics — the read-only backing view for link recovery.

WHY THIS EXISTS
---------------
`/api/editor/{id}/posts` classifies a credited ticket as `needs_link` when the
canonical matcher finds no metric-bearing post for it. That label collapses TWO
materially different states (api.py's own docstring says so: "no Live Link, OR a
Live Link that matches no post at all"):

  * `absent`             — no Live Link anywhere on the ticket. Nobody has found
                           the published post yet. This is the hunt.
  * `present_unresolved` — a human ALREADY pasted a Live Link into ClickUp and
                           Pulse ingested it, but it never joined to a Sprout
                           post. These tickets do not need a link; they need the
                           link they already have to resolve.

Measured 2026-08-20: 1,957 `absent` vs 60 `present_unresolved`. The second group
is small but it is the one where an editor is right to say "I already did that",
so it must never be presented as the same work.

The worklist surface also withholds `platform`, `handle` and `date_done` on
unlinked rows (they are nulled at api.py:1349-1352), which is exactly the
metadata a matcher needs. This endpoint returns it.

READ-ONLY. No writes, no external calls, no ClickUp traffic — everything here is
already in our own SQLite. Sits behind the same auth gate as every other /api
route (it is NOT in auth.OPEN_EXACT).

POPULATION PARITY
-----------------
The unlinked set is derived from the SAME matcher the Editors screen uses —
`api.LATEST_METRICS_CTE` + `api._editor_match_cte(scope_person=False)` — so the
totals here tie out to the sum of per-editor `needs_link` counts by construction.
If they ever diverge, this endpoint is wrong, not the screen.

COST
----
`_editor_match_cte` rebuilds the full metrics spine and runs the `post_key()` UDF
over every ClickUp and Sprout permalink. That is expensive (seconds), which is
why this is a diagnostic route with an explicit `limit`, not something a screen
polls. The link diagnosis is deliberately done in ONE Python pass over a
sprout-key index rather than as a correlated EXISTS per row — the latter is
O(rows x posts) UDF calls and will hang on this dataset.
"""
from __future__ import annotations

from collections import Counter
from datetime import date, datetime, timezone
from typing import Callable, Optional

from fastapi import FastAPI, Query

# Status vocabulary: imported from web/vocab.py, which is a LEAF module (stdlib
# only) precisely so this diagnostic can share the app's definition without the
# import cycle that made it restate its own. The local `("complete","completed")`
# tuple this replaces was the ONLY alias-tolerant reader in the codebase — every
# other surface compared case-sensitively against 'complete', so this module and
# the dashboard could return different counts for the same ticket.
from web.vocab import (  # noqa: E402
    ASSET_EXPECTED_STATUSES,
    PUBLISHED_STATUSES,
)

# A `ready to post` ticket means the asset is finished and NOT yet published — so
# by design it has no live link to find. Measured 2026-08-20 that holds exactly:
# all 60 tickets carrying a Live Link sit at `complete`, none at RTP, none at WIP.
#
# But the status goes stale. 242 of 1,039 RTP tickets are titled before June 2026
# (62 March, 76 April, 88 May), one is titled 2020-06. A months-old "ready to
# post" is not plausibly awaiting publication — it published and nobody moved the
# ticket, or it was abandoned. Those are matchable, and a confident match IS the
# evidence that it published. They are scored as their OWN tier, never silently
# folded in with `complete`: inferring publication is a stronger claim than
# recovering a link for a ticket already marked published, and it deserves its
# own confidence bar and its own human gate.
DEFAULT_STALE_DAYS = 60

MAX_LIMIT = 5000


def _age_days(stamp: Optional[str], today: date) -> Optional[int]:
    """Whole days between an ISO stamp (date or datetime) and today. None when the
    stamp is absent or unparseable — never 0, which would read as 'today'."""
    if not stamp:
        return None
    try:
        return (today - date.fromisoformat(str(stamp)[:10])).days
    except (ValueError, TypeError):
        return None


def _link_reason(permalink: Optional[str],
                 key: Optional[str],
                 key_index: dict,
                 metric_index: set) -> str:
    """Why a ticket that HAS a Live Link still did not join to a post.

    Ordered most-specific first. These are diagnoses, not guesses: each one is a
    different fix, and conflating them is how the FB `pfbid` debt went unnoticed.
    """
    if not permalink:
        return "no_link"
    if key is None:
        # post_key() abstained. By design for opaque Facebook forms (pfbid,
        # /share/ slugs, photo fbids, fb.watch) — "a known miss beats a false
        # credit". Not a bug; a documented, deliberate gap.
        return "key_abstained"
    post_id = key_index.get(key)
    if post_id is None:
        # The key is well-formed and nothing in `posts` carries it. Either the
        # post predates our ingest floor, or its handle is not a tracked Sprout
        # profile. No matcher can fix this — the row does not exist.
        return "no_sprout_post"
    if post_id not in metric_index:
        # The post exists but carries no metrics row, so it never enters the
        # matcher's `mp` CTE. A coverage gap in the metrics feed, not the key.
        return "sprout_post_without_metrics"
    return "joins_should_have_matched"  # invariant breach — investigate


def attach(app: FastAPI, db_conn: Callable, post_key: Callable) -> None:

    @app.get("/api/diag/unlinked")
    def diag_unlinked(
        status: Optional[str] = Query(
            None,
            description="Comma-separated clickup_status filter, e.g. "
                        "'complete' or 'complete,ready to post'. Default: all.",
        ),
        platform: Optional[str] = Query(
            None, description="Effective platform filter (content.platform, else title_platform)."
        ),
        link_state: Optional[str] = Query(
            None, description="'absent' | 'present_unresolved'"
        ),
        stale_days: int = Query(
            DEFAULT_STALE_DAYS, ge=1,
            description="A `ready to post` ticket older than this many days is treated "
                        "as stale — probably published, never marked complete.",
        ),
        target_tier: Optional[str] = Query(
            None, description="'published' | 'stale_rtp' | 'not_a_target'"
        ),
        limit: int = Query(500, ge=1, le=MAX_LIMIT),
        offset: int = Query(0, ge=0),
    ) -> dict:
        """Every credited ticket the matcher could not link, with the metadata a
        matcher needs and a diagnosis of why any existing Live Link failed.

        Summary counts are computed over the WHOLE unlinked population and are
        unaffected by `limit`/`offset` — a paged diagnostic that silently pages
        its own totals is worse than useless.
        """
        from web import api  # noqa: PLC0415 — deferred: this module is attached BY api

        _today = datetime.now(timezone.utc).date()

        sp_where = "lm.post_id IS NOT NULL"
        sql = f"""
        {api.LATEST_METRICS_CTE},
        {api._editor_match_cte(sp_where, scope_person=False)}
        , credited AS (SELECT DISTINCT content_id FROM ec)
        , linked   AS (SELECT DISTINCT content_id FROM matched)
        SELECT
          c.content_id,
          c.clickup_task_id,
          c.clickup_url,
          c.title,
          c.title_hook,
          c.clickup_status,
          c.pipeline,
          -- platform: the ClickUp dropdown is authoritative, the title-derived
          -- value is the fallback. Both are returned so the gap between them is
          -- measurable: `platform` is written ONLY by the one-time
          -- ingest/backfill_content.py (it is absent from the normal clickup
          -- upsert and from syncjob.SOURCES), so every ticket created since that
          -- backfill has platform=NULL while title_platform stays current.
          c.platform                                   AS platform_field,
          c.title_platform                             AS platform_title,
          COALESCE(c.platform, c.title_platform)       AS platform,
          c.title_format,
          c.asset_type,
          c.sub_type,
          c.source_drive_url,
          c.source_drive_file_id,
          c.primary_asset_file_id,
          -- Three date axes, all returned. date_done IS written every sync
          -- (clickup.py: went_live_at[:10]); the schema comment calling it a
          -- one-time backfill is stale. went_live_at is the ClickUp completion
          -- timestamp and is the tightest window anchor available.
          c.date_done,
          c.went_live_at,
          c.created_at,
          c.title_month,
          -- The ClickUp-side Live Link, if one was ever ingested. Its presence
          -- is what splits `absent` from `present_unresolved`.
          cp.permalink                                 AS clickup_permalink,
          cp.post_id                                   AS clickup_post_id,
          (SELECT GROUP_CONCAT(pe.display_name, ' | ')
             FROM credits cr JOIN people pe ON pe.person_id = cr.person_id
            WHERE cr.content_id = c.content_id AND LOWER(cr.role) = 'editor')
                                                       AS editors
        FROM content c
        JOIN credited      ON credited.content_id = c.content_id
        LEFT JOIN linked   ON linked.content_id   = c.content_id
        LEFT JOIN posts cp ON cp.content_id = c.content_id
                          AND cp.source = 'clickup'
                          AND cp.permalink IS NOT NULL
        WHERE linked.content_id IS NULL
        """

        with db_conn() as conn:
            conn.create_function("post_key", 1, post_key, deterministic=True)
            rows = [dict(r) for r in conn.execute(sql)]

            # Sprout-side key index, built ONCE. Doing this as a correlated
            # EXISTS per row would be O(rows x posts) UDF calls.
            key_index: dict = {}
            for pid, perma in conn.execute(
                "SELECT post_id, permalink FROM posts "
                "WHERE source = 'sprout' AND permalink IS NOT NULL"
            ):
                k = post_key(perma)
                if k is not None:
                    key_index.setdefault(k, pid)
            metric_index = {
                r[0] for r in conn.execute(
                    "SELECT DISTINCT post_id FROM post_metrics"
                )
            }

        for r in rows:
            perma = r.get("clickup_permalink")
            r["link_state"] = "present_unresolved" if perma else "absent"
            r["link_key"] = post_key(perma) if perma else None
            r["link_reason"] = _link_reason(perma, r["link_key"], key_index, metric_index)
            r["has_drive_asset"] = bool(r.get("source_drive_url"))
            r["needs_asset"] = (
                not r["has_drive_asset"]
                and (r.get("clickup_status") in ASSET_EXPECTED_STATUSES)
            )
            r["is_published_status"] = r.get("clickup_status") in PUBLISHED_STATUSES
            # Age is measured on went_live_at (ClickUp's completion stamp, the
            # tightest anchor we hold), falling back to date_done's day grain.
            r["age_days"] = _age_days(r.get("went_live_at") or r.get("date_done"), _today)
            r["is_stale_rtp"] = (
                (r.get("clickup_status") or "").lower() == "ready to post"
                and r["age_days"] is not None
                and r["age_days"] >= stale_days
            )
            # THREE tiers, deliberately not two. `published` is link RECOVERY: the
            # ticket says it went out, we just lack the URL. `stale_rtp` is link
            # INFERENCE: a confident match would also be the evidence the ticket
            # published, so it carries a second claim and must clear a higher bar.
            r["target_tier"] = (
                "published" if r["is_published_status"]
                else "stale_rtp" if r["is_stale_rtp"]
                else "not_a_target"
            )
            r["match_target"] = r["target_tier"] != "not_a_target"

        def tally(key: str, subset=None) -> dict:
            src = rows if subset is None else subset
            return dict(Counter(str(r.get(key)) for r in src).most_common())

        published = [r for r in rows if r["is_published_status"]]
        stale_rtp = [r for r in rows if r["is_stale_rtp"]]
        summary = {
            "unlinked_total": len(rows),
            "by_link_state": tally("link_state"),
            "by_link_reason": tally("link_reason", [r for r in rows if r["link_state"] != "absent"]),
            "by_clickup_status": tally("clickup_status"),
            "by_platform": tally("platform"),
            "by_editor": tally("editors"),
            "platform_field_null": sum(1 for r in rows if not r["platform_field"]),
            "platform_resolved_by_title_only": sum(
                1 for r in rows if not r["platform_field"] and r["platform_title"]
            ),
            "platform_unknown": sum(1 for r in rows if not r["platform"]),
            "date_done_null": sum(1 for r in rows if not r["date_done"]),
            "went_live_at_null": sum(1 for r in rows if not r["went_live_at"]),
            "no_drive_asset": sum(1 for r in rows if not r["has_drive_asset"]),
            "published_status_total": len(published),
            "published_by_platform": tally("platform", published),
            "published_no_drive_asset": sum(1 for r in published if not r["has_drive_asset"]),
            "published_by_link_state": tally("link_state", published),
            "stale_days_threshold": stale_days,
            "stale_ready_to_post_total": len(stale_rtp),
            "stale_rtp_by_platform": tally("platform", stale_rtp),
            "stale_rtp_no_drive_asset": sum(1 for r in stale_rtp if not r["has_drive_asset"]),
            "by_target_tier": tally("target_tier"),
            "undated_cannot_age": sum(1 for r in rows if r["age_days"] is None),
        }

        # Filters apply to the returned ROWS only; summary stays whole-population.
        out = rows
        if status:
            wanted = {s.strip().lower() for s in status.split(",") if s.strip()}
            out = [r for r in out if (r.get("clickup_status") or "").lower() in wanted]
        if platform:
            out = [r for r in out if (r.get("platform") or "").lower() == platform.lower()]
        if link_state:
            out = [r for r in out if r["link_state"] == link_state]
        if target_tier:
            out = [r for r in out if r["target_tier"] == target_tier]

        return {
            "summary": summary,
            "filtered_count": len(out),
            "limit": limit,
            "offset": offset,
            "rows": out[offset:offset + limit],
        }

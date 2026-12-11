"""Write-through mirrors — the app's OWN actions reflect in its DB instantly.

When the dashboard creates a ticket or accepts a match, the source of truth it
just wrote (ClickUp) won't reach attribution.db until the next ingest. These
helpers upsert the same rows the ingest would, immediately, REUSING the
ingest's own idempotent writers (ingest/clickup.py `_upsert_content` /
`_upsert_post`) and id derivations (`parse_drive_file_id`-first content ids,
`make_post_id` permalink digests) — so when the real ingest runs later it
lands on the SAME keys and its COALESCE rules win exactly as they would have.

Contracts:
  * Never-raise: the ClickUp write already succeeded; a failed local mirror
    must not fail the user's request. Callers surface the returned bool as a
    "mirrored" field instead.
  * Short-lived read-write connection per call (the serving API's pooled
    connections stay query_only); transactions are milliseconds.
  * This writes the app's OWN database — it is deliberately NOT gated by
    WRITE_ENABLED, which governs ClickUp writes only.
"""
from __future__ import annotations

import sys
from datetime import datetime, timezone
from typing import Optional

from db import db
from ingest import attribute
from ingest import clickup as ingest_clickup
from ingest.backfill_content import normalize_platform_value
from ingest.clickup import _upsert_content, _upsert_post, make_post_id, parse_drive_file_id


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _mirror_credits(conn, task_id: str, task_url: Optional[str], name: Optional[str],
                    assignee: Optional[dict], ideator: Optional[dict]) -> None:
    """People + credit rows for the new ticket, EXACTLY as the ingest derives them.

    Keying follows ingest/attribute.py to the letter so the next real ingest
    lands on the SAME rows:
      * the credit's content row is ALWAYS `clickup:<task_id>` (attribute.py's
        content_id_for) — written via its _upsert_content_ref so the profile
        work-table's content join resolves, without clobbering the richer
        drive-keyed row record_created_ticket may have written;
      * person_id comes from attribute.normalize_person (agency emails key on
        the LOCAL-PART — 'bram.ford' — with bot/no-email exclusions), never the
        clickup-side variant, or the ingest would mint a duplicate person;
      * the assignee gets the `editor` credit, method 'assignee', through
        attribute._upsert_credit (assignee-always-wins upgrade semantics);
      * the Ideator gets the ingest's wired role name 'Ideator' through
        clickup._upsert_credit (its writer shape — no attribution_method).
    """
    now = _now_iso()
    ref_id = attribute.content_id_for({"id": str(task_id)})
    attribute._upsert_content_ref(conn, {
        "content_id": ref_id, "title": name,
        "clickup_task_id": str(task_id), "clickup_url": task_url,
    })
    # SUPPRESSED_EDITORS (departed people) are never mirrored here — the same guard the ingest's
    # resolve_plan applies — so a web ticket created with a suppressed assignee/Ideator can't
    # re-create the person/credit that purge_suppressed durably removes.
    person = attribute.normalize_person(assignee or {})
    if person and person["person_id"] not in attribute.SUPPRESSED_EDITORS:
        attribute._upsert_person(conn, person, now)
        attribute._upsert_credit(conn, {"content_id": ref_id, "person_id": person["person_id"],
                                        "role": "editor", "method": "assignee"})
    person_i = attribute.normalize_person(ideator or {})
    if person_i and person_i["person_id"] not in attribute.SUPPRESSED_EDITORS:
        attribute._upsert_person(conn, person_i, now)
        ingest_clickup._upsert_credit(conn, {"content_id": ref_id,
                                             "person_id": person_i["person_id"],
                                             "role": "Ideator"})


def record_created_ticket(task_id: str, task_url: Optional[str], name: Optional[str],
                          status: Optional[str], drive_url: Optional[str],
                          platform_label: Optional[str] = None,
                          parent_event_url: Optional[str] = None,
                          assignee: Optional[dict] = None,
                          ideator: Optional[dict] = None,
                          parent_task_id: Optional[str] = None,
                          parent_name: Optional[str] = None,
                          second_chance_of: Optional[str] = None) -> bool:
    """Mirror a just-created ClickUp ticket as content + people + credit rows
    (ingest-shaped). `assignee`/`ideator` are the create result's member dicts
    ({id, username, email}) — the assignee becomes the editor credit, so a
    never-before-seen editor's card appears on the Editors page immediately.
    `parent_task_id`/`parent_name` are the CONFIRMED parent the ticket was
    created under (a dated event parent or the monthly parent) — mirrored as
    parent_event/top_level_parent exactly as the ingest's parent walk would
    derive them for a direct subtask."""
    try:
        drive_file_id = parse_drive_file_id(drive_url)
        content = {
            # The ingest's exact derivation: Drive FILE id first, ticket fallback —
            # so the next full ingest upserts onto this very row.
            "content_id": drive_file_id or f"clickup:{task_id}",
            "title": name,
            "sub_type": None,
            "permalink_missing": 1,            # Live Link is always empty at create
            "drive_link_source": "field" if drive_url else None,
            "parent_event": parent_name,       # the immediate parent's name (event or monthly)
            "clickup_status": status,
            "pipeline": "main",
            "origin": "clickup",
            "source_drive_file_id": drive_file_id,
            "source_drive_url": drive_url,
            "clickup_task_id": str(task_id),
            "clickup_url": task_url,
            "went_live_at": None,
            "created_at": _now_iso(),
            # SC provenance mirrors instantly (review #11) — the next full
            # ingest lands on the same values from the ClickUp field itself.
            "sc_of_raw": second_chance_of or None,
            "sc_origin": "field" if second_chance_of else None,
            "sc_src_task": str(task_id) if second_chance_of else None,
        }
        conn = db.get_connection()
        try:
            _upsert_content(conn, content)
            plat = normalize_platform_value(platform_label) if platform_label else None
            if plat:
                # platform/date_done are backfill-owned columns; seed platform
                # non-clobberingly so the new ticket filters correctly right away.
                conn.execute(
                    "UPDATE content SET platform = COALESCE(platform, ?) WHERE content_id = ?",
                    (plat, content["content_id"]))
            if parent_task_id:
                # top_level_parent is ingest-walk-owned; for a direct subtask the
                # confirmed parent IS the top ancestor. Latest-wins like the
                # parent_event COALESCE above — the two must never disagree on
                # one row (the ingest's next walk re-derives both anyway).
                conn.execute(
                    "UPDATE content SET top_level_parent = ? WHERE content_id = ?",
                    (str(parent_task_id), content["content_id"]))
            _mirror_credits(conn, task_id, task_url, name, assignee, ideator)
            conn.commit()
        finally:
            conn.close()
        return True
    except Exception as exc:  # noqa: BLE001 — mirror failure must never fail the request
        print(f"[writethrough] created-ticket mirror failed: {exc!r}", file=sys.stderr)
        return False


def record_accepted_link(orphan_content_id: str, permalink: str,
                         platform: str = "instagram",
                         accepted_by: Optional[str] = None) -> bool:
    """Mirror an accepted match: the published post row + the link-state flip,
    exactly as the next ingest would write them (same post_id digest) — plus
    the ACCEPT AUDIT stamp on match_proposals (accepted_by_user/accepted_at,
    the accountability that replaced the admin tier). The matcher's own
    `accepted_by` column (its accepting LAYER, which the tier labels read)
    stays untouched."""
    try:
        conn = db.get_connection()
        try:
            row = conn.execute(
                "SELECT clickup_task_id, clickup_status FROM content WHERE content_id = ?",
                (orphan_content_id,),
            ).fetchone()
            task_id = (row["clickup_task_id"] if row else None) or orphan_content_id
            _upsert_post(conn, {
                "post_id": make_post_id(platform, permalink, str(task_id)),
                "content_id": orphan_content_id,
                "platform": platform,
                "handle_type": "main",
                "status": row["clickup_status"] if row else None,
                "post_state": "published",
                "permalink": permalink,
                "source": "clickup",
                "published_at": None,   # the ingest's date_done fills this (COALESCE)
                "ingested_at": _now_iso(),
            })
            conn.execute(
                "UPDATE content SET permalink_missing = 0 WHERE content_id = ?",
                (orphan_content_id,))
            _stamp_accept_audit(conn, orphan_content_id, accepted_by)
            conn.commit()
        finally:
            conn.close()
        return True
    except Exception as exc:  # noqa: BLE001
        print(f"[writethrough] accepted-link mirror failed: {exc!r}", file=sys.stderr)
        return False


def _stamp_accept_audit(conn, orphan_content_id: str, accepted_by: Optional[str]) -> None:
    """accepted_by_user + accepted_at on every proposal row of the orphan (the
    case head reads rank 0; stamping the whole case keeps any read consistent).
    Lazily migrates the columns — live tables predate them. No proposals table
    (fixture-only deployments) -> no-op."""
    import sqlite3 as _sq

    present = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='match_proposals'"
    ).fetchone()
    if not present:
        return
    for col in ("accepted_by_user TEXT", "accepted_at TEXT"):
        try:
            conn.execute(f"ALTER TABLE match_proposals ADD COLUMN {col}")
        except _sq.OperationalError:
            pass  # already migrated
    conn.execute(
        "UPDATE match_proposals SET accepted_by_user = ?, accepted_at = ? "
        "WHERE orphan_content_id = ?",
        (accepted_by or "anonymous", _now_iso(), orphan_content_id))

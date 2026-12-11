"""Event status updates — the Events screen's SECOND ClickUp write.

web/events.py stays read-only (its module contract); web/event_create.py owns
the create; this sibling owns the status transition:
    GET  /api/events/status/options       — the list's real statuses (no write)
    POST /api/events/{task_id}/status     — the write, READ BACK and verified,
                                            then mirrored into parent_events so
                                            the Events screen reflects it without
                                            waiting for the next sync.

Conventions copied from the Create Ticket / Create Event flows: the same
WRITE_ENABLED gating (injected require_writes), lazy ingest imports so a broken
write stack can never take down the read-only dashboard, and the write response
NEVER trusted — the task is read back and the PERSISTED status is what gets
returned and rendered. A read-back that disagrees returns verified:false loudly;
it is never papered over and the UI never renders optimistically.

Two guards specific to a status transition:
  1. STALE CONFIRMATION. The caller sends the `from_status` it showed the
     operator. If ClickUp's current status isn't that, the confirmation the
     human approved ("Change X from A to B?") described a world that no longer
     exists — 409, write nothing, and hand back the real current status so the
     UI can re-ask. This is the same discipline as the Create Ticket flow's
     stale event-parent block.
  2. TARGET VALIDITY. The requested status must be one the LIST actually has
     (fetched live via list_statuses — never a hardcoded vocabulary), and the
     task must be a top-level Parent-Events task, checked with the same
     verify_parent_option() the Parent-event dropdown uses.

Why this is safe for the record layer (recon 2026-07-22):
  * STRUCTURAL: a parent event is top-level, and ingest/clickup.py's
    is_event_clip() returns False for anything without a `parent`
    (clickup.py:553) — so a parent can never be ingested as an event clip.
  * DATA-SHAPE (true of today's list, not guaranteed by construction): parent
    events carry no platform-list location, so task_platforms() returns [] and
    the sync hits `no_platform += 1; continue` before build_plan. The funnel
    tally lives in the platform-bearing branch, so it is skipped too. If a
    parent event were ALSO added to a platform list, it would flow into
    content/posts and CLICKUP_STATUS_STATE would map complete -> published.
    That is a pre-existing property of the sync, not something this module
    introduces, but the safety claim is scoped to it deliberately.
  * Its status otherwise lands ONLY in parent_events.status, which is read for
    display and nothing else — no WHERE, JOIN, or sort keys on it anywhere, and
    the next sync heals drift via COALESCE.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Callable, Optional

import time

import requests
from fastapi import FastAPI, HTTPException, Request
from pydantic import BaseModel

# The list's statuses change about never; re-fetching them on EVERY drawer open
# burns a ClickUp call per open against an API whose retry loop sleeps up to 30s
# on 429. Same TTL discipline as /api/submit/context.
_STATUS_OPTS_TTL_S = 120
_status_opts_cache: dict = {}


class StatusChangeInputs(BaseModel):
    # MODULE level (not nested): with `from __future__ import annotations`
    # FastAPI resolves the string annotation via module globals — a local class
    # silently degrades the body into a query param.
    to_status: str = ""
    # The status the confirmation card SHOWED. Required: without it we cannot
    # tell an intended transition from one racing another operator's change.
    from_status: str = ""


def _inputs_dict(model: StatusChangeInputs) -> dict:
    return model.model_dump() if hasattr(model, "model_dump") else model.dict()


def resolve_status_change(current: Optional[str], to_status: str, from_status: str,
                          allowed: list[str]) -> dict[str, Any]:
    """The transition plan. PURE — `current` and `allowed` are already fetched.

    Returns `action`:
      'write'   — go ahead
      'noop'    — already there; writing would be a no-op, so we don't
      'stale'   — ClickUp moved since the card was rendered; re-ask the human
      'invalid' — the target isn't a status this list has
    """
    cur = (current or "").strip()
    to_s = (to_status or "").strip()
    from_s = (from_status or "").strip()
    by_lower = {a.strip().lower(): a for a in allowed if a and a.strip()}

    if not to_s:
        return {"action": "invalid", "detail": "No target status given."}
    canonical = by_lower.get(to_s.lower())
    if not canonical:
        return {"action": "invalid",
                "detail": f"“{to_s}” isn't a status on this list. "
                          f"Available: {', '.join(by_lower.values())}."}
    if not from_s:
        return {"action": "invalid",
                "detail": "No from_status given — the confirmation must name the "
                          "status it showed, so a racing change can be detected."}
    if cur.lower() != from_s.lower():
        return {"action": "stale", "current": cur or None,
                "detail": f"This event is “{cur or 'unknown'}” in ClickUp now, not "
                          f"“{from_s}”. Someone changed it — re-confirm against the "
                          "current status."}
    if cur.lower() == canonical.lower():
        return {"action": "noop", "current": cur,
                "detail": f"Already “{cur}” — nothing written."}
    # Canonical casing from the list, so we PUT exactly what ClickUp calls it.
    return {"action": "write", "current": cur, "to_status": canonical}


def read_back_status(client, task_id: str, expected: str) -> tuple[Optional[str], bool]:
    """(persisted, verified) with the status string EXACTLY as ClickUp spells it.

    Deliberately NOT ingest.clickup_write.verify_status: that helper lowercases
    both sides to produce a boolean verdict, and its `persisted` would then be
    returned to the UI and mirrored into the DB — writing a casing ClickUp does
    not use. Compare case-insensitively; keep the original for the record.
    """
    task = client.get(f"/task/{task_id}")
    persisted = ((task.get("status") or {}).get("status") or None)
    return persisted, (persisted or "").strip().lower() == (expected or "").strip().lower()


def mirror_event_status(task_id: str, status: Optional[str]) -> bool:
    """Write-through the PERSISTED status into parent_events so the Events
    screen shows it immediately. The web/writethrough.py contract: never raise,
    short-lived read-write connection, not gated by WRITE_ENABLED (our own DB).
    Display-only column — see the module docstring."""
    try:
        from db import db as appdb  # noqa: PLC0415

        now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        conn = appdb.get_connection()
        try:
            cur = conn.execute(
                "UPDATE parent_events SET status = ?, last_seen = ? WHERE task_id = ?",
                (status, now, str(task_id)))
            conn.commit()
            return cur.rowcount > 0
        finally:
            conn.close()
    except Exception as exc:  # noqa: BLE001 — never fail the request over the mirror
        print(f"[event_status] registry mirror failed for {task_id}: {exc}")
        return False


def attach(app: FastAPI, db_conn: Callable, require_writes: Callable,
           write_client: Callable, session_email: Optional[Callable] = None) -> None:

    @app.get("/api/events/status/options")
    def event_status_options() -> dict:
        """The Parent Events list's REAL statuses, in pipeline order, fetched
        live — the picker never carries a hardcoded vocabulary. Cached briefly:
        the drawer mounts this on every open."""
        require_writes()
        _cw, client, _ws = write_client()
        from ingest.clickup import PARENT_EVENTS_LIST_ID  # noqa: PLC0415
        from ingest.clickup_write import list_statuses  # noqa: PLC0415

        hit = _status_opts_cache.get(PARENT_EVENTS_LIST_ID)
        if hit and (time.time() - hit[0]) < _STATUS_OPTS_TTL_S:
            return hit[1]
        try:
            statuses = list_statuses(client)
        except requests.RequestException as exc:
            raise HTTPException(status_code=502, detail=f"ClickUp error: {exc}")
        out = {"list_id": PARENT_EVENTS_LIST_ID, "statuses": statuses}
        _status_opts_cache[PARENT_EVENTS_LIST_ID] = (time.time(), out)
        return out

    @app.post("/api/events/{task_id}/status")
    def event_status_change(task_id: str, inputs: StatusChangeInputs,
                            request: Request = None) -> dict:
        """Move ONE event parent to a new status. One event per call — there is
        no bulk form of this endpoint by design.

        Writes only after: the target is a real status on the list, the task is
        a top-level Parent-Events task, and ClickUp's CURRENT status still
        matches the one the confirmation showed. Then reads the task back and
        returns the PERSISTED status — a mismatch comes back verified:false.
        """
        require_writes()
        body = _inputs_dict(inputs)
        _cw, client, _ws = write_client()
        from ingest.clickup_write import (  # noqa: PLC0415
            list_statuses, verify_parent_option,
        )
        # ClickUp's own activity log attributes every change to the shared
        # service token, so the human behind it is only recoverable from here.
        who = None
        try:
            who = session_email(request) if session_email else None
        except Exception:  # noqa: BLE001 — auditing must never block the write
            who = None

        # --- the task must be a top-level Parent-Events task (same gate the
        # Parent-event dropdown uses), and it tells us the CURRENT status ---
        try:
            check = verify_parent_option(client, task_id)
            statuses = list_statuses(client)
        except requests.RequestException as exc:
            raise HTTPException(status_code=502, detail=(
                f"Couldn't reach ClickUp to check this event ({exc}) — nothing was "
                "changed. Try again in a moment."))
        if not check.get("ok"):
            raise HTTPException(status_code=422, detail={
                "message": "Not a changeable event parent.",
                "reason": check.get("reason"),
                "errors": [check.get("detail") or "Not a parent event."]})
        option = check["option"]
        allowed = [s["status"] for s in statuses if s.get("status")]

        plan = resolve_status_change(option.get("status"), body.get("to_status", ""),
                                     body.get("from_status", ""), allowed)
        if plan["action"] == "invalid":
            raise HTTPException(status_code=422, detail={
                "message": "Status not changed.", "errors": [plan["detail"]],
                "allowed": allowed})
        if plan["action"] == "stale":
            # 409: the confirmed transition described a world that moved.
            raise HTTPException(status_code=409, detail={
                "message": "Status not changed — it moved in ClickUp.",
                "errors": [plan["detail"]], "current": plan.get("current"),
                "name": option.get("name"), "allowed": allowed})
        if plan["action"] == "noop":
            # Nothing written ANYWHERE — mirroring here would bump the registry's
            # last_seen ("last seen in a ClickUp sync") for a call that changed
            # nothing, and the status already agrees by definition.
            return {"changed": False, "task_id": task_id, "name": option.get("name"),
                    "from": option.get("status"), "to": option.get("status"),
                    "persisted": option.get("status"), "verified": True,
                    "mirrored": False, "note": plan["detail"]}

        target = plan["to_status"]
        try:
            client.put(f"/task/{task_id}", {"status": target})
        except requests.HTTPError as exc:
            # A definite ClickUp rejection — nothing changed; safe to retry.
            raise HTTPException(status_code=502, detail=f"ClickUp error: {exc}")
        except requests.RequestException:
            # Timeout/drop AFTER the request may have landed: genuinely unknown.
            # The exception text is deliberately NOT surfaced: what the operator
            # needs is the ambiguity and what to do about it, not the transport
            # detail, so there is nothing to bind.
            raise HTTPException(status_code=502, detail=(
                "ClickUp did not answer the status change (timeout/connection) — it "
                f"may or may not have been applied. Re-open “{option.get('name')}” to "
                "see its current status before retrying."))

        # READ-BACK is the only thing trusted. A transport failure here is
        # REPORTED, not raised: the write may well have landed, and a 500 now
        # would invite a blind retry.
        try:
            persisted, verified = read_back_status(client, task_id, target)
            read_error = None
        except requests.RequestException as exc:
            persisted, verified, read_error = None, False, f"read-back failed: {exc}"

        # Mirror ONLY what the read-back proved. An unverified/unknown status must
        # not be written into the registry as if it were fact.
        mirrored = mirror_event_status(task_id, persisted) if verified else False
        print(f"[event_status] {task_id} {plan['current']!r} -> {target!r} "
              f"persisted={persisted!r} verified={verified} mirrored={mirrored} "
              f"by={who or 'unknown'}")
        return {
            "by": who,
            "changed": True,
            "task_id": task_id,
            "name": option.get("name"),
            "from": plan["current"],
            "to": target,
            # What ClickUp ACTUALLY has now — this is what the UI renders.
            "persisted": persisted,
            "verified": verified,
            "read_error": read_error,
            "mirrored": mirrored,
        }

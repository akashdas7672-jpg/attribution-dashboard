"""Create Parent Event — the Events screen's CREATE write (confirm-before-create).

web/events.py stays read-only (its module contract); this sibling owns the
create, and web/event_status.py owns the status transition:
    GET  /api/events/create/context  — write-flag probe + form scaffolding (no write)
    POST /api/events/create/preview  — resolve the exact plan, NO write
    POST /api/events/create          — the write, READ BACK and verified, then a
                                       write-through upsert into parent_events so
                                       the Events screen shows the new event
                                       ("upcoming · no clips yet") immediately —
                                       no waiting for the next sync.

Conventions copied from the Create Ticket flow (ingest/clickup_write.py +
/api/submit/*): the same WRITE_ENABLED gating (injected require_writes), preview
and create resolving through ONE pure function, lazy ingest imports so a broken
write stack can never take down the read-only dashboard, and the create response
NEVER trusted — the task is read back; a failed read-back returns loudly
(created:true, verification.verified:false), never papered over.

The form composes `YYYY-MM-DD | Name` ITSELF, so every Pulse-created parent is
detector-valid by construction — parse_event_name() round-trips the composed
name at preview AND create, and a pre-2026 (archive-era) date blocks. Duplicate
guard: same-date live events whose normalized names match or contain each other
block the create (the registry is the source; pre-migration it degrades to a
loud warning, never a silent skip).
"""
from __future__ import annotations

import re
import sqlite3
from datetime import date, datetime, timezone
from typing import Any, Callable, Optional

import requests
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel

PARENT_EVENTS_LIST_NAME = "Parent Events"


class EventCreateInputs(BaseModel):
    # MODULE level (not inside attach): with `from __future__ import annotations`
    # FastAPI resolves the string annotation via the module globals — a local
    # class silently degrades the body into a query param.
    event_date: str = ""
    event_name: str = ""
    footage_url: str = ""


def _inputs_dict(model: EventCreateInputs) -> dict:
    return model.model_dump() if hasattr(model, "model_dump") else model.dict()


# --------------------------------------------------------------------------- #
# Pure resolution — compose + validate + duplicate guard (no I/O, unit-tested)
# --------------------------------------------------------------------------- #
def _norm(text: Optional[str]) -> str:
    """Casefolded alphanumeric words — the duplicate-guard comparison space."""
    return re.sub(r"\s{2,}", " ", re.sub(r"[^a-z0-9 ]+", " ", (text or "").lower())).strip()


def compose_event_name(event_date: str, event_name: str) -> str:
    """The registry naming convention, exactly as the detector expects it."""
    return f"{event_date} | {event_name}"


def find_duplicates(existing: list, event_date: str, event_name: str) -> list:
    """Same-date live events whose normalized name equals / contains / is
    contained by the new one. `existing` rows carry event_date, event_name,
    name, task_id, clickup_url (registry rows or write-through mirrors)."""
    target = _norm(event_name)
    out = []
    for row in existing or []:
        if (row.get("event_date") or "") != event_date:
            continue
        have = _norm(row.get("event_name") or row.get("name"))
        if not target or not have:
            continue
        if have == target or target in have or have in target:
            out.append({"task_id": row.get("task_id"), "name": row.get("name"),
                        "clickup_url": row.get("clickup_url")})
    return out


def resolve_event(inputs: dict, existing_live: Optional[list]) -> dict[str, Any]:
    """The full confirm-before-create plan. PURE (the lazy ingest imports read
    constants only). `existing_live` is the live-era registry snapshot, or None
    when the registry table doesn't exist yet (pre-migration) — then the
    duplicate guard can't run and says so out loud instead of silently passing.
    """
    from ingest.clickup import LIVE_ERA_START, parse_event_name  # noqa: PLC0415
    from ingest.clickup_write import PLACEHOLDER_NAMES  # noqa: PLC0415

    warnings: list[str] = []
    errors: list[str] = []

    # --- date: required, calendar-valid, live era only ---
    event_date = (inputs.get("event_date") or "").strip()
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", event_date):
        errors.append("Pick an event date (YYYY-MM-DD).")
    else:
        try:
            date.fromisoformat(event_date)
        except ValueError:
            errors.append(f"{event_date} isn't a calendar date.")
        else:
            if event_date < LIVE_ERA_START:
                errors.append(f"{event_date} is archive-era (pre {LIVE_ERA_START}) — "
                              "the form only creates live-era events.")

    # --- name: required, no placeholders, never a pasted "date | name" (the
    # form owns the date half — a date-shaped name would double it), and never
    # an ingest skip-marker name ("TESTING" / "DO NOT USE"): should_skip_task
    # runs BEFORE the registry collection in ingest/clickup.py, so a marker
    # name would create an event every future sync permanently ignores ---
    from ingest.clickup import should_skip_task  # noqa: PLC0415

    event_name = (inputs.get("event_name") or "").strip()
    if not event_name:
        errors.append("Give the event a name — the date is added for you.")
    elif _norm(event_name) in PLACEHOLDER_NAMES:
        errors.append(f"“{event_name}” looks like a placeholder — use the real event name.")
    elif parse_event_name(event_name):
        errors.append("Enter just the event name — the form composes "
                      "“YYYY-MM-DD | Name” itself.")
    elif should_skip_task(event_name):
        errors.append("The name contains an ingest skip marker (TESTING / DO NOT USE) — "
                      "the sync would permanently ignore this event.")

    # --- footage link: optional; when present it must be a Drive URL (the same
    # convention as the Parent Event Link on Create Ticket) ---
    footage = (inputs.get("footage_url") or "").strip()
    if footage and "drive.google" not in footage:
        errors.append("Footage link must be a Google Drive URL (or leave it blank).")

    # --- compose + detector round-trip (valid BY CONSTRUCTION; verified anyway) ---
    composed = compose_event_name(event_date, event_name) if event_date and event_name else None
    parsed = parse_event_name(composed) if composed else None
    if composed and not errors and (
            not parsed or parsed["event_date"] != event_date
            or parsed["event_name"] != event_name or parsed["era"] != "live"):
        errors.append("Composed name failed the event detector round-trip — not creating.")

    # --- duplicate guard over the live registry ---
    duplicates: list = []
    if event_date and event_name:
        if existing_live is None:
            warnings.append("Duplicate guard unavailable — the events registry isn't "
                            "migrated on this database yet.")
        else:
            duplicates = find_duplicates(existing_live, event_date, event_name)
            for d in duplicates:
                errors.append(f"A live event on {event_date} already looks like this: "
                              f"“{d['name']}” ({d['task_id']}).")

    from ingest.clickup import PARENT_EVENTS_LIST_ID  # noqa: PLC0415
    return {
        "name": composed,
        "event_date": event_date or None,
        "event_name": event_name or None,
        "era": "live",
        "footage_link": footage or None,
        "footage_field": "Parent Event Link",
        "list": {"id": PARENT_EVENTS_LIST_ID, "name": PARENT_EVENTS_LIST_NAME},
        "detector_valid": bool(parsed),
        "duplicates": duplicates,
        "warnings": warnings,
        "errors": errors,
        "ready": not errors,
    }


# --------------------------------------------------------------------------- #
# Read-back verification — the create response is never trusted (the Ideator /
# Live Link contract from ingest/clickup_write.py, applied to the event parent).
# --------------------------------------------------------------------------- #
def verify_created_event(client, task_id: str, expected_name: str,
                         footage_url: Optional[str]) -> dict[str, Any]:
    from ingest.clickup import parse_event_name  # noqa: PLC0415
    from ingest.clickup_write import FIELD_PARENT_EVENT  # noqa: PLC0415

    task = client.get(f"/task/{task_id}", params=[("custom_fields", "true")])
    persisted_name = (task.get("name") or "").strip()
    parsed = parse_event_name(persisted_name)
    checks = {
        "name": persisted_name == expected_name,
        "detector": bool(parsed) and parsed["era"] == "live",
    }
    if footage_url:
        field = next((f for f in task.get("custom_fields") or []
                      if f.get("id") == FIELD_PARENT_EVENT), None)
        checks["footage_link"] = ((field or {}).get("value") or "").strip() == footage_url
    return {
        "verified": all(checks.values()),
        "checks": checks,
        "persisted_name": persisted_name,
        "status": ((task.get("status") or {}).get("status") or None),
        "clickup_url": task.get("url"),
    }


# --------------------------------------------------------------------------- #
# Write-through mirror — the web/writethrough.py contract: never raise, a
# short-lived read-write connection, NOT gated by WRITE_ENABLED (our own DB).
# Reuses the ingest's own idempotent upsert so the next real sync lands on the
# SAME row and its COALESCE rules win exactly as they would have.
# --------------------------------------------------------------------------- #
def mirror_parent_event(task_id: str, name: str, clickup_url: Optional[str],
                        status: Optional[str], footage_url: Optional[str]) -> bool:
    try:
        from db import db as appdb  # noqa: PLC0415
        from ingest.clickup import parse_event_name, upsert_parent_event  # noqa: PLC0415

        parsed = parse_event_name(name)
        if not parsed:
            return False
        now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        conn = appdb.get_connection()
        try:
            upsert_parent_event(conn, {
                "task_id": str(task_id),
                "name": name,
                "event_name": parsed["event_name"],
                "event_date": parsed["event_date"],
                "era": parsed["era"],
                "status": status,
                "clickup_url": clickup_url,
                "footage_link": footage_url or None,
                "footage_link_source": "field" if footage_url else None,
                "seen_at": now,
            })
            conn.commit()
        finally:
            conn.close()
        return True
    except Exception as exc:  # noqa: BLE001 — never fail the request over the mirror
        print(f"[event_create] registry mirror failed for {task_id}: {exc}")
        return False


# --------------------------------------------------------------------------- #
# attach — wired from web.api by injection (same seams as /api/submit/*:
# require_writes = the WRITE_ENABLED gate, write_client = api._write_client
# resolved at CALL time so tests can monkeypatch the same function).
# --------------------------------------------------------------------------- #
def attach(app: FastAPI, db_conn: Callable, require_writes: Callable,
           write_client: Callable) -> None:

    def _existing_live() -> Optional[list]:
        """Live-era registry rows for the duplicate guard; None pre-migration."""
        with db_conn() as conn:
            try:
                rows = conn.execute(
                    "SELECT task_id, name, event_name, event_date, clickup_url "
                    "FROM parent_events WHERE era = 'live'").fetchall()
            except sqlite3.Error:
                return None
            return [dict(r) for r in rows]

    @app.get("/api/events/create/context")
    def event_create_context() -> dict:
        """Form scaffolding + the write-flag probe (403 when WRITE_ENABLED is
        off, exactly like /api/submit/context — the UI hides the form on it)."""
        require_writes()
        from ingest.clickup import LIVE_ERA_START, PARENT_EVENTS_LIST_ID  # noqa: PLC0415

        return {
            "list": {"id": PARENT_EVENTS_LIST_ID, "name": PARENT_EVENTS_LIST_NAME},
            "live_era_start": LIVE_ERA_START,
            "footage_field": "Parent Event Link",
        }

    @app.post("/api/events/create/preview")
    def event_create_preview(inputs: EventCreateInputs) -> dict:
        """Resolve the full plan with NO write — the confirmation step's body."""
        require_writes()
        return resolve_event(_inputs_dict(inputs), _existing_live())

    @app.post("/api/events/create")
    def event_create(inputs: EventCreateInputs) -> dict:
        """The write: create the TOP-LEVEL `YYYY-MM-DD | Name` task in Parent
        Events, read it back and verify (name + detector + footage field), then
        write-through into the local registry. Re-resolves first; if the plan
        isn't ready, writes NOTHING and 422s with the blocking errors."""
        require_writes()
        resolved = resolve_event(_inputs_dict(inputs), _existing_live())
        if not resolved["ready"]:
            raise HTTPException(status_code=422, detail={
                "message": "Event not created — resolve the blocking errors and retry.",
                "errors": resolved["errors"],
                "resolution": resolved,
            })
        _cw, client, _ws = write_client()
        from ingest.clickup import PARENT_EVENTS_LIST_ID  # noqa: PLC0415
        from ingest.clickup_write import FIELD_PARENT_EVENT  # noqa: PLC0415

        # Live exact-name duplicate check against ClickUp itself — the registry
        # can be stale between syncs (an event created directly in ClickUp is
        # invisible to it until the next ingest). find_monthly_parent is an
        # exact-name scan of the list's top-level tasks, which is precisely the
        # shape of a re-created event. Unreachable ClickUp degrades to a loud
        # warning rather than blocking (the create call right after would fail
        # anyway if ClickUp is really down).
        from ingest.clickup_write import find_monthly_parent  # noqa: PLC0415
        try:
            live_dup = find_monthly_parent(client, resolved["name"])
        except requests.RequestException:
            live_dup = None
            resolved["warnings"].append("Live ClickUp duplicate check unavailable — "
                                        "checked the local registry only.")
        if live_dup:
            raise HTTPException(status_code=422, detail={
                "message": f"“{resolved['name']}” already exists in Parent Events "
                           f"({live_dup['id']}) — not creating a duplicate.",
                "errors": [f"Already in ClickUp: {live_dup['id']}"],
                "resolution": resolved,
            })

        body: dict[str, Any] = {"name": resolved["name"]}
        if resolved["footage_link"]:
            body["custom_fields"] = [
                {"id": FIELD_PARENT_EVENT, "value": resolved["footage_link"]}]
        try:
            task = client.post(f"/list/{PARENT_EVENTS_LIST_ID}/task", body)
        except requests.HTTPError as exc:
            # A definite ClickUp rejection — nothing was created; safe to retry.
            raise HTTPException(status_code=502, detail=f"ClickUp error: {exc}")
        except requests.RequestException:
            # Timeout/connection drop AFTER the request may have landed: the
            # exception text is deliberately not surfaced — the operator needs
            # the ambiguity and the next step, so there is nothing to bind.
            # outcome is genuinely unknown — say so instead of implying failure.
            raise HTTPException(status_code=502, detail=(
                "ClickUp did not answer the create (timeout/connection) — the event "
                "may or may not have been created. Check the Parent Events list in "
                f"ClickUp for “{resolved['name']}” before retrying."))
        task_id = str(task.get("id") or "").strip()
        if not task_id:
            raise HTTPException(status_code=502,
                                detail="ClickUp accepted the create but returned no task id.")

        # Read-back verification — a transport/HTTP failure here is reported,
        # not raised: the task EXISTS in ClickUp; a 500 now would re-enable the
        # form with no registry row and invite a double-create.
        try:
            verification = verify_created_event(client, task_id, resolved["name"],
                                                resolved["footage_link"])
        except requests.RequestException as exc:
            verification = {"verified": False, "checks": {},
                            "error": f"read-back failed: {exc}",
                            "persisted_name": None, "status": None, "clickup_url": None}

        task_url = verification.get("clickup_url") or task.get("url")
        # Mirror from the VERIFIED name when the read-back confirmed it; else from
        # the plan (the sync heals name/status/era drift on the same task_id row).
        # Footage is the exception: the ingest caches footage_link IS NOT NULL
        # rows and never re-resolves them, so a field the read-back PROVED did
        # not persist must not be mirrored — mirror it only when confirmed or
        # unknown (read-back failed).
        footage_for_mirror = resolved["footage_link"]
        if footage_for_mirror and verification.get("checks", {}).get("footage_link") is False:
            footage_for_mirror = None
        mirrored = mirror_parent_event(
            task_id,
            verification.get("persisted_name") if verification.get("verified") else resolved["name"],
            task_url, verification.get("status"), footage_for_mirror)

        return {
            "created": True,
            "task_id": task_id,
            "task_url": task_url,
            "name": resolved["name"],
            "era": resolved["era"],
            "list": resolved["list"],
            "verification": verification,
            "mirrored": mirrored,
            "warnings": resolved["warnings"],
        }

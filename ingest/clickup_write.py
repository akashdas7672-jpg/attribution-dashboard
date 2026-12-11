"""Drive -> ClickUp ticket creation — the dashboard's FIRST production WRITE.

Everything else in this repo is read-only against ClickUp (ingest/clickup.py) or
read-only against the DB (web/api.py). This module is the one place that POSTs to
ClickUp, and it is built CONFIRM-BEFORE-CREATE: the API exposes a `preview` (pure
resolution, no write) and a `create` (the write), and the UI only calls `create`
after the operator approves the previewed ticket. Never a silent write.

Design split (so the plan is testable without a network):
  • PURE functions — month_label, *_to_ms, filter_platform_options,
    resolve_submission, build_create_payload — take already-fetched ClickUp/Drive
    data and compute the plan. No I/O. Unit-tested directly.
  • NETWORK functions — WriteClient + list_members / platform_options /
    find_monthly_parent / ensure_monthly_parent / create_subtask / set_ideator /
    verify_ideator — the thin ClickUp REST calls.
  • ORCHESTRATORS — gather_context / preview / create — wire them together.

Two traps this module is built around (documented from prior work):
  1. IDEATOR drops silently through generic/MCP wrappers (it's a users-type custom
     field). We set it via the DEDICATED REST field endpoint AFTER create, then
     READ THE TASK BACK and verify the user id actually persisted. The create
     response is never trusted for Ideator.
  2. The monthly parent ("June - 2026") is NEVER hardcoded — we look it up by name
     (EST-aware) in the Parent Events list and CREATE it if this is the month's
     first ticket. Eliminates manual ID patching every month.
"""

from __future__ import annotations

import json
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Any, Optional

import requests

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from ingest.clickup import (  # noqa: E402  — canonical IDs/base live in the read module
    CLICKUP_API_BASE,
    PARENT_EVENTS_LIST_ID,
    FIELD_FINAL_ASSET,
    FIELD_IDEATOR,
    FIELD_LIVE_LINK,  # left EMPTY at create; set ONLY by the review-queue accept (set_live_link)
    LIVE_ERA_START,   # the dropdown applies the registry's live-era floor too
    parse_event_name,  # the registry's own dated-event detector (dropdown reuses it)
)
from ingest import drive  # noqa: E402

# Platform dropdown (Parent Events list). Not in the read module — defined here.
FIELD_PLATFORM = "96205876-5a6c-a7cf-f00d-796c25410335"

# Second Chance Of — the Second Chances draft-ticket provenance pointer
# (operator-created 2026-07-31 at the Platforms-folder level). Resolved BY NAME
# at create time until the id is visible to this token, then pinned here — the
# FIELD_DESIGNER precedent (ingest/clickup.py): name-matching lights up the
# moment the field is reachable, zero code change.
FIELD_SECOND_CHANCE: Optional[str] = None
SECOND_CHANCE_FIELD_NAME = "Second Chance Of"
PLATFORMS_FOLDER_ID = "91999999017"


# Second-chance drafts are STANDALONE tasks in the TARGET platform's own list —
# never subtasks (operator amendment 2026-07-31: findability as an individual
# ticket). Placement follows the Platform the operator CHOSE, not the original
# post's channel (team case 2026-08-10: a TikTok cut re-run on Instagram files
# with the IG editors; the origin stays provenance in the Second Chance Of
# field + description). List and Platform field derive from the same choice, so
# the list/field contradiction the 2026-07-31 consistency gate blocked cannot
# be expressed at all.
# Platform option label -> Platforms-folder list name (note ClickUp's list is
# "Youtube" while the option label is "YouTube").
SC_TARGET_LISTS: dict[str, str] = {
    "YouTube": "Youtube", "YT Shorts": "YT Shorts", "Instagram": "Instagram",
    "Facebook": "Facebook", "LinkedIn": "LinkedIn", "TikTok": "TikTok",
}

# Channels a second-chance ORIGIN can live on (provenance sanity — an unknown
# channel means the draft handoff is corrupt, not a placement problem).
SC_ORIGIN_CHANNELS = ("youtube", "instagram", "facebook", "linkedin", "tiktok")


def sc_target_list_name(platform_label: Optional[str]) -> str:
    return SC_TARGET_LISTS.get((platform_label or "").strip(), "")

# Parent Event Link (short_text): the RAW SOURCE Drive link, distinct from Final
# Asset Link (the edited asset). Optional at create; written when provided.
FIELD_PARENT_EVENT = "26f74bde-94fb-78c8-d5f0-8b79affd2b49"

# Pipeline-ENTRY status for a freshly-created ticket. An editor then advances it
# standby -> in progress -> ready to post -> complete as they work, so creating at
# "ready to post" would skip their stages and corrupt the pipeline-hygiene funnel.
# We fetch the list's real statuses live (list_statuses) and default to the FIRST
# in pipeline order; this constant is only the fallback when that fetch is empty.
STATUS_DEFAULT = "standby"

SUBMISSION_STANDARD = "standard"
SUBMISSION_REPURPOSED = "repurposed"

# Title-convention pieces for the Drive-name prefill ("[IG] <name> | June - 2026").
PLATFORM_TAGS = {"instagram": "IG", "youtube": "YT", "facebook": "FB", "tiktok": "TikTok",
                 "linkedin": "LinkedIn", "x": "X", "threads": "Threads", "snapchat": "Snap"}
# Obvious non-names that must never become tickets (the 86e1ty9a7 gap).
PLACEHOLDER_NAMES = {"ticket name", "task name", "name", "untitled", "placeholder",
                     "test", "tbd", "todo", "asset submission", "new ticket", "new task"}
_NAME_EXTENSION = re.compile(r"\.[a-z0-9]{2,4}$", re.IGNORECASE)
# Deliberately conservative: "export" stays OUT of the junk list — real titles
# end in words like "Export"; only unambiguous version markers strip.
_NAME_VERSION_TAIL = re.compile(r"([_\-\s.]+(v\d+|final\d*|master|copy\d*|draft\d*))+$",
                                re.IGNORECASE)


def suggest_task_name(drive_name: Optional[str], platform_label: str,
                      monthly_label: str) -> Optional[str]:
    """Compose the team's title convention from a Drive file/folder name:
    "[<tag>] <cleaned name> | <Month - Year>". Strips extensions and trailing
    version junk (_v3, _FINAL, -export…); None when nothing usable remains."""
    if not drive_name:
        return None
    base = _NAME_EXTENSION.sub("", drive_name.strip())
    base = _NAME_VERSION_TAIL.sub("", base)
    base = re.sub(r"[_]+", " ", base)
    base = re.sub(r"\s{2,}", " ", base).strip(" -_.")
    if not base:
        return None
    tag = PLATFORM_TAGS.get((platform_label or "").lower(), platform_label or "Asset")
    return f"[{tag}] {base} | {monthly_label}"

_MONTHS = (
    "January", "February", "March", "April", "May", "June",
    "July", "August", "September", "October", "November", "December",
)
_MONTH_INDEX = {m.lower(): i + 1 for i, m in enumerate(_MONTHS)}

# The EXACT monthly-parent name shape ("June - 2026") that month_label() composes
# and find_monthly_parent/ensure_monthly_parent match. Deliberately strict: the
# Parent Events list also holds look-alikes that are NOT the monthly parent —
# "July 2026" (no hyphen, a separate task) and the localized lanes
# "[Spanish] June | 2026", "[Chinese] June | 2026"… Offering one of those as the
# month parent would file tickets into a dead container.
MONTH_PARENT_RE = re.compile(
    r"^\s*(" + "|".join(_MONTHS) + r")\s*-\s*(\d{4})\s*$", re.IGNORECASE)

# Page budget for the Parent event dropdown. The list is ~26 pages / ~26s in
# full — far too slow for a form open. 2 pages ≈ 3s and covers ~4 months of
# events (measured 2026-07-22: 172 dated parents back past late March, plus all
# 4 month parents), well beyond event_routing's 45-day window. This is a REAL
# cap and is reported as one, never silently truncated.
PARENT_OPTIONS_MAX_PAGES = 2


# --------------------------------------------------------------------------- #
# Config
# --------------------------------------------------------------------------- #
class WriteConfigError(RuntimeError):
    pass


def load_write_config() -> dict[str, str]:
    import os

    token = os.environ.get("CLICKUP_API_TOKEN")
    workspace = os.environ.get("CLICKUP_WORKSPACE_ID")
    missing = [n for n, v in (("CLICKUP_API_TOKEN", token), ("CLICKUP_WORKSPACE_ID", workspace)) if not v]
    if missing:
        raise WriteConfigError("Missing required env var(s): " + ", ".join(missing))
    return {
        "token": token,
        "workspace_id": workspace,
        "parent_events_list_id": PARENT_EVENTS_LIST_ID,
    }


# --------------------------------------------------------------------------- #
# Pure helpers — time + platform options (no I/O)
# --------------------------------------------------------------------------- #
def _est_now() -> datetime:
    """Now in US Eastern. zoneinfo handles EST/EDT; falls back to fixed -5 if the
    tz database is unavailable (only matters within a few hours of month rollover)."""
    try:
        from zoneinfo import ZoneInfo

        return datetime.now(ZoneInfo("America/New_York"))
    except Exception:
        return datetime.now(timezone(timedelta(hours=-5)))


def month_label(dt: Optional[datetime] = None) -> str:
    """The monthly-parent ticket name, e.g. 'June - 2026'. Locale-proof (fixed
    English month names, not strftime). EST-anchored when dt is omitted."""
    dt = dt or _est_now()
    return f"{_MONTHS[dt.month - 1]} - {dt.year}"


def date_to_ms(value: Optional[str]) -> Optional[int]:
    """'YYYY-MM-DD' -> epoch millis (UTC midnight). None on anything unparseable."""
    if not value:
        return None
    try:
        dt = datetime.strptime(value[:10], "%Y-%m-%d").replace(tzinfo=timezone.utc)
        return int(dt.timestamp() * 1000)
    except (ValueError, TypeError):
        return None


def rfc3339_to_ms(value: Optional[str]) -> Optional[int]:
    """Drive RFC3339 createdTime ('2026-05-01T12:00:00.000Z') -> epoch millis."""
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return int(dt.timestamp() * 1000)
    except (ValueError, TypeError):
        return date_to_ms(value[:10])


def filter_platform_options(options: list[dict[str, Any]]) -> list[dict[str, str]]:
    """Drop the junk pasted-URL option(s) from the Platform dropdown, keeping the
    real platform labels in their ClickUp order. Pure."""
    out: list[dict[str, str]] = []
    for opt in options or []:
        name = (opt.get("name") or "").strip()
        if not name or name.lower().startswith(("http://", "https://")):
            continue
        out.append({"id": opt.get("id"), "label": name})
    return out


# --------------------------------------------------------------------------- #
# ClickUp write client (thin REST, 429-aware)
# --------------------------------------------------------------------------- #
_CLIENT_CACHE: dict = {}


def shared_client(token: str) -> "WriteClient":
    """A per-token WriteClient whose HTTP connection is REUSED across requests.

    🔴 WHY. WriteClient already holds a requests.Session, so connections pool
    within one instance — but every caller built a NEW instance per request, so
    the pool was discarded each time and each call paid a fresh TLS handshake.
    Measured against production ClickUp on 2026-10-03:

        first call on a new Session   1681ms
        second call, same Session      225ms
        third call, same Session       258ms

    An affirm makes TWO calls (set_live_link, then verify_live_link), so a
    reviewer paid roughly 1.9s of connection setup per click for work costing
    ~0.5s. Reusing the client makes every click after the first cheap.

    KEYED ON THE CLASS OBJECT, not just the token. Tests monkeypatch
    cw.WriteClient, and a cache keyed on token alone would hand them a real
    client cached by an earlier test — a cross-test leak that is exactly the
    kind of hidden state that makes a suite pass for the wrong reason. Keying on
    the current WriteClient object means replacing it invalidates the cache for
    free.

    No timeout argument: WriteClient owns its own default, and threading one
    through here would mean a caller could silently hold two clients for the
    same token. Per-process by design — a connection pool is state that SHOULD
    be per-worker, unlike the module-level mutables that made admin reads lie.
    """
    key = (id(WriteClient), token)
    client = _CLIENT_CACHE.get(key)
    if client is None:
        client = WriteClient(token)
        _CLIENT_CACHE.clear()          # only one live client at a time
        _CLIENT_CACHE[key] = client
    return client


class WriteClient:
    def __init__(self, token: str, timeout: int = 30):
        self._s = requests.Session()
        self._s.headers.update({"Authorization": token, "Content-Type": "application/json"})
        self._t = timeout

    def _req(self, method: str, path: str, *, params: Optional[list] = None,
             body: Optional[dict] = None) -> dict[str, Any]:
        url = f"{CLICKUP_API_BASE}{path}"
        resp = None
        for attempt in range(5):
            resp = self._s.request(method, url, params=params, json=body, timeout=self._t)
            if resp.status_code == 429:
                wait = float(resp.headers.get("Retry-After", 2 ** attempt))
                time.sleep(min(wait, 30))
                continue
            resp.raise_for_status()
            return resp.json() if resp.content else {}
        resp.raise_for_status()
        return {}

    def get(self, path, params=None):
        return self._req("GET", path, params=params)

    def post(self, path, body):
        return self._req("POST", path, body=body)

    def put(self, path, body):
        return self._req("PUT", path, body=body)


# --------------------------------------------------------------------------- #
# Network reads
# --------------------------------------------------------------------------- #
def list_members(client: WriteClient, workspace_id: str) -> list[dict[str, Any]]:
    """Workspace members as [{id, username, email}] (those with an email — the ones
    we can resolve a Drive owner against). Sorted by username for the UI picker."""
    data = client.get("/team")
    out: list[dict[str, Any]] = []
    for team in data.get("teams", []):
        if str(team.get("id")) != str(workspace_id):
            continue
        for m in team.get("members", []):
            u = m.get("user") or {}
            email = (u.get("email") or "").strip()
            if not email:
                continue
            out.append({"id": u.get("id"), "username": u.get("username") or email, "email": email})
    out.sort(key=lambda r: (r["username"] or "").lower())
    return out


def member_maps(members: list[dict[str, Any]]) -> tuple[dict, dict]:
    """(_by_id, _by_email_lower) lookup maps for resolution."""
    by_id = {str(m["id"]): m for m in members}
    by_email = {(m["email"] or "").strip().lower(): m for m in members if m.get("email")}
    return by_id, by_email


def platform_options(client: WriteClient, list_id: str = PARENT_EVENTS_LIST_ID) -> list[dict[str, str]]:
    """Live Platform dropdown options (id + label), junk filtered. Fetched live so
    option ids never drift out of sync with ClickUp."""
    data = client.get(f"/list/{list_id}/field")
    field = next((f for f in data.get("fields", []) if f.get("id") == FIELD_PLATFORM), None)
    opts = ((field or {}).get("type_config") or {}).get("options") or []
    return filter_platform_options(opts)


def _pipeline_statuses(raw: Any) -> list[dict[str, Any]]:
    """Normalize a ClickUp `statuses` array into PIPELINE ORDER (by orderindex).
    Each: {status, color, type, orderindex}."""
    out: list[dict[str, Any]] = []
    for s in raw or []:
        name = (s.get("status") or "").strip()
        if name:
            out.append({"status": name, "color": s.get("color"),
                        "type": s.get("type"), "orderindex": s.get("orderindex")})
    out.sort(key=lambda s: float(s["orderindex"]) if s.get("orderindex") is not None else 1e9)
    return out


def list_statuses(client: WriteClient, list_id: str = PARENT_EVENTS_LIST_ID) -> list[dict[str, Any]]:
    """The list's workflow statuses, fetched live so the form's Status dropdown
    self-maintains — e.g. standby -> in progress -> ready to post -> complete."""
    return _pipeline_statuses(client.get(f"/list/{list_id}").get("statuses"))


def platform_folder_statuses(client: WriteClient) -> list[dict[str, Any]]:
    """The Platforms FOLDER's status set — what a second-chance draft's Status
    select should offer, since SC drafts file in a platform list, not Parent
    Events (whose "ready to post" no platform list has; a payload carrying it
    400s — live 2026-08-11). The folder set is the shared workflow of its lists
    (status_group cat_<folder>); a per-list override still gets caught by the
    per-target validation at preview/create, which stays authoritative."""
    return _pipeline_statuses(client.get(f"/folder/{PLATFORMS_FOLDER_ID}").get("statuses"))


def find_monthly_parent(client: WriteClient, label: str,
                        list_id: str = PARENT_EVENTS_LIST_ID) -> Optional[dict[str, Any]]:
    """The Parent Events top-level task named `label` (e.g. 'June - 2026'), or None.
    Pages top-level tasks only (subtasks=false) — monthly parents are top-level."""
    target = label.strip().lower()
    page = 0
    while page <= 25:
        data = client.get(
            f"/list/{list_id}/task",
            params=[("archived", "false"), ("subtasks", "false"),
                    ("include_closed", "true"), ("page", str(page))],
        )
        tasks = data.get("tasks", [])
        for t in tasks:
            if (t.get("name") or "").strip().lower() == target:
                return {"id": t.get("id"), "name": t.get("name"),
                        "status": (t.get("status") or {}).get("status")}
        if data.get("last_page") is True or not tasks:
            break
        page += 1
    return None


def _classify_parent(task: dict[str, Any]) -> tuple[Optional[dict[str, Any]], str]:
    """(option, reason). The reason is what makes a REJECTION explainable —
    "archive era" and "not a parent-event name" are different facts and the
    operator can only act on the accurate one."""
    name = (task.get("name") or "").strip()
    task_id = str(task.get("id") or "")
    if not name or not task_id:
        return None, "unnamed"
    base = {"task_id": task_id, "name": name,
            "status": ((task.get("status") or {}).get("status")
                       if isinstance(task.get("status"), dict) else None),
            "url": task.get("url")}

    parsed = parse_event_name(name)
    if parsed:
        # Archive-era parents (2007-2025 bulk import) are not filing targets —
        # the same live-only rule the registry and the create form already apply.
        if parsed["era"] != "live":
            return None, "archive_era"
        return {**base, "kind": "event", "event_date": parsed["event_date"],
                "event_name": parsed["event_name"],
                "sort_key": parsed["event_date"]}, "ok"

    m = MONTH_PARENT_RE.match(name)
    if m:
        year, month = int(m.group(2)), _MONTH_INDEX[m.group(1).lower()]
        # Provably the SAME string ensure_monthly_parent targets — the regex
        # alone would also accept "June-2026" / "July -2026", which are
        # different tasks and would file into a dead container.
        if name != month_label(datetime(year, month, 1)):
            return None, "month_not_canonical"
        # Same live-era floor the dated parents get; the asymmetry was
        # unintentional (an archive-era month is not a filing target either).
        if f"{year:04d}-{month:02d}-01" < LIVE_ERA_START:
            return None, "archive_era"
        return {**base, "kind": "month", "event_date": None,
                "event_name": None, "sort_key": f"{year:04d}-{month:02d}"}, "ok"
    return None, "not_a_parent_event"


def classify_parent_option(task: dict[str, Any]) -> Optional[dict[str, Any]]:
    """Classify ONE top-level Parent-Events task as a dropdown option, or None
    when it is neither a live-era dated event nor a live-era month parent. PURE.

    Dated events reuse the REGISTRY's own detector (parse_event_name), so the
    dropdown and the event-routing matcher can never disagree about what a dated
    parent is. `sort_key` is a single newest-first ordering key within each kind.
    """
    return _classify_parent(task)[0]


def list_parent_options(client: WriteClient, list_id: str = PARENT_EVENTS_LIST_ID,
                        max_pages: int = PARENT_OPTIONS_MAX_PAGES) -> dict[str, Any]:
    """The Parent-event dropdown's source: top-level tasks from the first
    `max_pages` pages, split into dated events and month parents, each
    newest-first.

    LIVE, not the local parent_events registry — deliberately (recon 2026-07-22):
    the registry CANNOT hold month parents at all (its detector is
    `YYYY-MM-DD | Name`, which "July - 2026" can never match), and it lags the
    sync by up to a day while same-week events ("Fanatics Day 1-4") are exactly
    what a fresh clip ticket gets filed under.

    `capped` is True when the page budget stopped us before the list ended — the
    UI states it, so a truncated dropdown never reads as the complete list.
    """
    pages: list[list[dict]] = []
    last_page_seen = False

    def _fetch(page: int) -> dict[str, Any]:
        return client.get(
            f"/list/{list_id}/task",
            params=[("archived", "false"), ("subtasks", "false"),
                    ("include_closed", "true"), ("page", str(page))],
        )

    # The pages are independent GETs — fetch them concurrently (the same
    # requests.Session-on-threads pattern gather_context already uses).
    with ThreadPoolExecutor(max_workers=max(1, max_pages)) as ex:
        for data in ex.map(_fetch, range(max_pages)):
            tasks = data.get("tasks") or []
            pages.append(tasks)
            # `last_page` may be ABSENT — the same quirk find_monthly_parent and
            # the ingest already guard ("an empty page ends it"). Without this,
            # a list that genuinely ended reports capped=True and the UI tells
            # the operator events are missing when none are.
            if data.get("last_page") is True or not tasks:
                last_page_seen = True

    events: list[dict] = []
    months: list[dict] = []
    seen: set[str] = set()
    scanned = 0
    for tasks in pages:
        scanned += len(tasks)
        for t in tasks:
            opt = classify_parent_option(t)
            if not opt or opt["task_id"] in seen:
                continue
            seen.add(opt["task_id"])
            (events if opt["kind"] == "event" else months).append(opt)

    # Newest first, explicitly — never trust ClickUp's default page order.
    # task_id breaks ties so the order is deterministic across calls.
    events.sort(key=lambda o: (o["sort_key"], o["task_id"]), reverse=True)
    months.sort(key=lambda o: (o["sort_key"], o["task_id"]), reverse=True)
    return {
        "events": events,
        "months": months,
        "capped": not last_page_seen,
        "pages_scanned": len(pages),
        "tasks_scanned": scanned,
        "oldest_event_date": events[-1]["event_date"] if events else None,
    }


def verify_parent_option(client: WriteClient, task_id: str,
                         list_id: str = PARENT_EVENTS_LIST_ID) -> dict[str, Any]:
    """Confirm a dropdown-chosen parent is a REAL, top-level Parent-Events task,
    and return its current name/status. One cheap GET.

    This is the manual override's gate, and it is deliberately NOT
    "is it still in the dropdown window": an event that scrolled past the page
    budget between form open and create is perfectly valid to file under, while
    a task that is a subtask, lives in another list, or no longer exists is not.
    Checking the task itself is both stricter and more stable than checking
    window membership.
    """
    # Operator-supplied id goes straight into a URL path — keep it to the shape
    # ClickUp actually issues so it can never traverse into another endpoint.
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", str(task_id or "")):
        return {"ok": False, "reason": "bad_id",
                "detail": "That doesn't look like a ClickUp task id."}
    try:
        task = client.get(f"/task/{task_id}")
    except requests.HTTPError as exc:
        status = getattr(getattr(exc, "response", None), "status_code", None)
        if status in (401, 403, 404):
            return {"ok": False, "reason": "not_found",
                    "detail": f"No such ClickUp task (HTTP {status})."}
        raise
    # The response must be the task we ASKED for — this function's own contract,
    # not something a caller in another module is left to enforce.
    if str(task.get("id") or "") != str(task_id):
        return {"ok": False, "reason": "id_mismatch",
                "detail": "ClickUp returned a different task than the one requested."}
    if task.get("parent"):
        return {"ok": False, "reason": "not_top_level",
                "detail": "That task is a subtask, not a parent event."}
    if task.get("archived"):
        # The listing excludes archived parents (archived=false); the write gate
        # must not be the weaker predicate, or a parent archived between form
        # open and create would silently take the ticket into a container every
        # downstream read excludes.
        return {"ok": False, "reason": "archived",
                "detail": "That parent event is archived in ClickUp."}
    actual_list = str((task.get("list") or {}).get("id") or "")
    if actual_list != str(list_id):
        return {"ok": False, "reason": "wrong_list",
                "detail": "That task isn't in the Parent Events list."}
    opt, reason = _classify_parent(task)
    if not opt:
        return {"ok": False, "reason": reason, "detail": {
            "archive_era": "That event is archive-era (before "
                           f"{LIVE_ERA_START}) — pick a current event.",
            "month_not_canonical": "That looks like a month parent but isn't the "
                                   "canonical “Month - YYYY” task.",
        }.get(reason, "That task is neither a dated event "
                      "(`YYYY-MM-DD | Name`) nor a month parent.")}
    return {"ok": True, "option": opt}


def ensure_monthly_parent(client: WriteClient, label: str,
                          list_id: str = PARENT_EVENTS_LIST_ID) -> tuple[str, bool]:
    """Return (parent_task_id, created). Creates the '[Month] - YYYY' parent in the
    Parent Events list if this is the month's first ticket. WRITE."""
    found = find_monthly_parent(client, label, list_id)
    if found:
        return str(found["id"]), False
    created = client.post(f"/list/{list_id}/task", {"name": label})
    return str(created.get("id")), True


# --------------------------------------------------------------------------- #
# Pure resolution — build the confirm-before-create plan (NO I/O)
# --------------------------------------------------------------------------- #
def _match_event_candidates(task_name: str, live_events: Optional[list[dict[str, Any]]],
                            title_df: Optional[dict[str, int]],
                            today: Optional[Any]) -> list[dict[str, Any]]:
    """Routing candidates for the resolved name, each with a human `why` line
    for the confirmation card. Pure (the registry rows are passed in)."""
    if not task_name or not live_events:
        return []
    from ingest import event_routing  # local import keeps module load light

    out = []
    for c in event_routing.match_events(task_name, live_events,
                                        today=today or _est_now().date(),
                                        title_df=title_df):
        out.append({**c, "why": event_routing.describe_evidence(c)})
    return out


def _member_public(m: Optional[dict], source: str) -> Optional[dict]:
    if not m:
        return None
    return {"id": m.get("id"), "username": m.get("username"), "email": m.get("email"), "source": source}


def pick_platform(options: list[dict[str, str]],
                  inputs: dict[str, Any]) -> Optional[dict[str, str]]:
    """The chosen Platform option (id preferred; label as a fallback). ONE
    matcher shared by resolve_submission and preview()'s target-status
    prefetch, so the list the statuses come from can never diverge from the
    list the resolution files into."""
    pid = (inputs.get("platform_id") or "").strip()
    plabel = (inputs.get("platform_label") or "").strip()
    plat = None
    if pid:
        plat = next((o for o in options if o["id"] == pid), None)
    if not plat and plabel:
        plat = next((o for o in options if o["label"].lower() == plabel.lower()), None)
    return plat


def resolve_submission(
    inputs: dict[str, Any],
    *,
    options: list[dict[str, str]],
    members_by_id: dict[str, Any],
    members_by_email: dict[str, Any],
    drive_meta: dict[str, Any],
    monthly_parent: Optional[dict[str, Any]],
    monthly_label: str,
    statuses: Optional[list[dict[str, Any]]] = None,
    sc_statuses: Optional[list[dict[str, Any]]] = None,
    session_email: Optional[str] = None,
    parent_meta: Optional[dict[str, Any]] = None,
    stage: str = "create",
    live_events: Optional[list[dict[str, Any]]] = None,
    title_df: Optional[dict[str, int]] = None,
    today: Optional[Any] = None,
    manual_parent: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    """Compute the full ticket plan from already-fetched data. PURE — no network.

    Returns every field the create will use, plus `warnings` (non-blocking) and
    `errors` (block create). `ready` is True iff there are no errors.

    `stage` ('preview' | 'create') controls the NAME GUARD only: at preview an
    empty name is fine whenever a Drive link is present (the prefill fires at
    preview — blocking there made the prefill unreachable) and a placeholder
    name warns; at create both block. The default is the strict stage so every
    direct caller gets create semantics unless it opts into preview.

    `drive_meta` is the FINAL ASSET link's Drive metadata (now optional — pass
    {} when the asset doesn't exist yet); `parent_meta` is the REQUIRED Parent
    Event Link's. Name prefill and owner/created-time resolution read the asset
    first, then fall back to the parent event.

    `statuses` is the SUBMITTING pipeline's status set (the Parent Events
    list); `sc_statuses` is the TARGET platform list's — second-chance drafts
    file in a platform list, whose workflow is narrower ("ready to post"
    exists only on Parent Events; ClickUp 400s the whole create when the
    payload carries it — live 2026-08-11 09:45Z, {"err":"Status not found"}).
    None means the caller couldn't resolve a target (unmatched platform, list
    missing from the folder) — validation then falls back to `statuses`, and
    the create either blocks on those same unresolved facts or ClickUp's
    refusal surfaces loudly with its reason."""
    warnings: list[str] = []
    errors: list[str] = []
    parent_meta = parent_meta or {}

    # --- Second-chance draft (Second Chances card button) ---
    # Carries the provenance pointer + placement facts through the SAME flow:
    # nothing else about resolution changes (name/platform/assignee/parent
    # gates all still apply). Placement + field write happen in create().
    second_chance = None
    sc_of = (inputs.get("second_chance_of") or "").strip()
    if sc_of:
        second_chance = {
            "post_id": sc_of,
            "channel": (inputs.get("second_chance_channel") or "").strip(),
            "post_format": (inputs.get("second_chance_format") or "").strip() or None,
        }
        if second_chance["channel"] not in SC_ORIGIN_CHANNELS:
            errors.append("Second-chance draft carries an unknown original "
                          f"channel “{second_chance['channel']}” — re-draft it "
                          "from the Second Chances card.")
        # Shape guard (review #7): the field value is the canonical counting
        # link; whitespace or an essay in it becomes a permanently-unlinked
        # provenance row AND a garbage ClickUp field. Reject early.
        if re.search(r"\s", sc_of) or len(sc_of) > 200:
            errors.append("second_chance_of must be a canonical post id "
                          "(no whitespace, ≤200 chars).")


    # --- Platform (option id preferred; label accepted as a fallback) ---
    plat = pick_platform(options, inputs)
    plabel = (inputs.get("platform_label") or "").strip()
    if not plat:
        errors.append("Pick a Platform.")
    elif second_chance is not None:
        # The chosen Platform IS the placement (cross-platform re-runs are
        # first-class, team case 2026-08-10): the draft files in the chosen
        # platform's list and the field carries the same choice, so the two
        # can never contradict. Only a platform with no list in the
        # Platforms folder blocks — there is nowhere honest to file it.
        target_list = sc_target_list_name(plat.get("label"))
        if not target_list:
            supported = ", ".join(SC_TARGET_LISTS)
            errors.append(
                f"Second-chance drafts can re-run on {supported} — "
                f"“{plat.get('label')}” has no platform list to file in.")
        else:
            second_chance["list_name"] = target_list

    # --- Drive links: BOTH fully optional, individually and jointly (tickets are
    # often created before the final asset exists — editors download YouTube
    # assets and add the Final Asset Link later). When present, each must still
    # be a parseable Drive URL. ---
    drive_url_in = (inputs.get("drive_url") or "").strip()
    if drive_url_in and not drive_meta.get("file_id") and not drive_meta.get("kind"):
        errors.append("Final Asset Link isn't a valid Google Drive file or folder URL "
                      "— fix it or leave it blank (it's optional).")
    parent_event_url = (inputs.get("parent_event_url") or "").strip()
    if parent_event_url and "drive.google" not in parent_event_url:
        errors.append("Parent Event Link must be a Google Drive URL (or leave it blank).")
    if not drive_url_in and not parent_event_url:
        # Gentle, non-blocking: a zero-link ticket is creatable but invisible to
        # the matcher until an asset link lands.
        warnings.append("No Drive link yet — add the Final Asset Link later so this "
                        "ticket's asset can be matched and credited.")

    # --- Task name: load-bearing (platform/month parse from titles at ingest and
    # the matcher reads them as hooks). A convention-true suggestion is composed
    # from the FINAL ASSET's Drive name when present, else the PARENT EVENT item's
    # name. Empty and placeholder names BLOCK the create (the 86e1ty9a7 "TICKET
    # NAME" gap) but NOT the preview — the prefill fires at preview, so blocking
    # there made it unreachable (the empty-name-preview bug). ---
    raw_name = (inputs.get("task_name") or "").strip()
    plat_label = plat["label"] if plat else (plabel or "Asset")
    # SC drafts get NO suggestion at all (review #1): the UI auto-fills a
    # pristine name field from suggested_task_name at preview, which would
    # resurrect exactly the title inheritance the free-title decision retired
    # — a Drive/parent-derived name the editor never wrote.
    suggested = None if second_chance is not None else suggest_task_name(
        drive_meta.get("name") or parent_meta.get("name"), plat_label, monthly_label)
    norm_name = re.sub(r"\s{2,}", " ", re.sub(r"[^a-z0-9 ]+", " ", raw_name.lower())).strip()
    has_drive_source = bool(drive_meta.get("file_id") or drive_meta.get("kind")
                            or parent_meta.get("file_id") or parent_meta.get("kind"))
    if not raw_name:
        # SC drafts require the name at BOTH stages (2026-08-11 chip): the
        # create-only guard let preview claim "Ready" on an unnamed draft,
        # then create refused — a confirm card promising a write it would not
        # perform. The preview-permissive rationale (let the prefill fire
        # first) is a Drive-suggestion mechanism SC drafts deliberately lack.
        if second_chance is not None:
            errors.append("Name the re-edit ticket — second-chance titles are fully free "
                          "(the chance marker travels in the Second Chance Of field and the "
                          "description line, never the name), so there is no suggestion to "
                          "fall back on.")
        elif stage == "create" or not has_drive_source:
            errors.append("Give the ticket a name — titles carry the platform, format and month "
                          "downstream." + (" One is prefilled from the Drive asset; edit it freely."
                                           if suggested else ""))
    elif second_chance is not None and re.search(
            r"(second[\s\-]+chance|\b\d+(st|nd|rd|th)[\s\-]+chance\b)", raw_name, re.I):
        errors.append("Drop the chance marker from the name — it now lives in the "
                      "Second Chance Of field and the description line. Name the "
                      "ticket after the new cut's own hook.")
    elif norm_name in PLACEHOLDER_NAMES:
        msg = f"“{raw_name}” looks like a placeholder — give the ticket its real title."
        (errors if stage == "create" else warnings).append(msg)
    task_name = raw_name if (second_chance is not None) else (raw_name or suggested or "")

    # --- Drive resolution state (reported once, for whichever links are present) ---
    if drive_meta.get("error"):
        warnings.append(f"Final Asset Link: {drive_meta['error']}")
    if parent_meta.get("error"):
        warnings.append(f"Parent Event Link: {parent_meta['error']}")
    any_meta_present = bool(drive_url_in or parent_event_url)
    if any_meta_present and not (drive_meta.get("configured") or parent_meta.get("configured")) \
            and not (drive_meta.get("error") or parent_meta.get("error")):
        warnings.append("Drive owner auto-resolution is off — pick the assignee/ideator by hand.")

    # --- Assignee: ALWAYS REQUIRED — the attribution floor (the assignee is the
    # strongest credit signal; a zero-link, zero-assignee ticket is a born
    # orphan). Resolution: manual override > Drive owner (final asset first,
    # then the parent event — whichever link is present) > the LOGGED-IN USER
    # (session email -> member lookup, the Ideator's mechanism) > blocked. ---
    owner_email = drive_meta.get("owner_email") or parent_meta.get("owner_email")
    assignee = None
    a_id = inputs.get("assignee_user_id")
    session_lower = (session_email or "").strip().lower()
    if a_id not in (None, ""):
        m = members_by_id.get(str(a_id))
        if m:
            assignee = _member_public(m, "manual")
        else:
            errors.append("Chosen assignee is not a workspace member.")
    elif owner_email:
        m = members_by_email.get(owner_email.strip().lower())
        if m:
            assignee = _member_public(m, "drive_owner")
        else:
            warnings.append(
                f"Drive owner {owner_email} isn't a workspace member — pick an assignee."
            )
    elif session_lower:
        # No resolvable owner (zero links, or Drive resolution off): default to
        # the person filing the ticket. The email-mismatch edge warns and falls
        # through to the blocking error — never silently dropped.
        m = members_by_email.get(session_lower)
        if m:
            assignee = _member_public(m, "session")
        else:
            warnings.append(
                f"Signed-in account {session_lower} isn't a ClickUp workspace member — "
                "pick the assignee manually.")
    if not assignee:
        errors.append("Every ticket needs an assignee so the work is credited.")

    # --- Ideator: manual override > the LOGGED-IN CREATOR (session email) > unset
    # with a loud warning. Repurposed still demands a manual OG owner. The old
    # "Standard -> Drive owner is the Ideator" default is gone: the person
    # submitting the ticket is the Ideator, and a session that doesn't resolve
    # to a workspace member is surfaced, never silently left empty. ---
    submission = (inputs.get("submission_type") or SUBMISSION_STANDARD).strip().lower()
    ideator = None
    i_id = inputs.get("ideator_user_id")
    if i_id not in (None, ""):
        m = members_by_id.get(str(i_id))
        if m:
            ideator = _member_public(m, "manual")
        else:
            errors.append("Chosen Ideator (OG owner) is not a workspace member.")
    elif submission == SUBMISSION_REPURPOSED:
        errors.append("Repurposed submissions need an OG owner (Ideator) — pick one.")
    else:
        email = (session_email or "").strip().lower()
        m = members_by_email.get(email) if email else None
        if m:
            ideator = _member_public(m, "session")
        elif email:
            warnings.append(
                f"Signed-in account {email} isn't a ClickUp workspace member — "
                "Ideator left unset; pick one manually if needed.")
        else:
            warnings.append("No signed-in user to set as Ideator — left unset; "
                            "pick one manually if needed.")

    # --- Start + Due = Drive createdTime (override > asset > parent event > today) ---
    sd_override = (inputs.get("start_due") or "").strip()
    created_time = drive_meta.get("created_time") or parent_meta.get("created_time")
    if sd_override:
        ms, src = date_to_ms(sd_override), "manual"
    elif created_time:
        ms, src = rfc3339_to_ms(created_time), "drive_created"
    else:
        ms, src = date_to_ms(_est_now().strftime("%Y-%m-%d")), "default_today"
        warnings.append("No Drive createdTime available — Start/Due default to today; adjust if needed.")
    start_due = {"ms": ms, "iso": _ms_to_date(ms), "source": src} if ms else None

    # --- Monthly parent (report only; create happens at write time) ---
    mp = {
        "label": monthly_label,
        "exists": bool(monthly_parent),
        "id": (monthly_parent or {}).get("id"),
    }

    # --- Parent routing: event-aware, NEVER SILENT. When the resolved name
    # references a recent live event, the matched dated parent is PROPOSED
    # (pre-selected in the confirmation step, visible and changeable, with the
    # monthly parent as the explicit alternative). An explicit `parent_choice`
    # from the confirmed card always wins; a choice naming an event the
    # re-resolved name/registry no longer matches BLOCKS the create (stale
    # confirmation -> re-preview), because writing under an unshown parent
    # would be silent. No match and no choice -> the monthly default. ---
    candidates = _match_event_candidates(task_name, live_events, title_df, today)
    choice = inputs.get("parent_choice") or {}
    choice_type = (choice.get("type") or "").strip().lower() if isinstance(choice, dict) else ""
    chosen_event = None
    parent_source = "default"
    if choice_type == "monthly":
        parent_source = "manual"
    elif choice_type == "event":
        want = str(choice.get("task_id") or "")
        chosen_event = next((c for c in candidates if c["task_id"] == want), None)
        if chosen_event:
            parent_source = "manual"
        else:
            errors.append("The chosen event parent can't be re-verified against this ticket "
                          "name right now — re-preview and confirm the parent again.")
    elif choice_type == "event_manual":
        # Operator override from the Parent-event dropdown — validated against
        # ClickUp ITSELF (verify_parent_option), not against the matcher's
        # candidate list. That is the whole point of the override: the dropdown
        # offers every recent parent, including ones no name-evidence rule would
        # ever propose. The matcher-gated "event" path above is untouched.
        want = str(choice.get("task_id") or "").strip()
        if not want:
            errors.append("No parent event chosen — pick one from the dropdown, or "
                          "leave it unset to use the monthly parent.")
        elif manual_parent is None:
            errors.append("The chosen parent event couldn't be checked against ClickUp "
                          "right now — re-preview and confirm the parent again.")
        elif manual_parent.get("reason") == "unreachable":
            # A ClickUp outage is NOT a bad parent choice — telling the operator
            # their pick was "rejected" points them at the wrong fix.
            errors.append("Couldn't reach ClickUp to check the chosen parent event — "
                          "try the preview again in a moment. "
                          + (manual_parent.get("detail") or ""))
        elif not manual_parent.get("ok"):
            errors.append("Chosen parent event rejected: "
                          + (manual_parent.get("detail") or "not a usable parent event."))
        elif str((manual_parent.get("option") or {}).get("task_id")) != want:
            errors.append("The verified parent doesn't match the one that was chosen — "
                          "re-preview and confirm the parent again.")
        else:
            opt = manual_parent["option"]
            chosen_event = {
                "task_id": opt["task_id"],
                "name": opt["name"],
                "kind": opt["kind"],          # 'event' | 'month' — kept so the
                "evidence": None,             # confirmation label stays accurate
                "why": ("Chosen from the Parent event dropdown"
                        + (" (month parent)." if opt["kind"] == "month" else ".")),
            }
            parent_source = "manual_override"
    elif choice_type:
        errors.append(f"Unknown parent_choice type “{choice_type}”.")
    elif candidates and stage != "create":
        # Preview proposes the top match (pre-selected on the card).
        chosen_event = candidates[0]
        parent_source = "matched"
    elif candidates:
        # CREATE with candidates but NO explicit choice: the card that was
        # confirmed may never have shown this match (a registry refresh between
        # preview and create — the review's monthly-previewed -> event-at-create
        # race). Routing would write under an unshown parent, so the write goes
        # to the MONTHLY default and says so; the UI always sends an explicit
        # choice, so this path is stale clients and programmatic callers only.
        warnings.append(f"The name matches event “{candidates[0]['name']}” but no parent "
                        "was confirmed — filed under the monthly parent; re-preview to "
                        "route it under the event.")
    parent_plan = {
        "mode": "event" if chosen_event else "monthly",
        "source": parent_source,
        "event": chosen_event,          # {task_id, name, evidence, why} | None
        "candidates": candidates,       # every match — the UI lists ALL of them
        "monthly": mp,                  # always present: the explicit alternative
    }
    if not monthly_parent and not chosen_event:
        warnings.append(f"Monthly parent “{monthly_label}” doesn't exist yet — it will be created.")

    # --- Status: default to the pipeline ENTRY (standby); editors advance it later.
    # An explicit status is validated against the real statuses OF THE LIST THE
    # WRITE TARGETS: second-chance drafts file in a platform list, whose
    # workflow is narrower than Parent Events' ("ready to post" exists only
    # there) — validating an SC draft against the Parent Events set passed a
    # status ClickUp then 400'd wholesale ("Status not found", live 2026-08-11:
    # the whole create refused over the status while the banner pointed at the
    # list). Target statuses ride in via `sc_statuses`; see the docstring for
    # the None fallback. ---
    status_source = sc_statuses if (second_chance is not None
                                    and sc_statuses is not None) else statuses
    allowed = [s.get("status") for s in (status_source or []) if s.get("status")]
    allowed_lower = {a.lower() for a in allowed}
    req_status = (inputs.get("status") or "").strip().lower()
    if req_status:
        if allowed and req_status not in allowed_lower:
            if second_chance is not None and sc_statuses is not None:
                errors.append(
                    f"Status “{req_status}” doesn't exist on the "
                    f"“{second_chance.get('list_name') or plat_label}” "
                    f"platform list — it offers: {', '.join(allowed)}. Pick one of "
                    "those (the re-run's editor advances it from there).")
            else:
                errors.append(f"Unknown status “{req_status}”.")
        status = req_status
    else:
        status = allowed[0] if allowed else STATUS_DEFAULT

    # Optional ticket description (the Analyze panel's reformat notes ride here;
    # plain passthrough — empty stays absent, never an empty-string field).
    description = (inputs.get("description") or "").strip() or None

    return {
        "task_name": task_name,
        # Second-chance draft provenance + placement facts (None on normal
        # tickets — the payload/create branches key on its presence).
        "second_chance": second_chance,
        # The convention-true prefill ("[IG] <drive name> | June - 2026"); the UI
        # applies it ONLY while the field is empty/auto-valued, never over typing.
        "suggested_task_name": suggested,
        "description": description,
        "task_name_is_suggested": bool(not raw_name and suggested),
        "submission_type": submission,
        "platform": plat,
        "drive": {
            "url": drive_meta.get("url"),
            "name": drive_meta.get("name"),
            "file_id": drive_meta.get("file_id"),
            "kind": drive_meta.get("kind"),
            "configured": drive_meta.get("configured"),
            "owner_email": drive_meta.get("owner_email"),
            "owner_name": drive_meta.get("owner_name"),
            "created_time": drive_meta.get("created_time"),
            "error": drive_meta.get("error"),
        },
        "assignee": assignee,
        "ideator": ideator,
        "start_due": start_due,
        "status": status,
        # The parent event's resolved Drive identity (name = the event), so the
        # UI can show where the prefill/owner came from when there's no asset.
        "parent_drive": {
            "url": parent_meta.get("url") or (parent_event_url or None),
            "name": parent_meta.get("name"),
            "kind": parent_meta.get("kind"),
            "owner_email": parent_meta.get("owner_email"),
            "error": parent_meta.get("error"),
        },
        "final_asset_link": drive_meta.get("url"),  # -> Final Asset Link custom field (optional)
        "parent_event_link": parent_event_url or None,  # -> Parent Event Link (required)
        "live_link": None,                          # -> Live Link: deliberately EMPTY
        "monthly_parent": mp,
        "parent_plan": parent_plan,
        "warnings": warnings,
        "errors": errors,
        "ready": not errors,
    }


def _ms_to_date(ms: Optional[int]) -> Optional[str]:
    if not ms:
        return None
    return datetime.fromtimestamp(ms / 1000.0, tz=timezone.utc).strftime("%Y-%m-%d")


def build_create_payload(resolved: dict[str, Any], parent_id: Optional[str],
                         second_chance_field_id: Optional[str] = None) -> dict[str, Any]:
    """The ClickUp create-task body. PURE. Ideator is NOT here — it's set via
    the dedicated field endpoint after create (the silent-drop trap). Live Link
    is intentionally absent (populated only at publish time).

    parent_id=None -> a STANDALONE task (the second-chance draft placement:
    operator amendment 2026-07-31 — never a subtask; the parent-event
    association rides the Parent Event Link FIELD only)."""
    custom_fields = []
    if resolved.get("final_asset_link"):  # optional — absent when the asset doesn't exist yet
        custom_fields.append({"id": FIELD_FINAL_ASSET, "value": resolved["final_asset_link"]})
    if resolved.get("parent_event_link"):
        custom_fields.append({"id": FIELD_PARENT_EVENT, "value": resolved["parent_event_link"]})
    if resolved.get("platform"):
        custom_fields.append({"id": FIELD_PLATFORM, "value": resolved["platform"]["id"]})
    if resolved.get("second_chance") and second_chance_field_id:
        custom_fields.append({"id": second_chance_field_id,
                              "value": resolved["second_chance"]["post_id"]})
    body: dict[str, Any] = {
        "name": resolved["task_name"],
        "status": resolved["status"],
        "custom_fields": custom_fields,
    }
    if parent_id is not None:
        body["parent"] = parent_id
    if resolved.get("description"):
        # Optional ticket body. Sent as `markdown_content` (NOT plain `description`)
        # so Markdown renders in ClickUp — the team links timestamps like
        # "[1:13:17](url)" and they must land as clickable links, not literal text.
        # Per ClickUp's Create Task API, `markdown_content` takes precedence over
        # `description` when both are present; we send only the markdown field.
        body["markdown_content"] = resolved["description"]
    if resolved.get("assignee"):
        body["assignees"] = [resolved["assignee"]["id"]]
    if resolved.get("start_due") and resolved["start_due"].get("ms"):
        body["start_date"] = resolved["start_due"]["ms"]
        body["due_date"] = resolved["start_due"]["ms"]
    return body


# --------------------------------------------------------------------------- #
# Ideator write + read-back verification (THE trap)
# --------------------------------------------------------------------------- #
def set_ideator(client: WriteClient, task_id: str, user_id: int) -> None:
    """Set the Ideator users-field via the DEDICATED field endpoint (the reliable
    path for users-type fields). WRITE."""
    client.post(f"/task/{task_id}/field/{FIELD_IDEATOR}", {"value": {"add": [user_id], "rem": []}})


def _ideator_user_ids(task: dict[str, Any]) -> list[str]:
    field = next((f for f in task.get("custom_fields") or [] if f.get("id") == FIELD_IDEATOR), None)
    value = (field or {}).get("value")
    ids: list[str] = []
    for v in value or []:
        if isinstance(v, dict) and v.get("id") is not None:
            ids.append(str(v["id"]))
        elif isinstance(v, (str, int)):
            ids.append(str(v))
    return ids


def verify_ideator(client: WriteClient, task_id: str, expected_user_id: int) -> dict[str, Any]:
    """Read the task back and confirm the Ideator actually persisted. The create /
    set response is NOT trusted — only this read is."""
    task = client.get(f"/task/{task_id}", params=[("custom_fields", "true")])
    persisted = _ideator_user_ids(task)
    return {
        "verified": str(expected_user_id) in persisted,
        "persisted_ids": persisted,
        "expected_id": str(expected_user_id),
    }


def verify_status(client: WriteClient, task_id: str, expected_status: str) -> dict[str, Any]:
    """Read the task back and confirm the chosen status actually persisted."""
    task = client.get(f"/task/{task_id}")
    persisted = ((task.get("status") or {}).get("status") or "").strip().lower()
    expected = (expected_status or "").strip().lower()
    return {"verified": persisted == expected, "persisted": persisted, "expected": expected}


def verify_parent(client: WriteClient, task_id: str, expected_parent_id: str) -> dict[str, Any]:
    """Read the task back and confirm it actually nested under the CONFIRMED
    parent (event or monthly). Same contract as the Ideator/status read-backs:
    the create response is never trusted, only this re-GET is."""
    task = client.get(f"/task/{task_id}")
    persisted = str(task.get("parent") or "")
    expected = str(expected_parent_id or "")
    return {"verified": bool(expected) and persisted == expected,
            "persisted": persisted or None, "expected": expected or None}


def enforce_status(client: WriteClient, task_id: str, expected_status: str) -> dict[str, Any]:
    """Read back the created ticket's status and, if something moved it off the
    confirmed plan, move it BACK and re-verify.

    Why this exists: the 2026-06-10 production test ticket (86e1tybku) was created
    with "standby" in the payload (5414737 was deployed) yet showed "in progress"
    1.3 s after creation — a ClickUp workspace automation flips freshly-created
    tickets, and the v2 API offers no way to enumerate automations. Reporting the
    drift isn't enough; the operator confirmed "standby", so the create flow owns
    putting it there. If even the corrective PUT doesn't stick, `verified` stays
    False and the UI shows it loudly."""
    first = verify_status(client, task_id, expected_status)
    if first["verified"]:
        return {**first, "corrected": False}
    client.put(f"/task/{task_id}", {"status": expected_status})
    after = verify_status(client, task_id, expected_status)
    return {**after, "corrected": True, "initial_persisted": first["persisted"]}


# --------------------------------------------------------------------------- #
# Live Link write + read-back verification (review-queue accept ONLY)
# --------------------------------------------------------------------------- #
def set_live_link(client: WriteClient, task_id: str, url: str) -> None:
    """Set the Live Link url-field via the dedicated field endpoint. WRITE.
    The ONLY caller is the review queue's accept (web/review.py), behind
    admin + WRITE_ENABLED — ticket creation always leaves Live Link empty."""
    client.post(f"/task/{task_id}/field/{FIELD_LIVE_LINK}", {"value": url})


def verify_live_link(client: WriteClient, task_id: str, expected_url: str) -> dict[str, Any]:
    """Read the task back and confirm the Live Link actually persisted. The set
    response is NOT trusted — only this read is (same contract as the Ideator)."""
    task = client.get(f"/task/{task_id}", params=[("custom_fields", "true")])
    field = next((f for f in task.get("custom_fields") or [] if f.get("id") == FIELD_LIVE_LINK), None)
    persisted = ((field or {}).get("value") or "").strip()
    return {"verified": persisted == (expected_url or "").strip(), "persisted": persisted,
            "expected": expected_url}


# --------------------------------------------------------------------------- #
# Orchestrators
# --------------------------------------------------------------------------- #
def gather_context(client: WriteClient, workspace_id: str) -> dict[str, Any]:
    """Everything the submit FORM needs to render: platform options, workspace
    members (for manual assignee/ideator pickers), whether Drive auto-resolution is
    configured, and the current monthly parent's status. Read-only."""
    label = month_label()
    # The four ClickUp reads are independent — run them concurrently instead of
    # serially (was ~4 round-trips on every form open). requests.Session is safe for
    # concurrent GETs on separate threads. drive_available() is local, kept inline.
    with ThreadPoolExecutor(max_workers=6) as ex:
        f_parent = ex.submit(find_monthly_parent, client, label)
        f_platforms = ex.submit(platform_options, client)
        f_members = ex.submit(list_members, client, workspace_id)
        f_statuses = ex.submit(list_statuses, client)
        f_sc_statuses = ex.submit(platform_folder_statuses, client)
        f_options = ex.submit(list_parent_options, client)
        parent = f_parent.result()
        platform_opts = f_platforms.result()
        members = f_members.result()
        statuses = f_statuses.result()
        try:
            sc_statuses = f_sc_statuses.result()
        except Exception as exc:  # noqa: BLE001 — form must render regardless
            # None (not []) = "unavailable": the UI then falls back to the full
            # pipeline set and the per-target validation at preview blocks a
            # status the target list lacks — loud, never a silent bad payload.
            print(f"[clickup_write] platform folder statuses unavailable: {exc!r}",
                  file=sys.stderr)
            sc_statuses = None
        try:
            parent_opts = f_options.result()
        except Exception as exc:  # noqa: BLE001 — see below
            # The dropdown is an OPTIONAL affordance — a failed fetch must never
            # take the form down, and "never" has to mean any exception, not
            # just RequestException: a malformed payload (AttributeError) or a
            # thread-exhaustion RuntimeError would otherwise 500 /api/submit/context
            # and make the form unrenderable, blocking ticket creation entirely.
            print(f"[clickup_write] parent options unavailable: {exc!r}", file=sys.stderr)
            parent_opts = {"events": [], "months": [], "capped": False,
                           "pages_scanned": 0, "tasks_scanned": 0,
                           "oldest_event_date": None, "error": str(exc)}
    return {
        "platform_options": platform_opts,
        "members": members,
        "statuses": statuses,
        # The Platforms folder's status set (what an SC draft's Status select
        # offers — SC drafts file in a platform list, not Parent Events).
        # None = unavailable; the UI falls back to `statuses` and the
        # per-target validation at preview stays the enforcement point.
        "sc_statuses": sc_statuses,
        # Parent-event dropdown source (live, newest-first, page-capped).
        "parent_options": parent_opts,
        "drive_configured": drive.drive_available(),
        # Default = the first status in pipeline order (standby), fetched live.
        "default_status": statuses[0]["status"] if statuses else STATUS_DEFAULT,
        "sc_default_status": (sc_statuses[0]["status"]
                              if sc_statuses else STATUS_DEFAULT),
        "monthly_parent": {"label": label, "exists": bool(parent), "id": (parent or {}).get("id")},
        "fields": {
            "final_asset_link": FIELD_FINAL_ASSET,
            "platform": FIELD_PLATFORM,
            "ideator": FIELD_IDEATOR,
        },
    }


def preview(client: WriteClient, workspace_id: str, inputs: dict[str, Any],
            session_email: Optional[str] = None, stage: str = "preview",
            live_events: Optional[list[dict[str, Any]]] = None,
            title_df: Optional[dict[str, int]] = None) -> dict[str, Any]:
    """Resolve the ticket plan WITHOUT writing anything (confirm-before-create).

    Both Drive links resolve when present: the optional Final Asset Link and the
    required Parent Event Link (whose item name feeds the prefill and whose owner
    feeds the assignee when there's no asset yet). `live_events`/`title_df` are
    the LOCAL registry rows + title-token df map for event-aware parent routing
    (the web layer owns the DB; this module stays network+pure)."""
    members = list_members(client, workspace_id)
    by_id, by_email = member_maps(members)
    label = month_label()
    drive_url = (inputs.get("drive_url") or "").strip()
    parent_url = (inputs.get("parent_event_url") or "").strip()

    # The dropdown override is the ONLY path needing a live parent check, and only
    # when one was actually picked — an unset dropdown adds ZERO calls, so the
    # default create path stays byte-for-byte what it was before this feature.
    manual_parent = None
    _choice = inputs.get("parent_choice") or {}
    if isinstance(_choice, dict) and \
            (_choice.get("type") or "").strip().lower() == "event_manual":
        _want = str(_choice.get("task_id") or "").strip()
        if _want:
            try:
                manual_parent = verify_parent_option(client, _want)
            except requests.RequestException as exc:
                manual_parent = {"ok": False, "reason": "unreachable",
                                 "detail": f"ClickUp didn't answer the parent check ({exc})."}
    options = platform_options(client)
    # Second-chance drafts file in the TARGET platform's list, so their status
    # validation needs THAT list's statuses (narrower than Parent Events' —
    # "ready to post" 400'd a whole create, live 2026-08-11). Resolved with the
    # same matcher resolve_submission uses, so the statuses can never come from
    # a different list than the placement. Unresolvable target -> None (the
    # platform/list errors block those plans anyway; see resolve_submission).
    # create() re-resolves through here at stage="create", which makes this
    # the enforcement point — the payload can no longer carry a status the
    # target list lacks.
    sc_statuses = None
    if (inputs.get("second_chance_of") or "").strip():
        plat = pick_platform(options, inputs)
        target_list = sc_target_list_name(plat.get("label")) if plat else ""
        target_id = platform_list_id(client, target_list) if target_list else None
        if target_id:
            sc_statuses = list_statuses(client, target_id)
    return resolve_submission(
        inputs,
        options=options,
        members_by_id=by_id,
        members_by_email=by_email,
        drive_meta=drive.resolve_file_meta(drive_url) if drive_url else {},
        parent_meta=drive.resolve_file_meta(parent_url) if parent_url else {},
        monthly_parent=find_monthly_parent(client, label),
        monthly_label=label,
        statuses=list_statuses(client),
        sc_statuses=sc_statuses,
        session_email=session_email,
        stage=stage,
        live_events=live_events,
        title_df=title_df,
        manual_parent=manual_parent,
    )


_PLATFORM_LIST_CACHE: dict = {}


def platform_list_id(client: WriteClient, list_name: str) -> Optional[str]:
    """List id by name inside the Platforms folder, cached per process."""
    if not list_name:
        return None
    if not _PLATFORM_LIST_CACHE:
        data = client.get(f"/folder/{PLATFORMS_FOLDER_ID}/list")
        for lst in data.get("lists", []):
            _PLATFORM_LIST_CACHE[(lst.get("name") or "").strip().lower()] = str(lst.get("id"))
    return _PLATFORM_LIST_CACHE.get(list_name.strip().lower())


def resolve_second_chance_field(client: WriteClient, list_id: str) -> Optional[str]:
    """The Second Chance Of field id on this list: the pinned id when set,
    else matched BY NAME (case/space-insensitive) — the FIELD_DESIGNER
    precedent, so the operator-created field lights up without a code change.
    None = not reachable; the caller must fail LOUDLY, never write without it."""
    if FIELD_SECOND_CHANCE:
        return FIELD_SECOND_CHANCE
    want = SECOND_CHANCE_FIELD_NAME.strip().lower()
    data = client.get(f"/list/{list_id}/field")
    for f in data.get("fields", []):
        if (f.get("name") or "").strip().lower() == want:
            return str(f.get("id"))
    return None


def verify_standalone_and_field(client: WriteClient, task_id: str,
                                field_id: Optional[str],
                                expected_value: str,
                                expected_parent_link: Optional[str],
                                expected_list_id: Optional[str] = None) -> dict[str, Any]:
    """Read the created draft back and verify the amendment contract:
    STANDALONE (no parent task), second_chance_of persisted, and the Parent
    Event Link field where one was sent. Every miss is reported, never
    papered over — ClickUp has form for silent drops."""
    task = client.get(f"/task/{task_id}")
    out: dict[str, Any] = {"verified": True, "problems": []}
    if task.get("parent"):
        out["verified"] = False
        out["problems"].append(f"expected a STANDALONE task; parent={task.get('parent')}")
    if expected_list_id and str((task.get("list") or {}).get("id")) != str(expected_list_id):
        # Review-caught: a poisoned list cache could file the draft into a dead
        # list and the read-back would have blessed it.
        out["verified"] = False
        out["problems"].append(
            f"landed in list {(task.get('list') or {}).get('id')!r}, "
            f"expected {expected_list_id!r}")
    def _field_value(fid):
        for f in task.get("custom_fields", []):
            if str(f.get("id")) == str(fid):
                return f.get("value")
        return None
    if field_id:
        got = _field_value(field_id)
        out["second_chance_value"] = got
        if got != expected_value:
            out["verified"] = False
            out["problems"].append(
                f"second_chance_of did not persist (expected {expected_value!r}, got {got!r})")
    else:
        out["verified"] = False
        out["problems"].append("second_chance_of field id unresolved at verify time")
    if expected_parent_link:
        got = _field_value(FIELD_PARENT_EVENT)
        out["parent_event_link_value"] = got
        if got != expected_parent_link:
            out["verified"] = False
            out["problems"].append(
                f"Parent Event Link did not persist (expected {expected_parent_link!r}, got {got!r})")
    return out


def create(client: WriteClient, workspace_id: str, inputs: dict[str, Any],
           session_email: Optional[str] = None,
           live_events: Optional[list[dict[str, Any]]] = None,
           title_df: Optional[dict[str, int]] = None) -> dict[str, Any]:
    """Execute the write after the operator confirms: resolve the parent (the
    CONFIRMED event parent, else the monthly parent — created if missing),
    create the subtask, set the Ideator via REST, then READ BACK and verify
    Ideator, status AND parent.

    Re-resolves from live data first AT CREATE STAGE (the name guard's enforcement
    point — preview is permissive so the prefill can run); if the plan isn't
    `ready` — including a stale event parent_choice the re-resolved name no
    longer matches — writes NOTHING and returns the resolution (with errors).
    """
    resolved = preview(client, workspace_id, inputs, session_email=session_email,
                       stage="create", live_events=live_events, title_df=title_df)
    if not resolved["ready"]:
        return {"created": False, "resolution": resolved}

    sc = resolved.get("second_chance")
    if sc:
        # SECOND-CHANCE DRAFT (operator amendments 2026-07-31): a STANDALONE
        # task in the TARGET platform's own list (the operator's Platform
        # choice, resolved above — cross-platform re-runs file with the
        # editors who will do the work) — never a subtask, never nested under
        # an event; the parent-event association rides the Parent Event Link
        # FIELD only. The provenance pointer writes to the operator-created
        # Second Chance Of field, resolved by name; if the field is not
        # reachable, NOTHING is written and the failure is loud.
        list_name = sc.get("list_name") or ""
        if not list_name:
            return {"created": False, "resolution": {**resolved, "ready": False,
                    "errors": ["the second-chance draft resolved without a "
                               "target list — nothing was written; re-preview "
                               "and pick a supported Platform"]}}
        # The two READS may retry once on ClickUp weather (429/5xx) — they
        # write nothing, so a retry is free. The POST below NEVER auto-retries
        # on an error status other than the stale-cache 404: ClickUp can
        # complete the write and still answer 5xx, so a blind second POST is
        # exactly how a duplicate real ticket gets minted (live 502,
        # 2026-08-10 20:40Z — no stray that night, by luck of the failing
        # call, but the risk is structural).
        def _read_retry(fn, *args):
            try:
                return fn(*args)
            except requests.HTTPError as exc:
                code = exc.response.status_code if exc.response is not None else 0
                if code == 429 or code >= 500:
                    time.sleep(0.8)
                    return fn(*args)
                raise

        list_id = _read_retry(platform_list_id, client, list_name)
        if not list_id:
            return {"created": False, "resolution": {**resolved, "ready": False,
                    "errors": [f"platform list “{list_name}” not found in the "
                               "Platforms folder — nothing was written"]}}
        sc_field = _read_retry(resolve_second_chance_field, client, list_id)
        if not sc_field:
            return {"created": False, "resolution": {**resolved, "ready": False,
                    "errors": [f"the “{SECOND_CHANCE_FIELD_NAME}” field is not "
                               f"reachable on the “{list_name}” list — create it "
                               "at the Platforms folder level (nothing was written)"]}}
        payload = build_create_payload(resolved, None, second_chance_field_id=sc_field)

        def _post_failed(exc: requests.HTTPError) -> dict:
            # A failed create POST answers as a 422-shaped refusal, NOT a
            # raised HTTPError -> 502: Cloudflare replaces origin 502 bodies
            # with its branded HTML page, which destroyed the only copy of
            # the error on 2026-08-10 AND rendered silently in the old UI. A
            # 422 keeps our JSON (and its instructions) end-to-end. ClickUp
            # may have written the task despite the error status, so the
            # message leads with the duplicate check.
            code = exc.response.status_code if exc.response is not None else "?"
            body = exc.response.text[:300] if exc.response is not None else ""
            # The payload's status + target list ride in the log line: the
            # 2026-08-11 diagnosis had to INFER which status the payload
            # carried, because only the response was logged.
            print(f"[clickup_write] SC create POST failed: {exc!r} "
                  f"status_sent={payload.get('status')!r} list_id={list_id!r} "
                  f"body={body!r}",
                  file=sys.stderr, flush=True)
            # ClickUp's own reason (the "err" of its JSON body) rides in the
            # operator-facing message when it parses — 2026-08-11 the banner
            # said only which list to check, and WHY ("Status not found")
            # lived solely in the deploy log.
            reason = ""
            try:
                err = (json.loads(body or "{}") or {}).get("err")
                if err and isinstance(err, str):
                    reason = f" (its reason: “{err[:120]}”)"
            except ValueError:
                pass
            return {"created": False, "resolution": {**resolved, "ready": False,
                    "errors": [
                        f"ClickUp answered {code} to the create call{reason}. "
                        f"CHECK THE “{list_name}” LIST FIRST — the ticket may "
                        "exist despite the error (ClickUp can complete a write "
                        "and still fail the answer). Only retry after "
                        "confirming it is absent."]}}

        try:
            task = client.post(f"/list/{list_id}/task", payload)
        except requests.HTTPError as exc:
            if exc.response is not None and exc.response.status_code == 404:
                # The cached list id can outlive a recreated list — refresh the
                # folder once and retry against the current id (review-caught).
                # Safe as the ONE exception to never-retry: a 404 names a list
                # that does not exist, so nothing can have been written to it.
                _PLATFORM_LIST_CACHE.clear()
                list_id = platform_list_id(client, list_name)
                if not list_id:
                    return {"created": False, "resolution": {**resolved, "ready": False,
                            "errors": [f"platform list “{list_name}” disappeared "
                                       "from the Platforms folder — nothing was written"]}}
                try:
                    task = client.post(f"/list/{list_id}/task", payload)
                except requests.HTTPError as exc2:
                    return _post_failed(exc2)
            else:
                return _post_failed(exc)
        task_id = str(task.get("id"))
        # Post-create steps NEVER raise (review-caught: an exception here 500s
        # the request, re-enables the create button, and a retry mints a
        # SECOND real ticket). Every hiccup becomes a verification problem the
        # result card shows in red instead.
        ideator_result = None
        if resolved.get("ideator"):
            uid = resolved["ideator"]["id"]
            try:
                set_ideator(client, task_id, uid)
                ideator_result = verify_ideator(client, task_id, uid)
            except Exception as exc:  # noqa: BLE001
                ideator_result = {"verified": False, "error": f"Ideator set failed: {exc}",
                                  "expected_id": str(uid), "persisted_ids": []}
        try:
            status_result = enforce_status(client, task_id, resolved["status"])
        except Exception as exc:  # noqa: BLE001
            status_result = {"verified": False, "error": f"status check failed: {exc}"}
        try:
            draft_result = verify_standalone_and_field(
                client, task_id, sc_field, sc["post_id"],
                resolved.get("parent_event_link"), expected_list_id=list_id)
        except Exception as exc:  # noqa: BLE001
            draft_result = {"verified": False,
                            "problems": [f"read-back failed: {exc} — the ticket "
                                         "EXISTS; verify it by hand before retrying"]}
        return {
            "created": True,
            "task_id": task_id,
            "task_url": task.get("url"),
            "task_name": resolved["task_name"],
            "second_chance": {**sc, "field_id": sc_field,
                              "list": {"id": list_id, "name": list_name}},
            "parent": None,     # standalone by contract — see verification
            "platform": resolved.get("platform"),
            "assignee": resolved.get("assignee"),
            "ideator": resolved.get("ideator"),
            "status": resolved.get("status"),
            "verification": {
                "draft": draft_result,
                "status": status_result,
                "ideator": ideator_result,
                "verified": bool(draft_result.get("verified")
                                 and status_result.get("verified", True)
                                 and (ideator_result is None
                                      or ideator_result.get("verified"))),
            },
            "resolution": resolved,
        }

    plan = resolved["parent_plan"]
    if plan["mode"] == "event":
        # The dated event parent came from the confirmation step (pre-selected
        # match or the operator's explicit pick) — an existing ClickUp task, so
        # nothing to ensure/create.
        parent_id, parent_created = str(plan["event"]["task_id"]), False
    else:
        parent_id, parent_created = ensure_monthly_parent(client, resolved["monthly_parent"]["label"])
    payload = build_create_payload(resolved, parent_id)
    task = client.post(f"/list/{PARENT_EVENTS_LIST_ID}/task", payload)
    task_id = str(task.get("id"))

    # Ideator: set via dedicated REST endpoint, then verify by reading the task back.
    ideator_result = None
    if resolved.get("ideator"):
        uid = resolved["ideator"]["id"]
        try:
            set_ideator(client, task_id, uid)
            ideator_result = verify_ideator(client, task_id, uid)
        except requests.HTTPError as exc:
            ideator_result = {"verified": False, "error": f"Ideator set failed: {exc}",
                              "expected_id": str(uid), "persisted_ids": []}

    # Read the created ticket back; if an automation moved the status off the
    # confirmed plan, move it back and re-verify (the 86e1tybku lesson).
    status_result = enforce_status(client, task_id, resolved["status"])
    # Parent read-back: the ticket must sit under the CONFIRMED parent.
    parent_result = verify_parent(client, task_id, parent_id)

    return {
        "created": True,
        "task_id": task_id,
        "task_url": task.get("url"),
        "task_name": resolved["task_name"],
        # Which parent the confirmed plan used, and why — event or monthly.
        "parent": {
            "id": parent_id,
            "mode": plan["mode"],
            "source": plan["source"],
            "label": (plan["event"]["name"] if plan["mode"] == "event"
                      else resolved["monthly_parent"]["label"]),
            # 'event' | 'month' — a hand-picked MONTH parent still routes through
            # mode 'event' (a specific chosen task), so the label must come from
            # here or the result card calls "July - 2026" an event parent.
            "kind": (plan["event"].get("kind", "event") if plan["mode"] == "event"
                     else "month"),
            "why": (plan["event"].get("why") if plan["mode"] == "event" else None),
            "created": parent_created,
        },
        "parent_verification": parent_result,
        "monthly_parent": {"id": parent_id if plan["mode"] == "monthly" else
                           resolved["monthly_parent"].get("id"),
                           "label": resolved["monthly_parent"]["label"],
                           "created": parent_created if plan["mode"] == "monthly" else False},
        "assignee": resolved.get("assignee"),
        "platform": resolved.get("platform"),
        "ideator": resolved.get("ideator"),
        "ideator_verification": ideator_result,
        "status": resolved["status"],
        "status_verification": status_result,
        "warnings": resolved.get("warnings", []),
    }

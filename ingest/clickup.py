"""Pipeline B ingest: ClickUp "Platforms" folder -> attribution.db.

READ-ONLY against ClickUp. The only thing this writes is the local SQLite DB.

Flow (per the build brief's "Confirmed workspace specifics"):
  - The Platforms folder holds one list per platform; the LIST NAME is the platform.
    (The per-ticket Platform dropdown is ignored — inconsistently filled.)
  - For each list, fetch ALL tasks (include_closed, no status filter). A ticket is
    treated as "live" when its Live Link field is non-empty — NOT by status.
    Tasks named "TESTING"/"DO NOT USE" are skipped. The ticket status is still kept
    on the post for signal.
  - A ticket with no Live Link still ingests its content row + credits (so the asset
    and people are captured), but writes no post and is flagged
    content.permalink_missing = 1 — the "needs link" review queue.
  - Per task, read a handful of custom fields by ID and the ticket creator, then
    upsert content (pipeline='main', origin='clickup'), posts (handle_type='main'),
    and credits.

Everything except Live Link is sparsely filled, so every field read is best-effort
and a missing/empty field never crashes the run.

Drive-owner resolution (the real editor credit) is the NEXT step (drive.py). For
now we store the Final Asset Link URL as-is and only fall back to the ticket
creator as the editor when that link is empty.

Usage:
  python ingest/clickup.py --dry-run            # print what it WOULD write
  python ingest/clickup.py --dry-run --limit 10 # eyeball the first 10 tasks
  python ingest/clickup.py --list instagram     # restrict to one list by name
  python ingest/clickup.py                       # write to attribution.db
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import time
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Iterator, Optional

import requests
from dotenv import load_dotenv

# Make `db` importable whether run as a script or a module.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from db import db  # noqa: E402
from web.vocab import normalize_status

load_dotenv()

CLICKUP_API_BASE = "https://api.clickup.com/api/v2"

# A ticket is "live" when its Live Link field is non-empty (not by status).
# Tasks whose name contains any of these markers are skipped entirely.
SKIP_NAME_MARKERS = ("TESTING", "DO NOT USE")

# The 16 platform lists only HOME ~15 tasks each; the real per-platform tickets
# are homed in the "Parent Events" list and associated to the platform lists via
# ClickUp's tasks-in-multiple-lists feature. /list/{id}/task only returns
# home-listed tasks, so we source from the team endpoint scoped to Parent Events
# (+ the platform lists themselves) and map each task to platform(s) via its
# `locations`. Env-overridable in case the list id changes.
PARENT_EVENTS_LIST_ID = os.environ.get("CLICKUP_PARENT_EVENTS_LIST_ID", "929999999012")

# Custom field IDs (Platforms lists) — from the brief's confirmed specifics.
FIELD_LIVE_LINK = "b4001412-12b6-2c37-6631-129f34369aad"      # url   -> posts.permalink
FIELD_SECOND_CHANCE_OF = "80b891ba-f90d-0d3b-f162-95d06910bf3f"  # short_text -> content.sc_of_raw
                                                                 # (canonical posts.post_id; the
                                                                 # draft path writes it — the
                                                                 # counting link for chances)
FIELD_FINAL_ASSET = "5fb85967-f532-f3ab-3cc2-d0b698d5c7e4"     # text  -> content.source_drive_url
FIELD_ASSET_TYPE = "1ba4ea5e-e874-ae76-8944-7ab57a683536"      # drop  -> content.sub_type
FIELD_IDEATOR = "c4499d86-3386-ce10-cd79-e048c07dd775"         # users -> credit role "Ideator"
FIELD_WHO_FILMED = "3eda83d7-c58d-fe0d-5a0c-f318656b3e6f"      # users -> credit role "Who Filmed It?"
FIELD_MINER = "0bade65c-3b18-8cc1-02dd-b8379c7ce654"           # users -> credit role "Miner"

# People fields -> the credit role we record (role = the field name).
PEOPLE_FIELDS = [
    (FIELD_IDEATOR, "Ideator"),
    (FIELD_WHO_FILMED, "Who Filmed It?"),
    (FIELD_MINER, "Miner"),
]

_DRIVE_ID_RE = re.compile(r"(?:/d/|[?&]id=)([A-Za-z0-9_-]{10,})")

# Any Google Drive/Docs URL (file or folder). Used to pull links out of text.
_DRIVE_URL_RE = re.compile(
    r"https?://(?:drive|docs)\.google\.com/[^\s)>\]\"'<]+",
    re.IGNORECASE,
)
# Hyperlinks where the URL lives in the href/target rather than the visible text:
#   markdown   [Google Drive File](https://drive.google.com/...)
#   html       <a href="https://drive.google.com/...">Folder</a>
_MD_LINK_RE = re.compile(r"\[[^\]]*\]\((https?://[^)\s]+)\)")
_HREF_RE = re.compile(r"""(?:href|link)\s*[=:]\s*["']?(https?://[^"'\s>)]+)""", re.IGNORECASE)

# Asset labels seen in descriptions/comments. Prefer the FINAL/Footage asset over Alt.
_LABEL_KEYWORDS = [("footage", "footage"), ("final", "final"), ("alt", "alt")]
_LABEL_RANK = {"footage": 3, "final": 3, "none": 2, "alt": 1}
_KIND_RANK = {"file": 1, "folder": 0}


def _classify_drive_url(url: str) -> Optional[str]:
    """Return 'file' | 'folder' for a Google Drive URL, else None."""
    if "drive.google.com" not in url and "docs.google.com" not in url:
        return None
    low = url.lower()
    if "/drive/folders/" in low or "/folderview" in low:
        return "folder"
    return "file"  # /file/d/, /open?id=, docs .../d/, etc. -> a file


def _label_at(text: str, pos: int) -> str:
    """The nearest asset-label keyword appearing before `pos` in `text`."""
    best, best_pos = "none", -1
    low = text.lower()
    for keyword, label in _LABEL_KEYWORDS:
        idx = low.rfind(keyword, 0, pos)
        if idx > best_pos:
            best, best_pos = label, idx
    return best


def extract_drive_candidates(text: Optional[str]) -> list[dict[str, str]]:
    """Pull every Google Drive link out of free text / markdown / html.

    Returns dicts {url, kind: 'file'|'folder', label: 'final'|'footage'|'alt'|'none'}.
    href/markdown links contribute their TARGET url, not the anchor text.
    """
    if not text:
        return []
    found: dict[str, dict[str, str]] = {}
    for regex in (_MD_LINK_RE, _HREF_RE, _DRIVE_URL_RE):
        for match in regex.finditer(text):
            url = match.group(1) if regex in (_MD_LINK_RE, _HREF_RE) else match.group(0)
            kind = _classify_drive_url(url)
            if not kind:
                continue
            url = url.rstrip(".,);]>\"'")
            label = _label_at(text, match.start())
            existing = found.get(url)
            cand = {"url": url, "kind": kind, "label": label}
            # keep the strongest label seen for a given url
            if existing is None or _LABEL_RANK[label] > _LABEL_RANK[existing["label"]]:
                found[url] = cand
    return list(found.values())


def _best_candidate(cands: list[dict[str, str]]) -> Optional[str]:
    """Pick the best Drive URL: Final/Footage > unlabeled > Alt, then file > folder."""
    if not cands:
        return None
    best = max(cands, key=lambda c: (_LABEL_RANK[c["label"]], _KIND_RANK[c["kind"]]))
    return best["url"]


# --------------------------------------------------------------------------- #
# Config
# --------------------------------------------------------------------------- #
class ConfigError(RuntimeError):
    pass


def load_config() -> dict[str, str]:
    token = os.environ.get("CLICKUP_API_TOKEN")
    workspace = os.environ.get("CLICKUP_WORKSPACE_ID")
    folder = os.environ.get("CLICKUP_PLATFORMS_FOLDER_ID")
    missing = [
        name
        for name, val in (
            ("CLICKUP_API_TOKEN", token),
            ("CLICKUP_WORKSPACE_ID", workspace),
            ("CLICKUP_PLATFORMS_FOLDER_ID", folder),
        )
        if not val
    ]
    if missing:
        raise ConfigError(
            "Missing required env var(s): "
            + ", ".join(missing)
            + ". Set them in .env (see config.example.env)."
        )
    return {"token": token, "workspace_id": workspace, "folder_id": folder}


# --------------------------------------------------------------------------- #
# ClickUp client (read-only)
# --------------------------------------------------------------------------- #
class ClickUpClient:
    # (connect, read) seconds. A single int sets BOTH to one value and a read timeout is
    # only a per-recv inactivity bound, not a whole-call deadline — on a half-open / trickling
    # TLS connection the read can wedge in recv_into well past it. The tuple bounds the
    # connect (10s) and each read (30s) explicitly; combined with _get's network-error retry
    # and run()'s per-ticket skip, no single call can freeze the whole run.
    def __init__(self, token: str, timeout: tuple = (10, 30)):
        self._session = requests.Session()
        self._session.headers.update({"Authorization": token})
        self._timeout = timeout

    def _get(self, path: str, params: Optional[list] = None) -> dict[str, Any]:
        url = f"{CLICKUP_API_BASE}{path}"
        net_errors = 0
        resp = None
        for attempt in range(5):
            try:
                resp = self._session.get(url, params=params, timeout=self._timeout)
            except (requests.exceptions.Timeout, requests.exceptions.ConnectionError):
                # A stalled / half-open connection (incl. a wedged TLS read that finally hit
                # the read timeout). Retry a couple times with backoff, then GIVE UP so the
                # caller can skip this one ticket instead of the whole run hanging on it.
                net_errors += 1
                if net_errors > 2:
                    raise
                time.sleep(min(2 ** attempt, 5))
                continue
            if resp.status_code == 429:  # rate limited — back off and retry
                wait = float(resp.headers.get("Retry-After", 2 ** attempt))
                time.sleep(min(wait, 30))
                continue
            resp.raise_for_status()
            return resp.json()
        if resp is None:  # every attempt raised a network error
            raise requests.exceptions.RequestException(f"GET {path}: no response after retries")
        resp.raise_for_status()  # exhausted retries (e.g. persistent 429)
        return {}

    def list_lists(self, folder_id: str) -> list[dict[str, Any]]:
        data = self._get(f"/folder/{folder_id}/list", params=[("archived", "false")])
        return data.get("lists", [])

    def iter_team_tasks(
        self, workspace_id: str, list_ids: list[str]
    ) -> Iterator[dict[str, Any]]:
        """Yield tasks via the team (workspace) endpoint, scoped to `list_ids`
        (home list), paging through EVERY page until exhausted.

        The per-list endpoint only returns home-listed tasks (~15/platform); the
        team endpoint scoped to the Parent Events list (+ platform lists) returns
        the full set, each carrying a `locations` array of its associated lists.

        - include_closed=true: completed/closed tickets are in scope.
        - subtasks=true: platform tickets are often subtasks of Event tickets.
        - No status filter — liveness is decided downstream by the Live Link field.
        ClickUp returns 100 tasks/page; stop on last_page (or an empty page).
        """
        page = 0
        while True:
            params = [
                ("include_closed", "true"),
                ("subtasks", "true"),
                ("page", str(page)),
            ]
            params.extend(("list_ids[]", lid) for lid in list_ids)
            data = self._get(f"/team/{workspace_id}/task", params=params)
            tasks = data.get("tasks", [])
            for task in tasks:
                yield task
            # last_page may be absent; fall back to "an empty page ends it".
            if data.get("last_page") is True or not tasks:
                break
            page += 1

    def get_task(self, task_id: str) -> dict[str, Any]:
        """Fetch a single task WITH its rich markdown description (read-only).

        The list endpoint flattens hyperlinks to anchor text and drops the href;
        markdown_description preserves the underlying URL.
        """
        return self._get(
            f"/task/{task_id}", params=[("include_markdown_description", "true")]
        )

    def get_task_comments(self, task_id: str) -> list[dict[str, Any]]:
        """Fetch a task's comments (read-only). Called only as a last resort."""
        data = self._get(f"/task/{task_id}/comment")
        return data.get("comments", [])


# --------------------------------------------------------------------------- #
# Field parsing helpers — all best-effort, never raise
# --------------------------------------------------------------------------- #
# Users-type custom fields that carry role credits (attribute.py's ROLE_EXTRACTORS).
# Ids are workspace-stable and shared across the GV2 SQUAD platform lists (verified via
# GET /list/{id}/field on all 16 platform lists + Parent Events, 2026-07-07).
FIELD_IDEATOR = "c4499d86-3386-ce10-cd79-e048c07dd775"
FIELD_WHO_FILMED = "3eda83d7-c58d-fe0d-5a0c-f318656b3e6f"
FIELD_MINER = "0bade65c-3b18-8cc1-02dd-b8379c7ce654"
# Designer: the field does NOT exist in ClickUp yet (same 2026-07-07 sweep found none) —
# the wiring matches by NAME below so it lights up the moment the team creates a users
# field named "Designer", with zero code change. Pin the field id here once it exists.
FIELD_DESIGNER: Optional[str] = None


# Chance-INTENT patterns for organic (manual) second-chance tickets — exactly
# the token families the 2026-08-06 suffix census observed in the wild
# ("[SECOND CHANCE]", "(2nd chance)", "2ND CHANCE |", "[2nd Chance; IG
# Carousel]", "SECOND CHANCE ReEDIT _", "V2/V3 2nd CHANCE ReEDIT"), plus the
# generalized ordinal ("3rd chance"). Bracket/paren/pipe framings need no own
# pattern — the tokens inside them match. Deliberately NOT matched: the bare
# word "chance" (census: 5 false positives — content titles quote Founder) and
# "repost"/"re-run" (a different concept: full-episode podcast re-airs, ~25
# tickets). Scanned over title AND description at ingest; a hit WITHOUT field
# provenance flags the ticket 'detected' — a queryable candidate, honestly
# unlinked, never auto-linked.
# Two scopes (review #3): the CHANCE-MARKER tokens scan title AND description;
# the broader re-edit token scans the TITLE ONLY — "re-edit" in a description
# is usually an editing instruction ("please re-edit the intro"), a register
# the title corpus control (14/8,393, hand-reviewed) never validated, and a
# description false-positive would never self-heal (old descriptions are not
# renamed). \b guards keep "pre-edit" out; [\s\-]+ catches "second-chance".
SC_INTENT_RE = re.compile(
    r"second[\s\-]+chance|\b\d+(?:st|nd|rd|th)[\s\-]+chance\b",
    re.IGNORECASE)
SC_INTENT_TITLE_RE = re.compile(
    r"second[\s\-]+chance|\b\d+(?:st|nd|rd|th)[\s\-]+chance\b|\bre-?edits?\b",
    re.IGNORECASE)


def sc_provenance(task: dict[str, Any], title: Optional[str],
                  description: str) -> tuple[Optional[str], Optional[str]]:
    """(sc_of_raw, sc_origin) for a ticket. Field presence wins ('field' —
    via-Pulse: the draft path writes it, and a hand-filled field is the same
    machine-readable provenance); otherwise a title/description intent hit is
    'detected'. (None, None) for ordinary tickets."""
    raw = (text_field(task, FIELD_SECOND_CHANCE_OF) or "").strip() or None
    if raw:
        return raw, "field"
    if SC_INTENT_TITLE_RE.search(title or "") or SC_INTENT_RE.search(description or ""):
        return None, "detected"
    return None, None


def users_field(task: dict[str, Any], field_id: Optional[str] = None,
                name: Optional[str] = None) -> list[dict[str, Any]]:
    """The user objects set on a USERS-type custom field, matched by id and/or (fallback)
    exact case-insensitive name. [] when the field is absent or unset — an unpopulated
    ticket is indistinguishable from a pre-field ticket, which is what makes field-based
    roles prospective-only with free ad-hoc historical correction.

    REST-only by necessity: the ClickUp MCP silently DROPS users-type fields from task
    payloads, so any reader (or writer — writes need integer user ids) must go through
    the REST task object, which is exactly what the ingest fetches."""
    want = (name or "").strip().lower()
    for field in task.get("custom_fields") or []:
        if (field.get("type") or "") != "users":
            continue
        if ((field_id and field.get("id") == field_id)
                or (want and (field.get("name") or "").strip().lower() == want)):
            return [u for u in (field.get("value") or []) if isinstance(u, dict)]
    return []


def _find_field(task: dict[str, Any], field_id: str) -> Optional[dict[str, Any]]:
    for field in task.get("custom_fields") or []:
        if field.get("id") == field_id:
            return field
    return None


def text_field(task: dict[str, Any], field_id: str) -> Optional[str]:
    field = _find_field(task, field_id)
    if not field:
        return None
    value = field.get("value")
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def dropdown_label(task: dict[str, Any], field_id: str) -> Optional[str]:
    field = _find_field(task, field_id)
    if not field:
        return None
    value = field.get("value")
    if value is None or value == "":
        return None
    options = (field.get("type_config") or {}).get("options") or []
    for opt in options:
        if value in (opt.get("id"), opt.get("orderindex")):
            return opt.get("name")
    # Unknown encoding — return the raw value rather than dropping it.
    return str(value)


def person_from_user(user: dict[str, Any]) -> Optional[dict[str, Optional[str]]]:
    """Normalize a ClickUp user object into a people row (keyed on email)."""
    if not user:
        return None
    email = (user.get("email") or "").strip().lower() or None
    name = user.get("username") or user.get("name") or None
    uid = user.get("id")
    person_id = email or (f"clickup:{uid}" if uid is not None else None)
    if not person_id:
        return None
    return {"person_id": person_id, "display_name": name, "drive_email": email}


def parse_drive_file_id(url: Optional[str]) -> Optional[str]:
    if not url:
        return None
    match = _DRIVE_ID_RE.search(url)
    return match.group(1) if match else None


def find_drive_link_in_comments(comments: list[dict[str, Any]]) -> Optional[str]:
    """Scan comments for the best Drive URL, or None.

    Per-comment parsing is delegated to comment_asset_signal() — the single source of
    truth for "is there a Drive link in this comment" — so this catches the way live
    ClickUp actually delivers them: `link_mention`/`doc_mention`/`bookmark` fragment
    urls and scheme-stripped `comment_text`, not just `attributes.link` hrefs (which an
    editor's "Final asset: <drive link>" drop never uses). Prefer a FILE link over a
    folder link (a file yields a Drive file id for drive.py); among the preferred kind,
    prefer the most recent comment (the final asset usually lands last)."""
    files: list[tuple[int, str]] = []
    folders: list[tuple[int, str]] = []
    for comment in comments or []:
        _has_drive, _has_attachment, drive_url = comment_asset_signal(comment)
        if not drive_url:
            continue
        try:
            date = int(comment.get("date") or 0)
        except (TypeError, ValueError):
            date = 0
        kind = _classify_drive_url(drive_url) or "file"
        (files if kind == "file" else folders).append((date, drive_url))
    pool = files or folders  # file links win outright when any exist
    if not pool:
        return None
    pool.sort(key=lambda item: item[0], reverse=True)  # most recent comment first
    return pool[0][1]


# Comment fragment types that carry a DELIVERED asset (image/video drop), and the
# mention fragment types that carry a URL. Confirmed from live comment recon:
#   - Drive links are `link_mention` fragments: {"type":"link_mention",
#     "link_mention":{"url":"https://drive.google.com/..."}}; comment_text also holds
#     the URL but SCHEME-STRIPPED ("drive.google.com/..."), so a plain regex needs the
#     scheme optional.
#   - Image attachments are `image` fragments (also video/attachment).
_ASSET_FRAG_TYPES = {"image", "video", "attachment"}
_MENTION_KEYS = ("link_mention", "doc_mention", "bookmark")
_DRIVE_IN_TEXT_RE = re.compile(
    r"(?:https?://)?(?:drive|docs)\.google\.com/[^\s)>\]\"']+", re.IGNORECASE
)


def comment_asset_signal(comment: dict[str, Any]) -> tuple[bool, bool, Optional[str]]:
    """Detect a delivered asset in one ClickUp comment.

    Returns (has_drive, has_attachment, drive_url). A comment "delivers an asset" when
    it carries a Google Drive link (in a link_mention/doc_mention/bookmark fragment url,
    in attributes.link, or as scheme-stripped text in comment_text) OR an image/video/
    attachment fragment. The asset's *author* (comment.user) is the editor signal — this
    only decides whether the comment is an asset drop, not who dropped it.
    """
    has_attach = False
    drive_url: Optional[str] = None
    for frag in comment.get("comment") or []:
        if not isinstance(frag, dict):
            continue
        if frag.get("type") in _ASSET_FRAG_TYPES:
            has_attach = True
        if drive_url is None:
            url = None
            for key in _MENTION_KEYS:
                mention = frag.get(key)
                if isinstance(mention, dict) and mention.get("url"):
                    url = mention["url"]
                    break
            url = url or (frag.get("attributes") or {}).get("link")
            if url and ("drive.google.com" in url or "docs.google.com" in url):
                drive_url = url
    if drive_url is None:
        match = _DRIVE_IN_TEXT_RE.search(comment.get("comment_text") or "")
        if match:
            drive_url = match.group(0).rstrip(".,);]>\"'")
    return (drive_url is not None), has_attach, drive_url


def _task_description_text(task: dict[str, Any]) -> str:
    """Best-available description text for a task, preferring the rich markdown
    form (which preserves hyperlink hrefs) over the flattened plain text."""
    parts = [
        task.get("markdown_description") or "",
        task.get("text_content") or "",
        task.get("description") or "",
    ]
    return "\n".join(p for p in parts if p)


def resolve_drive_link(
    task: dict[str, Any], client: "ClickUpClient"
) -> tuple[Optional[str], Optional[str]]:
    """Find the best Drive link for a task and where it came from.

    Priority: (a) Final Asset Link field -> 'field'; else (b) the task
    DESCRIPTION -> 'description'; else (c) comments -> 'comment'; else (None,None).
    Each tier is href/label-aware and prefers Final/Footage over Alt, file over
    folder. Extra API calls (rich description, comments) are made only as needed.
    """
    task_id = str(task.get("id"))

    # (a) field — sometimes holds a real drive.google.com URL.
    field_url = _best_candidate(extract_drive_candidates(text_field(task, FIELD_FINAL_ASSET)))
    if field_url:
        return field_url, "field"

    # (b) description — try the inline text first; if nothing, fetch the rich
    # markdown (where "Google Drive File" anchors keep their href).
    desc_url = _best_candidate(extract_drive_candidates(_task_description_text(task)))
    if not desc_url:
        detail = client.get_task(task_id) or {}
        desc_url = _best_candidate(extract_drive_candidates(_task_description_text(detail)))
    if desc_url:
        return desc_url, "description"

    # (c) comments — last resort.
    comment_url = find_drive_link_in_comments(client.get_task_comments(task_id))
    if comment_url:
        return comment_url, "comment"

    return None, None


def ms_to_iso(value: Any) -> Optional[str]:
    """ClickUp timestamps are epoch-millis strings; convert to ISO8601 UTC."""
    if value in (None, "", 0, "0"):
        return None
    try:
        seconds = int(value) / 1000.0
    except (TypeError, ValueError):
        return None
    return datetime.fromtimestamp(seconds, tz=timezone.utc).isoformat()


def make_post_id(platform: str, permalink: Optional[str], task_id: str) -> str:
    """Deterministic, idempotent post id. resolver.py owns the canonical form."""
    if permalink:
        digest = hashlib.sha1(permalink.encode("utf-8")).hexdigest()[:16]
        return f"{platform}:{digest}"
    return f"{platform}:task:{task_id}"


# --------------------------------------------------------------------------- #
# Build a write-plan for one task (pure — no DB, no network)
# --------------------------------------------------------------------------- #
def should_skip_task(name: Optional[str]) -> bool:
    """Skip placeholder/test tickets by name (case-insensitive)."""
    upper = (name or "").upper()
    return any(marker in upper for marker in SKIP_NAME_MARKERS)


def resolve_parent_event(task: dict[str, Any], name_by_id: dict[str, str]) -> Optional[str]:
    """The Parent Events ticket this subtask hangs off, as 'name' (or its id if
    the name isn't in the list). None for top-level (non-subtask) tickets."""
    parent_id = task.get("parent")
    if not parent_id or str(parent_id) == str(task.get("id")):
        return None
    parent_id = str(parent_id)
    return name_by_id.get(parent_id) or parent_id


def walk_top_level_parent(task_id: str, parent_by_id: dict[str, Optional[str]],
                          max_hops: int = 20) -> Optional[str]:
    """The TASK ID of `task_id`'s topmost ancestor, walking the parent chain
    (clip -> [Podcast]/[YouTube] stub -> event resolves to the EVENT). None when
    the task has no parent (it IS top-level). When the chain leaves the collected
    map (parent homed outside the sync scope), the last KNOWN ancestor id is
    returned — never a guess. Cycle/degenerate chains stop at max_hops."""
    current = parent_by_id.get(task_id)
    if not current:
        return None
    seen = {task_id}
    for _ in range(max_hops):
        if current in seen:  # cycle (bad data) — stop where we are
            break
        seen.add(current)
        nxt = parent_by_id.get(current)
        if not nxt:
            break
        current = nxt
    return current


def is_event_clip(task: dict[str, Any], platforms: list[str]) -> bool:
    """True for the platform-less Parent-Events SUBTASKS the platform gate used to
    drop: [Larry Clip]s, standby/pre-production event clips, ClickBot stubs. These
    carry no platform location (they are source material, not platform publishes)
    but the events rollup needs them in `content`. Homed-in-PE is the anchor; a PE
    entry in `locations` is accepted too (belt & suspenders for re-homed clips)."""
    if platforms or not task.get("parent"):
        return False
    if str((task.get("list") or {}).get("id")) == PARENT_EVENTS_LIST_ID:
        return True
    return any(str(loc.get("id")) == PARENT_EVENTS_LIST_ID
               for loc in task.get("locations") or [])


def task_created_by(task: dict[str, Any]) -> Optional[str]:
    """The ticket creator as a stable string: email (lowered) when present, else
    username. The clip-origin signal (ClickBot vs Larry vs human) downstream."""
    creator = task.get("creator") or {}
    email = (creator.get("email") or "").strip().lower()
    return email or (creator.get("username") or "").strip() or None


# --------------------------------------------------------------------------- #
# Parent-events registry (events v1) — detector + footage + upsert
# --------------------------------------------------------------------------- #
# The naming convention IS the event detector: top-level Parent-Events tasks named
# `YYYY-MM-DD | Name`. (The `agency event` tag is dead — 2/8,522 tasks — and the
# "Video/Event Name" dropdown is 0/5,563.) Name-dates 2007-2025 are the bulk archive
# import (mostly childless): flagged era='archive', imported only behind
# --include-archive. 2026+ = the live operational era, incl. pre-created future events.
EVENT_NAME_RE = re.compile(r"^\s*(\d{4})-(\d{2})-(\d{2})\s*\|\s*(.+?)\s*$")
LIVE_ERA_START = "2026-01-01"

# The event parent's footage-folder custom field (matched by NAME — present on
# 19/5,563 clips but meaningfully filled on the PARENTS; no stable id pinned yet).
FOOTAGE_FIELD_NAME = "parent event link"

# Safety valve: max rich-description fetches (get_task) for footage resolution per
# run. Resolved links are cached in parent_events, so steady-state syncs re-fetch
# only for NEW events — the cap only really bites the first-ever sync (~220 live
# parents) and runaway dry-runs.
FOOTAGE_FETCH_CAP = 300


def parse_event_name(name: Optional[str]) -> Optional[dict[str, str]]:
    """Parse `YYYY-MM-DD | Name` into {event_date, event_name, era}, or None.
    A calendar-invalid date (2026-13-45) is NOT an event name."""
    m = EVENT_NAME_RE.match(name or "")
    if not m:
        return None
    try:
        event_date = date(int(m.group(1)), int(m.group(2)), int(m.group(3))).isoformat()
    except ValueError:
        return None
    return {"event_date": event_date, "event_name": m.group(4).strip(),
            "era": "live" if event_date >= LIVE_ERA_START else "archive"}


def _best_footage_candidate(cands: list[dict[str, str]]) -> Optional[str]:
    """Footage preference (differs from asset preference): a 'footage'-labeled link
    beats all, then FOLDER beats file (the raw archive is a folder tree per event:
    MM-YYYY/YYYY-MM-DD/HHhMM_<Event>), then anything."""
    if not cands:
        return None
    return max(cands, key=lambda c: ((c["label"] == "footage"), (c["kind"] == "folder")))["url"]


def resolve_footage_link(task: dict[str, Any], client: "ClickUpClient",
                         allow_fetch: bool = True) -> tuple[Optional[str], Optional[str], bool]:
    """The event parent's footage link: (url, source, fetched_rich).

    Priority: (a) the "Parent Event Link" custom field (by name; any non-empty URL
    value) -> 'field'; (b) Drive candidates in the description -> 'description' —
    payload text first, then ONE get_task for the rich markdown (hyperlink-anchored
    folder links lose their href in the flattened stream payload) when allow_fetch.
    """
    for field in task.get("custom_fields") or []:
        if (field.get("name") or "").strip().lower() == FOOTAGE_FIELD_NAME:
            value = field.get("value")
            if isinstance(value, str) and value.strip().lower().startswith("http"):
                return value.strip(), "field", False
    cands = extract_drive_candidates(_task_description_text(task))
    fetched = False
    if not cands and allow_fetch:
        detail = client.get_task(str(task.get("id"))) or {}
        cands = extract_drive_candidates(_task_description_text(detail))
        fetched = True
    best = _best_footage_candidate(cands)
    return (best, "description", fetched) if best else (None, None, fetched)


def upsert_parent_event(conn, row: dict) -> None:
    """Idempotent registry upsert. Rename/status advance with the latest sync;
    footage never regresses to NULL; first_seen is immutable."""
    conn.execute(
        """
        INSERT INTO parent_events (task_id, name, event_name, event_date, era, status,
            clickup_url, footage_link, footage_link_source, first_seen, last_seen)
        VALUES (:task_id, :name, :event_name, :event_date, :era, :status,
            :clickup_url, :footage_link, :footage_link_source, :seen_at, :seen_at)
        ON CONFLICT(task_id) DO UPDATE SET
          name        = excluded.name,
          event_name  = excluded.event_name,
          event_date  = excluded.event_date,
          era         = excluded.era,
          status      = COALESCE(excluded.status, parent_events.status),
          clickup_url = COALESCE(excluded.clickup_url, parent_events.clickup_url),
          footage_link        = COALESCE(excluded.footage_link, parent_events.footage_link),
          footage_link_source = CASE WHEN excluded.footage_link IS NOT NULL
                                     THEN excluded.footage_link_source
                                     ELSE parent_events.footage_link_source END,
          last_seen   = excluded.last_seen
        """,
        row,
    )


def build_platform_maps(lists: list[dict[str, Any]]) -> tuple[dict[str, str], dict[str, str]]:
    """From the 16 Platforms-folder lists, build id->platform and name->platform
    maps (platform = lowercased list name)."""
    by_id: dict[str, str] = {}
    by_name: dict[str, str] = {}
    for lst in lists:
        platform = (lst.get("name") or "").strip().lower()
        if not platform:
            continue
        by_id[str(lst.get("id"))] = platform
        by_name[platform] = platform
    return by_id, by_name


def task_platforms(
    task: dict[str, Any],
    by_id: dict[str, str],
    by_name: dict[str, str],
    platform_filter: Optional[str] = None,
) -> list[str]:
    """Platforms this task is associated with: its `locations` array PLUS its
    home `list`. ClickUp populates `locations` only for EXTRA-list
    associations — a ticket HOMED in a platform list (every machine-drafted
    Second-Chance ticket) streams with locations=[] and was dropped at
    no_platform before provenance ever ran (production diagnosis 2026-08-10:
    census read field=0 with a live, verified field on 86e2kycpq). The home
    list now maps through the same tables; non-platform homes (Parent
    Events, anything unmapped) resolve to nothing, exactly as before.
    Locations first, home last: an already-admitted ticket keeps its
    platform order. Order-preserving, de-duped."""
    out: list[str] = []
    locs = list(task.get("locations") or [])
    home = task.get("list")
    if isinstance(home, dict):
        locs.append(home)
    for loc in locs:
        platform = by_id.get(str(loc.get("id"))) or by_name.get(
            (loc.get("name") or "").strip().lower()
        )
        if platform and platform not in out:
            out.append(platform)
    if platform_filter:
        out = [p for p in out if p == platform_filter]
    return out


# --------------------------------------------------------------------------- #
# Publish-state resolver — PLUGGABLE signal source
# --------------------------------------------------------------------------- #
# The View B pipeline grid needs each ClickUp post tagged 'published' or
# 'scheduled'. That signal is resolved HERE from the best available source, so a
# cleaner source (a Publer state field) can be slotted in later WITHOUT touching
# build_plan, the API, or the grid. Source order = first definitive verdict wins.
#
# ClickUp workflow (Parent Events list), with ClickUp's own status `type`:
#   standby (open) / in progress (custom) -> pre-production, NOT a post
#   ready to post  (done)                 -> SCHEDULED (approved, queued, no URL yet)
#   complete       (closed)               -> PUBLISHED (only status carrying a Live Link)
CLICKUP_STATUS_STATE: dict[str, str] = {
    "complete": "published",
    "ready to post": "scheduled",
    # 'in progress' / 'standby' deliberately absent -> resolve_post_state -> None.
}

# Workflow order for the pipeline-funnel snapshot (View B hygiene panel). Any status
# not listed sorts after these (ord = len(PIPELINE_STATUS_ORDER)).
PIPELINE_STATUS_ORDER: list[str] = ["standby", "in progress", "ready to post", "complete"]


def _clickup_status(task: dict[str, Any]) -> Optional[str]:
    """The ticket's status, NORMALISED (web/vocab.normalize_status).

    Previously this returned ClickUp's raw string verbatim, so whatever casing or
    spelling the workspace happened to be configured with landed in the column and
    every downstream `= 'complete'` was one rename away from silently matching
    nothing. Normalising on write means new rows are canonical; `vocab.status_sql`
    tolerates the older spellings already stored, so history keeps matching too.
    An unrecognised status is normalised but NOT coerced into a known one."""
    st = task.get("status")
    raw = st.get("status") if isinstance(st, dict) else None
    return normalize_status(raw)


def resolve_post_state(task: dict[str, Any]) -> Optional[str]:
    """Resolve a ticket's publish state: 'published' | 'scheduled' | None.

    PLUGGABLE — sources tried in order, first definitive verdict wins:
      1. Publer state field    (future; authoritative when present — not wired yet)
      2. ClickUp ticket status (now) via CLICKUP_STATUS_STATE
    None means 'not a bankable post' (pre-production, or an unmapped status)."""
    # 1. Publer state (cleaner future source). When a Publer state custom field is
    #    added, read it FIRST here and return its mapped value before falling back:
    #        publer = text_field(task, FIELD_PUBLER_STATE)
    #        if publer: return PUBLER_STATE_MAP.get(publer.strip().lower())
    # 2. ClickUp status.
    status = _clickup_status(task)
    if status:
        return CLICKUP_STATUS_STATE.get(status.strip().lower())
    return None


def clickup_tags(task: dict):
    """ClickUp task tags -> a JSON array of tag NAMES, or None.

    THE ABSENT/EMPTY DISTINCTION IS THE WHOLE POINT of the return type:

        key absent   -> None  ("this payload shape does not carry tags")
        key present  -> "[]"  ("this ticket has no tags", a real fact)

    _upsert_content overwrites on NOT NULL, so "[]" CLEARS a stored value while
    None preserves it. Tags are declarative on ClickUp's side — a tag removed
    there has to disappear here — but a hand-built row or an older fixture that
    simply omits the key must never blank a real one.

    Names only. ClickUp returns each tag as an object carrying colours and a
    creator id; A.I.R.'s parse_stored_tag_column (the scorer is served, see
    matcher/air_client) normalises strings,
    and storing the whole object would put presentation data into a matching
    signal. Order is sorted so a re-sync with reordered tags is not a write.
    """
    raw = task.get("tags")
    if raw is None:
        return None
    names = []
    for t in (raw if isinstance(raw, (list, tuple)) else []):
        name = t.get("name") if isinstance(t, dict) else t
        if isinstance(name, str) and name.strip():
            names.append(name.strip())
    return json.dumps(sorted(set(names)))


def build_plan(
    task: dict[str, Any],
    platforms: list[str],
    now_iso: str,
    drive_url: Optional[str] = None,
    drive_link_source: Optional[str] = None,
    parent_event: Optional[str] = None,
    event_clip: bool = False,
) -> dict[str, Any]:
    task_id = str(task.get("id"))
    title = task.get("name")
    clickup_url = task.get("url")
    status = (task.get("status") or {}).get("status") if isinstance(task.get("status"), dict) else None
    went_live_at = ms_to_iso(task.get("date_done"))
    created_at = ms_to_iso(task.get("date_created"))

    permalink = text_field(task, FIELD_LIVE_LINK)
    has_link = bool(permalink)
    # Second Chances provenance: the field (canonical link) or an intent hit
    # (candidate). Description text is already in the bulk payload — zero
    # extra API calls (measured 2026-08-09; same channel drive-link mining uses).
    sc_of_raw, sc_origin = sc_provenance(task, title, _task_description_text(task))
    # Drive link is resolved upstream (field -> description -> comments). A folder
    # link yields no file id (that's expected — drive.py handles folders later).
    drive_file_id = parse_drive_file_id(drive_url)
    sub_type = dropdown_label(task, FIELD_ASSET_TYPE)

    # content_id: the source asset. Prefer the Drive file id (so drive.py can
    # attach the owner to the same row next step); fall back to the ticket.
    # EVENT CLIPS always key on the ticket: sharing a Drive file with a platform
    # ticket must never collapse both onto one content row (the later stream order
    # would flip that row's pipeline and silently move the platform ticket out of
    # every main-pipeline surface).
    content_id = f"clickup:{task_id}" if event_clip else (drive_file_id or f"clickup:{task_id}")

    # Attribution (people + credits) is OWNED by ingest/attribute.py, which reads
    # the ClickUp ASSIGNEE as the editor — the reliable signal. The ticket CREATOR
    # is often ClickBot and the Drive owner is unreliable (Shared-Drive / folder
    # links), so clickup.py deliberately writes NO credits now: it's purely content
    # + posts. The Drive link is kept on the content row below as an ASSET REFERENCE
    # only, never as an editor signal. (person_from_user / users_field / PEOPLE_FIELDS
    # remain as importable hooks for attribute.py's future field-based roles.)
    people: dict[str, dict] = {}
    credits: list[dict] = []

    content = {
        "content_id": content_id,
        "title": title,
        "sub_type": sub_type,
        "clickup_tags": clickup_tags(task),
        "sc_of_raw": sc_of_raw,
        "sc_origin": sc_origin,
        "sc_src_task": task_id if sc_origin else None,
        "permalink_missing": 0 if has_link else 1,
        "drive_link_source": drive_link_source,
        "parent_event": parent_event,
        # Per-ticket ClickUp pipeline status, captured for EVERY ticket (not just published
        # ones) so the editor work-table can show standby / in progress / ready to post on
        # tickets that have no matched post yet — a nudge to keep ClickUp statuses current.
        "clickup_status": status,
        # 'event' = a platform-less Parent-Events clip (source material, not a platform
        # publish) — the value that keeps these rows OUT of every main-pipeline surface.
        # A clip that later gains a platform location re-ingests as 'main' (the upsert
        # overwrites pipeline), so the class self-heals in both directions.
        "pipeline": "event" if event_clip else "main",
        "origin": "clickup",
        "created_by": task_created_by(task),
        "source_drive_file_id": drive_file_id,
        "source_drive_url": drive_url,
        "clickup_task_id": task_id,
        "clickup_url": clickup_url,
        "went_live_at": went_live_at,
        # date_done: day-precise (YYYY-MM-DD) of the ClickUp date_done — the SAME source
        # backfill_content.py used, now written on every normal sync so week-windowed views
        # (the Weekly Platform Call Decks, the orphan-candidate windows) stay current instead
        # of frozen at the one-time backfill date. went_live_at IS ms_to_iso(date_done); the
        # [:10] matches backfill's dd_iso[:10] grain. COALESCE in _upsert_content keeps a null
        # (ticket not done yet) from ever clobbering an existing value.
        "date_done": went_live_at[:10] if went_live_at else None,
        "created_at": created_at,
    }

    # Resolved publish state ('published' | 'scheduled' | None) — pluggable resolver,
    # ClickUp status now (Publer-ready). Retained on the plan + on published rows; it no
    # longer banks 'scheduled' placeholder posts (those are RETIRED — View B reads the
    # pipeline_funnel snapshot, not per-post scheduled rows).
    post_state = resolve_post_state(task)

    # One post PER platform location (grain = one platform-publish; reach is per-platform,
    # so we intentionally do NOT dedupe). Only PUBLISHED tickets (a non-empty Live Link)
    # become posts; ready-to-post / in progress / standby produce none.
    posts: list[dict] = []
    supersede_scheduled_ids: list[str] = []
    if has_link:
        # PUBLISHED: a non-empty Live Link is ground truth that the post is OUT.
        # post_id is the permalink digest.
        #
        # THE URL BELONGS TO ITS OWN PLATFORM (operator, 2026-09-24). This loop used to mint
        # one row per platform LIST the task sits in, all carrying the same URL — an FB row
        # pointing at an IG post — which inflated per-platform post counts on cross-listed
        # tickets. The link's platform is read off its post_key prefix; when the url names a
        # platform, only that row is minted (even when the ticket is not listed there — the
        # url is the truth). A url no key recognises keeps the per-list behaviour. Additional
        # live posts on other platforms arrive through affirmed suggestions (web/suggestions).
        from ingest.rekey_to_air import platform_of_key  # noqa: PLC0415
        from web.post_key import post_key as _pk  # noqa: PLC0415
        url_platform = platform_of_key(_pk(permalink))
        targets = [url_platform] if url_platform else list(platforms)
        for platform in targets:
            posts.append({
                "post_id": make_post_id(platform, permalink, task_id),
                "content_id": content_id,
                "platform": platform,
                "handle_type": "main",
                "status": status,
                "post_state": "published",
                "permalink": permalink,
                "source": "clickup",
                "published_at": went_live_at,
                "ingested_at": now_iso,
            })
        # Legacy cleanup only: purge any stale 'scheduled' placeholder rows for this
        # ticket left by a pre-retirement DB, so it's counted once. (No new scheduled
        # rows are ever banked now.)
        supersede_scheduled_ids = [make_post_id(platform, None, task_id) for platform in platforms]
    # Non-published tickets produce NO post — the content row is still recorded
    # (permalink_missing=1) and the funnel counts them via the pipeline_funnel snapshot.

    return {
        "task_id": task_id,
        "platforms": platforms,
        "title": title,
        "status": status,
        "post_state": post_state,
        "content": content,
        "posts": posts,
        "supersede_scheduled_ids": supersede_scheduled_ids,
        "people": list(people.values()),
        "credits": credits,
        "parent_event": parent_event,
        "has_link": has_link,
        "has_drive_link": bool(drive_url),
        "has_file_id": bool(drive_file_id),
        "drive_link_source": drive_link_source,
    }


# --------------------------------------------------------------------------- #
# Writers (idempotent upserts) — COALESCE so best-effort nulls never clobber
# --------------------------------------------------------------------------- #
def _upsert_person(conn, p: dict, now_iso: str) -> None:
    conn.execute(
        """
        INSERT INTO people (person_id, display_name, drive_email, active, first_seen)
        VALUES (:person_id, :display_name, :drive_email, 1, :first_seen)
        ON CONFLICT(person_id) DO UPDATE SET
          -- EXISTING row wins (matches attribute.py, the authoritative people
          -- writer) so re-enabling a field-based role here can never clobber a
          -- richer display_name/drive_email already attributed.
          display_name = COALESCE(people.display_name, excluded.display_name),
          drive_email  = COALESCE(people.drive_email,  excluded.drive_email)
        """,
        {**p, "first_seen": now_iso},
    )


def resolve_sc_links(conn) -> dict[str, tuple[int, int]]:
    """POST-PASS second-chance resolution — recomputed EVERY sync (any scope):
    a post that arrives after its ticket links up on the next run, and a field
    value that stops resolving honestly reverts to NULL (the explicit
    unlinked-provenance state). Never guessed, never dropped silently —
    'field' rows with NULL sc_of_post_id ARE the unlinked census.

    Returns {sc_origin: (rows, unlinked_rows)} for the run summary."""
    conn.execute(
        """
        UPDATE content SET sc_of_post_id = CASE
            WHEN sc_of_raw IS NOT NULL
                 AND sc_of_raw IN (SELECT post_id FROM posts)
            THEN sc_of_raw ELSE NULL END
        WHERE origin = 'clickup'
          AND (sc_of_raw IS NOT NULL OR sc_of_post_id IS NOT NULL)
        """)
    return {r[0]: (r[1], r[2]) for r in conn.execute(
        """
        SELECT sc_origin, COUNT(*), SUM(CASE WHEN sc_of_post_id IS NULL
               THEN 1 ELSE 0 END)
        FROM content WHERE origin='clickup' AND sc_origin IS NOT NULL
        GROUP BY sc_origin
        """)}


def _upsert_content(conn, c: dict) -> None:
    # date_done is best-effort + COALESCE-guarded. Default it so a content dict that omits
    # the key (hand-built rows in tests, any future caller) still binds :date_done -> None
    # — which PRESERVES any existing value — instead of raising on the missing named param.
    c = {"date_done": None, "created_by": None, "sc_of_raw": None, "sc_origin": None,
         "sc_src_task": None, "clickup_tags": None, **c}
    conn.execute(
        """
        INSERT INTO content (content_id, title, sub_type, permalink_missing, drive_link_source,
            parent_event, clickup_status, pipeline, origin, created_by, source_drive_file_id,
            source_drive_url, clickup_task_id, clickup_url, went_live_at, date_done, created_at,
            sc_of_raw, sc_origin, sc_src_task, clickup_tags)
        VALUES (:content_id, :title, :sub_type, :permalink_missing, :drive_link_source,
            :parent_event, :clickup_status, :pipeline, :origin, :created_by, :source_drive_file_id,
            :source_drive_url, :clickup_task_id, :clickup_url, :went_live_at, :date_done, :created_at,
            :sc_of_raw, :sc_origin, :sc_src_task, :clickup_tags)
        ON CONFLICT(content_id) DO UPDATE SET
          title                = COALESCE(excluded.title, content.title),
          sub_type             = COALESCE(excluded.sub_type, content.sub_type),
          -- tags are DECLARATIVE on ClickUp's side: a tag removed there must
          -- disappear here, so this is a plain overwrite, not a COALESCE.
          -- Guarded on NOT NULL only, so a payload shape that omits the key
          -- entirely (hand-built rows, older fixtures) never blanks a stored value.
          clickup_tags         = CASE WHEN excluded.clickup_tags IS NOT NULL
                                      THEN excluded.clickup_tags ELSE content.clickup_tags END,
          parent_event         = COALESCE(excluded.parent_event, content.parent_event),
          -- the creator never changes; a null (older payload shape) never clobbers.
          created_by           = COALESCE(content.created_by, excluded.created_by),
          -- latest sync's status wins (a ticket advances standby -> ...); a null never clobbers.
          clickup_status       = COALESCE(excluded.clickup_status, content.clickup_status),
          -- once any contributing ticket has a Live Link, the asset isn't "missing".
          permalink_missing    = MIN(content.permalink_missing, excluded.permalink_missing),
          -- source priority is authoritative across tickets sharing one asset:
          -- field > description > comment.
          drive_link_source    = CASE
              WHEN excluded.drive_link_source = 'field'       OR content.drive_link_source = 'field'       THEN 'field'
              WHEN excluded.drive_link_source = 'description' OR content.drive_link_source = 'description' THEN 'description'
              WHEN excluded.drive_link_source = 'comment'     OR content.drive_link_source = 'comment'     THEN 'comment'
              ELSE COALESCE(content.drive_link_source, excluded.drive_link_source)
          END,
          pipeline             = excluded.pipeline,
          origin               = excluded.origin,
          source_drive_file_id = COALESCE(excluded.source_drive_file_id, content.source_drive_file_id),
          source_drive_url     = COALESCE(excluded.source_drive_url, content.source_drive_url),
          clickup_task_id      = COALESCE(excluded.clickup_task_id, content.clickup_task_id),
          clickup_url          = COALESCE(excluded.clickup_url, content.clickup_url),
          went_live_at         = COALESCE(excluded.went_live_at, content.went_live_at),
          -- date_done: the latest sync's value wins WHEN PRESENT (a ticket that just
          -- completed advances past the stale 2026-06-09 backfill); a null NEVER clobbers
          -- an existing backfilled value. Same COALESCE contract as backfill_content.py
          -- (date_done = COALESCE(:date_done, date_done)) and the went_live_at line above.
          date_done            = COALESCE(excluded.date_done, content.date_done),
          -- Second Chances provenance. 'field' LATCHES (the drive_link_source
          -- contract): multiple tickets can share one content row via the Drive
          -- file id, and a sibling ticket without the field must never clear a
          -- provenance the draft path wrote.
          -- Known dead end, accepted: deliberately EMPTYING the field in
          -- ClickUp cannot un-latch it (indistinguishable from a field-less
          -- sibling) — the remedy is replacing the value, or a manual reset. 'detected' deliberately does NOT
          -- latch — it follows the CURRENT sync, so renaming a false-positive
          -- ticket clears its candidate flag on the next ingest (candidates
          -- self-heal; provenance is durable).
          sc_of_raw            = CASE
              WHEN excluded.sc_origin = 'field' THEN excluded.sc_of_raw
              WHEN content.sc_origin  = 'field' THEN content.sc_of_raw
              ELSE NULL END,
          -- 'detected' clears only when the SAME ticket re-upserts without the
          -- marker (a renamed false positive self-heals); a provenance-less
          -- SIBLING ticket sharing the row — or the writethrough mirror of a
          -- new ticket — must not erase the candidate (review #2: pagination
          -- order would otherwise flicker the census).
          sc_origin            = CASE
              WHEN excluded.sc_origin = 'field' OR content.sc_origin = 'field' THEN 'field'
              WHEN excluded.sc_origin = 'detected' THEN 'detected'
              WHEN content.sc_origin = 'detected'
                   AND excluded.clickup_task_id IS NOT content.sc_src_task
                   THEN 'detected'
              ELSE excluded.sc_origin END,
          -- who set the surviving provenance — compared against sc_src_task
          -- (NOT clickup_task_id: that column is last-writer-wins on shared
          -- rows, which would let a sibling break same-ticket self-heal).
          sc_src_task          = CASE
              WHEN excluded.sc_origin = 'field' THEN excluded.clickup_task_id
              WHEN content.sc_origin  = 'field' THEN content.sc_src_task
              WHEN excluded.sc_origin = 'detected' THEN excluded.clickup_task_id
              WHEN content.sc_origin = 'detected'
                   AND excluded.clickup_task_id IS NOT content.sc_src_task
                   THEN content.sc_src_task
              ELSE NULL END
        """,
        c,
    )


def _upsert_post(conn, p: dict) -> None:
    conn.execute(
        """
        INSERT INTO posts (post_id, content_id, platform, handle_type, status, post_state, permalink,
            source, published_at, ingested_at)
        VALUES (:post_id, :content_id, :platform, :handle_type, :status, :post_state, :permalink,
            :source, :published_at, :ingested_at)
        ON CONFLICT(post_id) DO UPDATE SET
          content_id   = COALESCE(excluded.content_id, posts.content_id),
          platform     = excluded.platform,
          handle_type  = excluded.handle_type,
          status       = COALESCE(excluded.status, posts.status),
          post_state   = COALESCE(excluded.post_state, posts.post_state),
          permalink    = COALESCE(excluded.permalink, posts.permalink),
          source       = excluded.source,
          published_at = COALESCE(excluded.published_at, posts.published_at),
          ingested_at  = excluded.ingested_at
        """,
        p,
    )


def _upsert_credit(conn, credit: dict) -> None:
    conn.execute(
        """
        INSERT INTO credits (content_id, person_id, role, source)
        VALUES (:content_id, :person_id, :role, 'clickup')
        ON CONFLICT(content_id, person_id, role) DO UPDATE SET
          source = excluded.source
        """,
        credit,
    )


def write_plan(conn, plan: dict, now_iso: str) -> None:
    for person in plan["people"]:
        _upsert_person(conn, person, now_iso)
    _upsert_content(conn, plan["content"])
    for post in plan["posts"]:
        _upsert_post(conn, post)
    # A ticket that moved ready-to-post -> complete: remove its stale scheduled
    # placeholder(s) so it is counted once (as published), never twice. The
    # post_state guard means this can only ever delete a scheduled placeholder.
    for pid in plan.get("supersede_scheduled_ids", []):
        conn.execute(
            "DELETE FROM posts WHERE post_id = ? AND post_state = 'scheduled'", (pid,)
        )
    for credit in plan["credits"]:
        _upsert_credit(conn, credit)


def resolve_parent_chains(conn, name_by_id: dict[str, Optional[str]],
                          parent_by_id: dict[str, Optional[str]]) -> int:
    """POST-PASS parent resolution over the full streamed task universe.

    Runs after the stream (full syncs only), when the id->name / id->parent maps are
    COMPLETE — the inline resolve_parent_event() sees only tasks streamed so far, so
    a clip that streams before its parent stores a raw id. For EVERY content row whose
    clickup_task_id was streamed this run (current AND prior runs' rows — raw-id
    parent_events from old syncs heal here too):
      * parent_event    -> the immediate parent's NAME when known (else keep existing,
                           else the raw id) — display value, never a join key;
      * top_level_parent-> the walked-chain topmost ancestor's TASK ID (the
                           parent_events join key; NULL for top-level tickets,
                           overwritten unconditionally — 'no parent' is a real value).
    Returns the number of rows updated."""
    updates = []
    for task_id, parent_id in parent_by_id.items():
        top = walk_top_level_parent(task_id, parent_by_id)
        pname = name_by_id.get(parent_id) if parent_id else None
        updates.append({"tid": task_id, "pname": pname, "pid": parent_id, "top": top})
    cur = conn.executemany(
        """
        UPDATE content SET
          parent_event     = COALESCE(:pname, parent_event, :pid),
          top_level_parent = :top
        WHERE clickup_task_id = :tid
        """,
        updates,
    )
    return cur.rowcount if cur.rowcount is not None and cur.rowcount >= 0 else 0


# --------------------------------------------------------------------------- #
# Pipeline-funnel snapshot (View B hygiene) — counts only, no metrics
# --------------------------------------------------------------------------- #
def write_pipeline_funnel(conn, counts: dict, link_counts: dict, captured_at: str) -> None:
    """Replace the pipeline_funnel snapshot with per-status (tickets, with_link) tallies.

    `counts`/`link_counts` are keyed by the raw ClickUp status string. Wholesale replace
    so a status that empties out doesn't linger. Pure counts — no metrics involved."""
    conn.execute("DELETE FROM pipeline_funnel")
    for status, n in counts.items():
        key = (status or "").strip().lower()
        ord_ = PIPELINE_STATUS_ORDER.index(key) if key in PIPELINE_STATUS_ORDER else len(PIPELINE_STATUS_ORDER)
        conn.execute(
            "INSERT INTO pipeline_funnel (status, ord, tickets, with_link, captured_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (key, ord_, n, int(link_counts.get(status, 0)), captured_at),
        )


def sync_pipeline_funnel(limit: Optional[int] = None) -> tuple[dict, dict]:
    """Fast, stream-only refresh of the pipeline_funnel snapshot.

    Tallies EVERY in-scope ticket by status + Live-Link presence in a single team-task
    stream — no per-ticket calls, no Drive resolution, no metrics. Read-only against
    ClickUp; the only write is the local pipeline_funnel table. Returns (counts, links).
    """
    cfg = load_config()
    client = ClickUpClient(cfg["token"])
    by_id, by_name = build_platform_maps(client.list_lists(cfg["folder_id"]))
    scope = [PARENT_EVENTS_LIST_ID] + list(by_id.keys())

    counts: dict[str, int] = {}
    links: dict[str, int] = {}
    seen = 0
    for task in client.iter_team_tasks(cfg["workspace_id"], scope):
        if should_skip_task(task.get("name")):
            continue
        if not task_platforms(task, by_id, by_name):
            continue
        if limit is not None and seen >= limit:
            break
        seen += 1
        status = (task.get("status") or {}).get("status") if isinstance(task.get("status"), dict) else None
        counts[status] = counts.get(status, 0) + 1
        if text_field(task, FIELD_LIVE_LINK):
            links[status] = links.get(status, 0) + 1

    db.init_db()
    conn = db.get_connection()
    try:
        write_pipeline_funnel(conn, counts, links, datetime.now(timezone.utc).isoformat())
        conn.commit()
    finally:
        conn.close()
    return counts, links


# --------------------------------------------------------------------------- #
# Dry-run printing
# --------------------------------------------------------------------------- #
def print_plan(plan: dict) -> None:
    c = plan["content"]
    plats = ", ".join(plan["platforms"]) or "(none)"
    print(f"\n[{plats}] task {plan['task_id']} — {plan['title'] or '(no title)'}")
    print(f"  status          : {plan['status'] or '-'}")
    print(f"  content_id      : {c['content_id']}")
    print(f"  source_drive_url: {c['source_drive_url'] or '-'}")
    print(f"  drive_link_src  : {c['drive_link_source'] or '-'}")
    print(f"  parent_event    : {c['parent_event'] or '-'}")
    print(f"  sub_type        : {c['sub_type'] or '-'}")
    print(f"  went_live_at    : {c['went_live_at'] or '-'}")
    if plan["posts"]:
        for p in plan["posts"]:
            tag = (p.get("post_state") or "?").upper()
            print(f"  post [{tag:9}]: {p['platform']:<10} {p['post_id']}  <- {p['permalink']}")
    else:
        print(f"  post            : no post — not yet live (status {plan['status'] or '-'!r}); counted in the funnel only")
    # clickup.py writes no credits — attribution is owned by ingest/attribute.py.
    print("  credit          : (attribution handled by attribute.py)")


# --------------------------------------------------------------------------- #
# Run
# --------------------------------------------------------------------------- #
def run(limit: Optional[int], dry_run: bool, list_filter: Optional[str],
        skip_drive_resolve: bool = False, include_archive: bool = False,
        stats_out: Optional[dict] = None) -> int:
    """Returns an EXIT CODE, not a count — 0 ok, 1 API error, 2 config error.

    `stats_out`, when given, is FILLED with what the run actually did. The
    return value cannot carry that: web/job_health needs units of work to raise
    EMPTY (succeeded, expected work, did zero), and reading an exit code as a
    unit count would make a successful run (rc=0) look like zero work and fire a
    permanent false EMPTY — manufacturing the exact bug the ledger exists to
    catch. A caller-supplied dict rather than a module global, because a
    module-level mutable here is per-worker state under multiple workers.
    """
    cfg = load_config()
    client = ClickUpClient(cfg["token"])
    now_iso = datetime.now(timezone.utc).isoformat()

    lists = client.list_lists(cfg["folder_id"])
    by_id, by_name = build_platform_maps(lists)

    platform_filter = None
    if list_filter:
        platform_filter = list_filter.strip().lower()
        if platform_filter not in by_name:
            print(f"No platform list named {list_filter!r} in folder {cfg['folder_id']}.",
                  file=sys.stderr)
            return 1

    # Source from the team endpoint scoped to Parent Events (where the real
    # tickets are homed) + the platform lists themselves (for any home-listed
    # stragglers). Each task is mapped to platform(s) via its `locations`.
    scope_list_ids = [PARENT_EVENTS_LIST_ID] + list(by_id.keys())
    print(f"{'DRY-RUN: ' if dry_run else ''}sourcing tasks from team {cfg['workspace_id']} "
          f"scoped to Parent Events + {len(by_id)} platform list(s).")

    conn = None
    footage_cached: set = set()   # parent task_ids with a stored footage link (skip refetch)
    if not dry_run:
        db.init_db()  # ensure schema + migrations
        conn = db.get_connection()
        footage_cached = {r[0] for r in conn.execute(
            "SELECT task_id FROM parent_events WHERE footage_link IS NOT NULL")}

    seen = with_link = without_link = with_drive = skipped = 0
    no_platform = posts_planned = multi_platform = subtasks = event_clips = 0
    drive_field = drive_description = drive_comment = drive_none = drive_errors = 0
    chain_updates = footage_fetches = 0
    sc_counts: dict = {}
    event_parents: list[dict] = []   # parent_events registry rows collected this run
    funnel_counts: dict = {}   # status -> in-scope ticket count (pipeline_funnel snapshot)
    funnel_links: dict = {}    # status -> # of those carrying a Live Link
    name_by_id: dict[str, Optional[str]] = {}
    parent_by_id: dict[str, Optional[str]] = {}
    try:
        for task in client.iter_team_tasks(cfg["workspace_id"], scope_list_ids):
            # Build the parent-chain maps incrementally as tasks stream by. The inline
            # resolve is stream-order dependent; resolve_parent_chains() re-resolves
            # everything against the COMPLETE maps after the stream (full syncs).
            tid = str(task.get("id"))
            name_by_id[tid] = task.get("name")
            _pid = task.get("parent")
            parent_by_id[tid] = str(_pid) if _pid and str(_pid) != tid else None

            if should_skip_task(task.get("name")):
                skipped += 1
                continue

            # Parent-events registry: every TOP-LEVEL PE-homed task whose name carries
            # the `YYYY-MM-DD | Name` convention registers (live era always; the 2007-2025
            # archive import only behind --include-archive — read-and-flag, nothing more).
            # Platform-scoped runs skip: the registry is a whole-list product.
            if platform_filter is None and not task.get("parent") \
                    and str((task.get("list") or {}).get("id")) == PARENT_EVENTS_LIST_ID:
                parsed = parse_event_name(task.get("name"))
                if parsed and (include_archive or parsed["era"] == "live"):
                    footage_url = footage_src = None
                    # Footage resolution: live era only, skipped when a link is already
                    # stored (parent_events caches it, so steady-state syncs fetch only
                    # for NEW events). Deliberately NOT behind --skip-drive-resolve: the
                    # hosted sync always sets that flag, and this is a bounded (<= cap),
                    # self-shrinking lookup — not the per-ticket fan-out the flag guards.
                    if parsed["era"] == "live" and tid not in footage_cached:
                        try:
                            footage_url, footage_src, fetched = resolve_footage_link(
                                task, client,
                                allow_fetch=footage_fetches < FOOTAGE_FETCH_CAP)
                            footage_fetches += 1 if fetched else 0
                        except requests.exceptions.RequestException as exc:
                            print(f"[clickup] footage-resolve skipped for event {tid}: {exc}",
                                  file=sys.stderr)
                    event_parents.append({
                        "task_id": tid, "name": task.get("name"),
                        "event_name": parsed["event_name"],
                        "event_date": parsed["event_date"], "era": parsed["era"],
                        "status": _clickup_status(task),
                        "clickup_url": task.get("url"),
                        "footage_link": footage_url, "footage_link_source": footage_src,
                        "seen_at": now_iso,
                    })

            platforms = task_platforms(task, by_id, by_name, platform_filter)
            event_clip = False
            if not platforms:
                # Platform-less Parent-Events SUBTASKS ([Larry Clip]s, standby clips,
                # ClickBot stubs) are EVENT CLIPS: they must reach `content` (the events
                # rollup counts them) but produce no posts, never enter the pipeline
                # funnel, and ingest as pipeline='event'. A --list run is explicitly
                # platform-scoped, so it keeps the old skip.
                event_clip = platform_filter is None and is_event_clip(task, platforms)
                if not event_clip:
                    no_platform += 1  # not a platform-publish (or filtered out)
                    continue
            else:
                # Pipeline-funnel tally: count every PLATFORM ticket by status + Live-Link
                # presence (cheap; no extra calls). Written below only on a full sync.
                # Event clips stay OUT — the funnel is the platform-publish pipeline.
                _fstatus = (task.get("status") or {}).get("status") if isinstance(task.get("status"), dict) else None
                funnel_counts[_fstatus] = funnel_counts.get(_fstatus, 0) + 1
                if text_field(task, FIELD_LIVE_LINK):
                    funnel_links[_fstatus] = funnel_links.get(_fstatus, 0) + 1
            if limit is not None and (seen + event_clips) >= limit:
                print(f"\nReached --limit {limit}.")
                break

            # Resolve the Drive link (field -> description -> comments) and the parent
            # event BEFORE building the plan. resolve_drive_link can make up to 2 EXTRA
            # ClickUp calls per ticket (get_task / get_task_comments). --skip-drive-resolve
            # skips it ENTIRELY (fast bulk / clickup_status backfill) — content + clickup_status
            # are still written from the already-streamed task. Otherwise, if one call stalls or
            # fails after its retries, skip THIS ticket's resolution and keep going — one bad
            # call must never abort the run.
            if skip_drive_resolve:
                drive_url, drive_src = None, None
            elif event_clip:
                # Event clips: FIELD-ONLY drive resolution (payload-local, zero extra
                # API calls). The 2-extra-call description/comment fallback stays a
                # platform-ticket affordance — hundreds of clips per sync would
                # otherwise double the run's call volume.
                drive_url = _best_candidate(
                    extract_drive_candidates(text_field(task, FIELD_FINAL_ASSET)))
                drive_src = "field" if drive_url else None
            else:
                try:
                    drive_url, drive_src = resolve_drive_link(task, client)
                except requests.exceptions.RequestException as exc:
                    drive_url, drive_src = None, None
                    drive_errors += 1
                    print(f"[clickup] drive-resolve skipped for task {task.get('id')}: {exc}",
                          file=sys.stderr)
            parent_event = resolve_parent_event(task, name_by_id)
            plan = build_plan(task, platforms, now_iso, drive_url, drive_src, parent_event,
                              event_clip=event_clip)
            if dry_run:
                print_plan(plan)
            else:
                write_plan(conn, plan, now_iso)

            if event_clip:
                # Event clips keep their own tally; the platform counters below keep
                # their historical meaning (platform-publish tickets only).
                event_clips += 1
                continue
            seen += 1
            posts_planned += len(plan["posts"])
            if len(platforms) > 1:
                multi_platform += 1
            if plan["has_link"]:
                with_link += 1
            else:
                without_link += 1
            if plan["has_drive_link"]:
                with_drive += 1
            if plan["parent_event"]:
                subtasks += 1
            if drive_src == "field":
                drive_field += 1
            elif drive_src == "description":
                drive_description += 1
            elif drive_src == "comment":
                drive_comment += 1
            else:
                drive_none += 1
        # Registry upserts are idempotent + self-contained, so even a --limit run's
        # partial collection is safe to write (the next full sync completes it).
        if conn is not None:
            for row in event_parents:
                upsert_parent_event(conn, row)
        # Refresh the pipeline-funnel snapshot only on a FULL sync (no --limit, no
        # --list filter) so it always reflects the WHOLE pipeline, never a subset.
        if conn is not None and limit is None and platform_filter is None:
            write_pipeline_funnel(conn, funnel_counts, funnel_links, now_iso)
            # POST-PASS parent resolution — only meaningful when the maps cover the
            # WHOLE stream (a --limit/--list break leaves chains half-collected, and
            # a partial walk would report a middle node as "top"). Heals raw-id
            # parent_events from earlier runs and writes top_level_parent for every
            # content row whose ticket streamed this run.
            chain_updates = resolve_parent_chains(conn, name_by_id, parent_by_id)
        if conn is not None:
            sc_counts = resolve_sc_links(conn)
        if conn is not None:
            conn.commit()
    finally:
        if conn is not None:
            conn.close()

    verb = "would write" if dry_run else "wrote"
    print("\n" + "=" * 64)
    print(f"SUMMARY ({'dry-run' if dry_run else 'write'})")
    print(f"  tasks seen (platform-associated)    : {seen}")
    print(f"    of which subtasks (have parent)   : {subtasks}")
    print(f"    of which multi-platform           : {multi_platform}")
    print(f"  event clips (platform-less, PE)     : {event_clips}")
    print(f"  parent chains re-resolved (rows)    : {chain_updates}")
    if not dry_run:
        fld = sc_counts.get("field", (0, 0))
        det = sc_counts.get("detected", (0, 0))
        print(f"  second-chance provenance            : field {fld[0]} "
              f"({fld[1]} unlinked) / detected {det[0]} (candidates, unlinked by design)")
    ev_live = sum(1 for r in event_parents if r["era"] == "live")
    ev_footage = sum(1 for r in event_parents if r["footage_link"])
    print(f"  event parents registered            : {len(event_parents)} "
          f"(live {ev_live} / archive {len(event_parents) - ev_live}; "
          f"footage {ev_footage} new, {footage_fetches} rich-fetched)")
    print(f"  posts {verb:<10}                   : {posts_planned}")
    print(f"  with Live Link (-> posts)           : {with_link}")
    print(f"  without Live Link (flagged)         : {without_link}")
    print(f"  with Drive link present             : {with_drive}")
    print(f"    field / description / comment / none : "
          f"{drive_field} / {drive_description} / {drive_comment} / {drive_none}")
    print(f"  drive-resolve skipped (net errors)  : {drive_errors}")
    if skip_drive_resolve:
        print("  drive-link resolution               : SKIPPED (--skip-drive-resolve)")
    print(f"  skipped (TESTING/DO NOT USE)        : {skipped}")
    print(f"  no platform location (ignored)      : {no_platform}")
    print("=" * 64)
    if stats_out is not None:
        stats_out.update(tickets_seen=seen, posts_planned=posts_planned,
                         with_link=with_link, without_link=without_link,
                         with_drive=with_drive, event_clips=event_clips,
                         drive_errors=drive_errors)
    return 0


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Ingest completed ClickUp tickets into attribution.db (read-only against ClickUp).")
    parser.add_argument("--limit", type=int, default=None, help="Max tasks to process (across lists).")
    parser.add_argument("--dry-run", action="store_true", help="Print what would be written; touch no DB.")
    parser.add_argument("--list", dest="list_filter", default=None, help="Restrict to one list by name (e.g. instagram).")
    parser.add_argument("--skip-drive-resolve", action="store_true",
                        help="Skip per-ticket Drive-link resolution (no get_task/get_task_comments "
                             "calls) — far faster for bulk / clickup_status backfill runs. Content + "
                             "clickup_status are still written from the streamed task. (The bounded "
                             "event-parent footage lookup still runs — it is cached in parent_events "
                             "and only fetches for events with no stored link.)")
    parser.add_argument("--include-archive", action="store_true",
                        help="Also register archive-era event parents (name-dates before 2026 — the "
                             "bulk ClickUp-Professional-Services import) in parent_events, flagged "
                             "era='archive'. Read-and-flag only; default runs import the live era.")
    args = parser.parse_args(argv)

    try:
        return run(limit=args.limit, dry_run=args.dry_run, list_filter=args.list_filter,
                   skip_drive_resolve=args.skip_drive_resolve,
                   include_archive=args.include_archive)
    except ConfigError as exc:
        print(f"[clickup] {exc}", file=sys.stderr)
        return 2
    except requests.HTTPError as exc:
        print(f"[clickup] ClickUp API error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

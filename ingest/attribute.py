"""Pipeline B attribution: ClickUp ASSIGNEE -> editor credit in attribution.db.

READ-ONLY against ClickUp. Writes only the local SQLite DB (people + credits, and
a minimal content row as an ASSET REFERENCE so the credit has something to hang on).

Why the assignee (confirmed from live API inspection):
  - The reliable editor signal is the ClickUp ticket ASSIGNEE — a real person with
    an @agency.com / @agency.com email (e.g. Corey Knight, Nell Tate).
  - The Drive owner is unreliable (Shared-Drive-owned, mostly FOLDER links, no
    individual owner) — never used for the editor.
  - The ticket CREATOR is often ClickBot (id -1, clickbot@clickup.com) — excluded.

Identity resolution (one human = one person_id):
  - Per-email identity: agency.com and agency.com collapse by local-part
    (corey.knight@agency.com == corey.knight@agency.com); everyone else
    is keyed by full email.
  - Cross-email MERGE by display name: the same human is often assigned under a
    corporate email on some tickets and a personal one on others (e.g. Julia Fenn
    as julia.fenn@agency.com AND jufreelance@example.com). Per-email keying
    can't bridge those, so identities sharing a full (multi-word) display name are
    merged onto one canonical person_id — the corporate (local-part) id wins. Existing
    splits already in the DB self-heal: their credits re-point and the duplicate row
    is dropped, idempotently, on the next run.
  - The ONLY exclusions are BOTS: ClickBot (id -1) and ANY *.clickup.com email. There
    is NO human allow-list or exclude-list — every real assignee is an editor, including
    occasional ones (e.g. a dev who edits now and then). Editors are discovered purely
    from assignees, every sync; newly-assigned people appear automatically, no code change.
  - Assignees with no real email are skipped (can't key/contact them reliably).

Roles: `editor` (assignee) and `designer` (the users-type "Designer" custom field,
prospective-only — attribution_method='designer') are active. Ideator / Who Filmed
It? / Miner stay DISABLED hooks in ROLE_EXTRACTORS — enabling one is a single
uncommented line.

Empty-assignee fallback (opt-in: --resolve-asset-fallback):
  - The ASSIGNEE is the gold standard and ALWAYS wins. When a ticket has no eligible
    assignee, we optionally recover the likely editor from WHO DELIVERED THE FINAL ASSET
    — the author of the asset-delivery comment (a Drive link or an image/video drop).
    Confirmed from live recon: real people (e.g. Bárbara, Julia) drop "Final asset:
    <drive link>" comments; ClickBot only posts "@assignees …" noise.
  - Every credit records `attribution_method`: 'assignee' (high) vs
    'asset_provider_fallback' (low), surfaced in the UI so a fallback is never mistaken
    for a confirmed credit. Assignee supersedes a prior fallback on the same content.
  - PERFORMANCE: this is the ONLY per-ticket call, gated behind the flag, and only for
    the empty-assignee subset (one get_task_comments each). Default runs stay
    assignee-only and fast — do not undo that.
  - The resolved person goes through the SAME normalize_person + name-bridge merge, so a
    fallback-Bárbara collapses to the same canonical person as assignee-Bárbara. Resolve
    a single individual or ABSTAIN (never guess). "Who delivered the asset" is a strong
    but imperfect proxy for "who edited it" — hence low-confidence, assignee-always-wins.

Content linkage: each in-scope ticket keys on `clickup:<task_id>`, read straight
from the task object in the bulk team-task list — NO per-ticket Drive/comment fetch.
That fetch is clickup.py's job (and was the source of a full-run hang). For the
common case clickup.py also keys on `clickup:<task_id>`, so credits and posts
converge on the same content row.

ONE PASS, no per-ticket API calls: everything below reads from the task objects the
team-task endpoint already returns. The only network call is paging that endpoint.

Usage:
  python ingest/attribute.py --dry-run            # print title + assignee->editor
  python ingest/attribute.py --dry-run --limit 30
  python ingest/attribute.py --list instagram     # restrict to one platform list
  python ingest/attribute.py                       # write people + credits
"""

from __future__ import annotations

import argparse
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Optional

import requests

# Make `db` and sibling `ingest` modules importable as a script or a module.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from db import db  # noqa: E402
from ingest import auto_credit  # noqa: E402  (the automated-entity ids, for alias-direction validation)
from ingest import clickup  # noqa: E402  (reuse client, scoping, drive resolution)

# agency.com and agency.com are the SAME org for attribution; collapse by
# local-part so one human isn't split across two domains.
AGENCY_DOMAINS = {"agency.com", "agency.com"}

# ClickUp automation users are never real editors. ClickUp gives bots/automation
# NEGATIVE ids (ClickBot -1, the Weekend Tickets Aggregator Agent -29304380, etc.),
# while real members have positive ids — so "id < 0" excludes them all generally.
# *.clickup.com emails are the other bot tell.
CLICKBOT_ID = -1
BOT_EMAIL_SUFFIX = "clickup.com"

# Departed editors to remove ENTIRELY and durably: their canonical person_id is never credited
# (skipped in resolve_plan, so they leave no new people/credits) AND any existing person + credit
# rows are swept every run (purge_suppressed). This is idempotent — attribute.py UPSERTS current
# assignees with no exclude-list otherwise, so a plain one-off delete would be undone the next run
# if the person is still a ClickUp assignee; this keeps them gone. Keyed on the canonical id (the
# email local-part for agency/agency, matching normalize_person).
SUPPRESSED_EDITORS: set[str] = {"bryn.lake"}  # Bryn Lake — no longer on the team (2026-07-01)

# Explicit identity aliases (variant person_id -> canonical person_id) for duplicates the automatic
# name-bridge can't catch: it only merges MULTI-WORD names, so single-token display names (and a
# known automation alias like LarryAlt) never group. Applied durably in resolve_identities so every
# run re-points the variant's credits onto the canonical AND never re-splits them. An alias is a
# REDIRECT of credits, not a merge of display fields — the canonical keeps its own name/email.
IDENTITY_ALIASES: dict[str, str] = {
    # LarryAlt (minilab@founderprime.com — a ClickUp assignee record) IS the automation, the same
    # entity as the automated 'larry'. Confirmed by Akash 2026-07-01. Fold it into Larry.
    "minilab@founderprime.com": "larry",
}

def _validate_aliases(aliases: dict[str, str], automated_ids: set[str]) -> None:
    """Fail LOUDLY on a malformed alias — a reversed/typo entry would silently merge the WRONG way
    (e.g. absorbing the automated 'larry' INTO a ClickUp assignee variant). Rules: no self-map; an
    automated entity may be a merge TARGET (canonical) but NEVER a source (variant); no chains (a
    canonical must not also be a variant key)."""
    for variant, canon in aliases.items():
        if variant == canon:
            raise ValueError(f"IDENTITY_ALIASES: {variant!r} maps to itself.")
        if variant in automated_ids:
            raise ValueError(
                f"IDENTITY_ALIASES: the automated entity {variant!r} is used as a merge SOURCE — "
                f"that reverses the alias (it would absorb {variant!r} into {canon!r}). Automated "
                f"entities are merge targets only; did you mean {canon!r}: {variant!r}?")
    if not set(aliases).isdisjoint(aliases.values()):
        raise ValueError("IDENTITY_ALIASES: a canonical target must not also be a variant key (no chains).")


_validate_aliases(IDENTITY_ALIASES, {e["person_id"] for e in auto_credit.AUTOMATED_ENTITIES})


# --------------------------------------------------------------------------- #
# Person normalization (one place; shared by every role)
# --------------------------------------------------------------------------- #
def normalize_person(user: dict[str, Any]) -> Optional[dict[str, Optional[str]]]:
    """A ClickUp user object -> a people row, or None if it must be excluded.

    Excludes ClickBot (id -1), any *.clickup.com email, and users with no email.
    For agency.com / agency.com, person_id is the email local-part so the two
    domains unify; for everyone else person_id is the full (lowercased) email.
    """
    if not user:
        return None
    uid = user.get("id")
    if uid is not None and uid < 0:        # ClickBot (-1), aggregator agents, any automation user
        return None
    email = (user.get("email") or "").strip().lower()
    local, sep, domain = email.rpartition("@")
    # Require a real address: an '@' with a non-empty local-part AND domain. This
    # rejects '', 'noat', '@agency.com' (empty local), 'x@' (empty domain) and a
    # bare '@' — none is a creditable person, and a degenerate key ('' or '@')
    # would collapse such entries under one phantom person row.
    if not sep or not local or not domain:
        return None
    if domain == BOT_EMAIL_SUFFIX or domain.endswith("." + BOT_EMAIL_SUFFIX):
        return None

    name = user.get("username") or user.get("name") or None
    if domain in AGENCY_DOMAINS:
        person_id = local                    # local-part unifies agency/agency
    else:
        person_id = email                    # external collaborators keyed by full email
    # drive_email keeps the ACTUAL address seen so the person stays contactable.
    return {"person_id": person_id, "display_name": name, "drive_email": email}


# --------------------------------------------------------------------------- #
# Cross-email identity merge (the name bridge) — one human = one person_id
# --------------------------------------------------------------------------- #
def name_key(display_name: Optional[str]) -> Optional[str]:
    """A merge key from a display name, or None if the name is too weak to merge on.

    Only MULTI-WORD names (a first AND last name) are mergeable: single tokens like
    "Nell" or "Sam" are far too collision-prone to safely unify two different
    emails. Lowercased with collapsed whitespace so "Julia  Fenn" == "julia fenn".
    """
    if not display_name:
        return None
    key = " ".join(display_name.strip().lower().split())
    return key if " " in key else None


def _is_agency_email(email: Optional[str]) -> bool:
    return bool(email) and email.rpartition("@")[2] in AGENCY_DOMAINS


def _better_name(a: Optional[str], b: Optional[str]) -> Optional[str]:
    """Keep the more complete display name (longer wins; non-empty beats empty)."""
    if not a:
        return b
    if not b:
        return a
    return a if len(a) >= len(b) else b


def _better_email(a: Optional[str], b: Optional[str]) -> Optional[str]:
    """Prefer a corporate (agency) address so the merged person stays reachable at
    their work email; otherwise keep whichever exists."""
    if _is_agency_email(a):
        return a
    if _is_agency_email(b):
        return b
    return a or b


def choose_canonical(person_ids: set[str]) -> str:
    """The stable canonical id for a merge group: a corporate local-part id (no '@')
    wins over a full-email id; ties break lexicographically so it's deterministic
    across runs (re-runs never flip the winner)."""
    local_part_ids = sorted(pid for pid in person_ids if "@" not in pid)
    return local_part_ids[0] if local_part_ids else sorted(person_ids)[0]


def resolve_identities(
    identities: list[dict[str, Any]],
) -> tuple[dict[str, str], dict[str, dict[str, Optional[str]]]]:
    """Fold a pile of per-email identities into canonical people.

    Input is every identity seen THIS run plus everyone already in the DB, so a merge
    is stable whether or not a given ticket is re-encountered. Returns:
      id_map        : {variant_person_id -> canonical_person_id}  (only ids that move)
      canon_records : {canonical_person_id -> {display_name, drive_email}}  (merged best)
    """
    raw: dict[str, dict[str, Optional[str]]] = {}
    for idn in identities:
        pid = idn["person_id"]
        cur = raw.setdefault(pid, {"display_name": None, "drive_email": None})
        cur["display_name"] = _better_name(cur["display_name"], idn.get("display_name"))
        cur["drive_email"] = _better_email(cur["drive_email"], idn.get("drive_email"))

    # Group person_ids by their (mergeable) full-name key.
    groups: dict[str, set[str]] = {}
    for pid, rec in raw.items():
        nk = name_key(rec["display_name"])
        if nk:
            groups.setdefault(nk, set()).add(pid)

    id_map: dict[str, str] = {}
    for pids in groups.values():
        if len(pids) > 1:
            canon = choose_canonical(pids)
            for pid in pids:
                if pid != canon:
                    id_map[pid] = canon

    # Explicit aliases the name-bridge can't reach (single-token names / a known automation alias):
    # redirect the variant's id to its canonical. Applied AFTER the name-bridge so it wins. Guarded
    # on BOTH ids being present this run/DB — requiring the CANONICAL to exist (canon in raw, i.e. in
    # the DB via load_existing_people or a live identity) means prune_merged's re-point can never
    # fail the credits FK and DELETE the variant's credits without moving them (no data loss).
    for variant, canon in IDENTITY_ALIASES.items():
        if variant in raw and canon in raw and variant != canon:
            id_map[variant] = canon

    # Merge each raw record into its canonical id's best name + email — but an explicit-alias VARIANT
    # is a pure id redirect: skip folding its display fields so the canonical (e.g. the automated
    # 'Larry') keeps its OWN name/email rather than absorbing the variant's ("LarryAlt"/its address).
    canon_records: dict[str, dict[str, Optional[str]]] = {}
    for pid, rec in raw.items():
        canon = id_map.get(pid, pid)
        if pid != canon and pid in IDENTITY_ALIASES:
            continue
        cr = canon_records.setdefault(canon, {"display_name": None, "drive_email": None})
        cr["display_name"] = _better_name(cr["display_name"], rec["display_name"])
        cr["drive_email"] = _better_email(cr["drive_email"], rec["drive_email"])
    return id_map, canon_records


def load_existing_people() -> list[dict[str, Any]]:
    """Read existing people (READ-ONLY) so the merge universe includes humans whose
    tickets aren't in this run. Never writes; returns [] if the DB doesn't exist yet."""
    path = db.get_db_path()
    if not path.exists():
        return []
    # WAL-safe read-only: a `mode=ro` URI connection cannot open a WAL database when
    # the -wal/-shm sidecars are absent ("unable to open database file"). Open normally
    # and enforce read-only with PRAGMA query_only — works whether or not a writer is
    # active, and still rejects any write. Never writes the data.
    conn = sqlite3.connect(f"file:{path}", uri=True)
    try:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only = ON;")
        return [
            {"person_id": r["person_id"], "display_name": r["display_name"],
             "drive_email": r["drive_email"]}
            for r in conn.execute("SELECT person_id, display_name, drive_email FROM people")
        ]
    finally:
        conn.close()


# --------------------------------------------------------------------------- #
# Role extractors — the hook surface for adding roles later
# --------------------------------------------------------------------------- #
def _assignees(task: dict[str, Any]) -> list[dict[str, Any]]:
    return task.get("assignees") or []


# role -> function(task) -> list[clickup user objects].
# Enabling a field-based role later is a single uncommented line — the writer,
# normalization, and exclusions already handle any (role -> users) mapping.
ROLE_EXTRACTORS: dict[str, Callable[[dict[str, Any]], list[dict[str, Any]]]] = {
    "editor": _assignees,
    # designer: PROSPECTIVE-ONLY, from the users-type "Designer" custom field. The team
    # populates it going forward; historical tickets are sparse BY DESIGN (no backfill) —
    # anyone who sets the field on a past ticket corrects that post for free. Matched by
    # name until the field exists in ClickUp (FIELD_DESIGNER pins the id afterwards); an
    # absent/unset field yields [] so unpopulated tickets behave exactly as before.
    "designer": lambda t: clickup.users_field(t, clickup.FIELD_DESIGNER, name="Designer"),
    # "Ideator":        lambda t: clickup.users_field(t, clickup.FIELD_IDEATOR),
    # "Who Filmed It?": lambda t: clickup.users_field(t, clickup.FIELD_WHO_FILMED),
    # "Miner":          lambda t: clickup.users_field(t, clickup.FIELD_MINER),
}

# Field-based roles carry their own attribution_method (confidence/provenance tag) —
# an explicit "Designer" entry is not an assignee inference.
ROLE_METHODS = {"designer": "designer"}


# --------------------------------------------------------------------------- #
# Per-ticket identity extraction + plan resolution (pure — no DB, no network)
# --------------------------------------------------------------------------- #
def ticket_identities(task: dict[str, Any]) -> list[dict[str, Any]]:
    """Every eligible (role, person) read straight off the task object, normalized and
    de-duplicated. No canonical merge yet — that needs the whole run's identities."""
    out: list[dict[str, Any]] = []
    seen: set[tuple] = set()
    for role, extractor in ROLE_EXTRACTORS.items():
        for user in extractor(task):
            person = normalize_person(user)
            if not person:
                continue
            key = (person["person_id"], role)
            if key in seen:
                continue
            seen.add(key)
            out.append({**person, "role": role})
    return out


def resolve_plan(
    content_id: str,
    identities: list[dict[str, Any]],
    id_map: dict[str, str],
    canon_records: dict[str, dict[str, Optional[str]]],
    method: str = "assignee",
) -> dict[str, Any]:
    """Map a ticket's raw identities through the canonical id map into people + credit
    rows. Each person carries the merged best display_name/email for its canonical id.
    `method` ('assignee' | 'asset_provider_fallback') is stamped on every credit so the
    UI can flag confidence; it's uniform per plan for the assignee-derived roles, while
    field-based roles override it via ROLE_METHODS (an explicit Designer entry is
    'designer', never an assignee inference)."""
    people: dict[str, dict] = {}
    credits: list[dict] = []
    seen: set[tuple] = set()
    for idn in identities:
        pid = id_map.get(idn["person_id"], idn["person_id"])
        if pid in SUPPRESSED_EDITORS:
            continue  # a departed editor is never credited (and is purged if any row lingers)
        rec = canon_records.get(pid) or {
            "display_name": idn.get("display_name"), "drive_email": idn.get("drive_email")
        }
        people[pid] = {"person_id": pid, "display_name": rec["display_name"],
                       "drive_email": rec["drive_email"]}
        key = (content_id, pid, idn["role"])
        if key in seen:
            continue
        seen.add(key)
        credits.append({"content_id": content_id, "person_id": pid,
                        "role": idn["role"], "method": ROLE_METHODS.get(idn["role"], method)})
    return {"content_id": content_id, "people": list(people.values()), "credits": credits}


# --------------------------------------------------------------------------- #
# Empty-assignee fallback: recover the editor from the asset-delivery comment.
# The ONLY per-ticket network call (one get_task_comments), gated behind the flag,
# and run only for the empty-assignee subset — keeps default runs fast.
# --------------------------------------------------------------------------- #
def asset_provider_person(
    task_id: str, client: "clickup.ClickUpClient"
) -> Optional[dict[str, Optional[str]]]:
    """The real person who delivered the FINAL asset (Drive link or image/video drop) in
    a comment, normalized to a people identity — or None to ABSTAIN.

    Picks the author of the MOST-RECENT asset-delivery comment (the final asset usually
    lands last). Bots/no-email authors are excluded by normalize_person, so they can
    never become an asset provider. No asset-delivery comment by a real person → abstain
    (correctly skips pure-text posts and source-event/container tickets)."""
    comments = client.get_task_comments(task_id)
    drops: list[tuple[int, dict]] = []
    for comment in comments or []:
        person = normalize_person(comment.get("user") or {})
        if not person:
            continue  # bot / no-email author — never an asset provider
        has_drive, has_attachment, _url = clickup.comment_asset_signal(comment)
        if not (has_drive or has_attachment):
            continue
        try:
            date = int(comment.get("date") or 0)
        except (TypeError, ValueError):
            date = 0
        drops.append((date, person))
    if not drops:
        return None
    drops.sort(key=lambda d: d[0], reverse=True)  # most-recent asset drop wins
    return drops[0][1]


def content_id_for(task: dict[str, Any]) -> str:
    """Key on the ticket id alone — taken from the task object, no Drive/comment
    fetch. clickup.py keys the same way whenever no Drive FILE link resolves (the
    common case), so credits and posts converge on `clickup:<task_id>`."""
    return f"clickup:{task.get('id')}"


# --------------------------------------------------------------------------- #
# Writers (idempotent) — only people, credits, and an asset-reference content row
# --------------------------------------------------------------------------- #
def _upsert_person(conn, p: dict, now_iso: str) -> None:
    conn.execute(
        """
        INSERT INTO people (person_id, display_name, drive_email, active, first_seen)
        VALUES (:person_id, :display_name, :drive_email, 1, :first_seen)
        ON CONFLICT(person_id) DO UPDATE SET
          display_name = COALESCE(people.display_name, excluded.display_name),
          drive_email  = COALESCE(people.drive_email,  excluded.drive_email)
        """,
        {**p, "first_seen": now_iso},
    )


def _upsert_credit(conn, credit: dict) -> None:
    conn.execute(
        """
        INSERT INTO credits (content_id, person_id, role, source, attribution_method)
        VALUES (:content_id, :person_id, :role, 'clickup', :method)
        ON CONFLICT(content_id, person_id, role) DO UPDATE SET
          source = excluded.source,
          -- ASSIGNEE ALWAYS WINS: a confirmed assignee credit is never downgraded to a
          -- fallback; a fallback IS upgraded the moment an assignee appears.
          attribution_method = CASE
            WHEN credits.attribution_method = 'assignee'  THEN 'assignee'
            WHEN excluded.attribution_method = 'assignee' THEN 'assignee'
            ELSE excluded.attribution_method
          END
        """,
        credit,
    )


def _upsert_content_ref(conn, c: dict) -> None:
    """Ensure the content row exists so credits FK-resolve, WITHOUT clobbering any
    richer row clickup.py wrote (COALESCE keeps existing values). attribute.py only
    knows the ticket identity — Drive fields are left entirely to clickup.py, so the
    UPDATE clause never touches them."""
    conn.execute(
        """
        INSERT INTO content (content_id, title, pipeline, origin,
            clickup_task_id, clickup_url, permalink_missing)
        VALUES (:content_id, :title, 'main', 'clickup',
            :clickup_task_id, :clickup_url, 1)
        ON CONFLICT(content_id) DO UPDATE SET
          title           = COALESCE(content.title, excluded.title),
          clickup_task_id = COALESCE(content.clickup_task_id, excluded.clickup_task_id),
          clickup_url     = COALESCE(content.clickup_url, excluded.clickup_url)
        """,
        c,
    )


def write_attribution(conn, content_ref: dict, plan: dict, now_iso: str) -> None:
    _upsert_content_ref(conn, content_ref)
    for person in plan["people"]:
        _upsert_person(conn, person, now_iso)
    for credit in plan["credits"]:
        _upsert_credit(conn, credit)


def _supersede_fallback(conn, content_id: str) -> None:
    """When a content earns a real ASSIGNEE credit, drop any prior asset-provider
    fallback credit(s) on it — the guess is replaced by the truth (even if a different
    person). Keeps 'assignee supersedes fallback for that content' true across runs."""
    conn.execute(
        "DELETE FROM credits WHERE content_id = ? AND attribution_method = 'asset_provider_fallback'",
        (content_id,),
    )


def _has_channel_ownership(conn) -> bool:
    """channel_ownership is a later addition — pre-migration DBs (and minimal test
    fixtures) don't have it, and every sweep below must stay runnable on them."""
    return bool(conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='channel_ownership'"
    ).fetchone())


def _has_publer_seats(conn) -> bool:
    """publer_seats (the shared-channel splitter) carries an FK to people, so —
    like channel_ownership — the merge re-point and the suppress purge must clear
    it before deleting a person or the FK blocks the delete. Later addition;
    absent on pre-migration DBs / minimal fixtures."""
    return bool(conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='publer_seats'"
    ).fetchone())


def prune_merged(conn, id_map: dict[str, str]) -> int:
    """Self-heal historical splits: re-point any credits still under a variant id onto
    its canonical id, drop exact-duplicate leftovers, then delete the now-orphaned
    variant person row. Idempotent — a later run finds nothing to move. Returns the
    number of duplicate person rows removed.

    Order matters for the FKs: the canonical person + content rows are written by the
    Phase-2 loop BEFORE this runs, so the re-point never dangles; the variant person is
    deleted only AFTER its last credit has moved away."""
    removed = 0
    for variant, canon in id_map.items():
        if variant == canon:
            continue
        # Move credits that don't already exist under the canonical id...
        conn.execute(
            "UPDATE OR IGNORE credits SET person_id = ? WHERE person_id = ?", (canon, variant)
        )
        # ...then drop any that couldn't move (an exact (content, role) dup already there).
        conn.execute("DELETE FROM credits WHERE person_id = ?", (variant,))
        # Channel ownership follows the person the same way credits do — the ranges are
        # history that must survive the merge, so re-point rather than drop.
        if _has_channel_ownership(conn):
            conn.execute("UPDATE channel_ownership SET person_id = ? WHERE person_id = ?",
                         (canon, variant))
        # A Publer seat mapped to the variant follows to the canonical id too
        # (else its FK blocks the variant person delete below).
        if _has_publer_seats(conn):
            conn.execute("UPDATE OR IGNORE publer_seats SET person_id = ? WHERE person_id = ?",
                         (canon, variant))
        cur = conn.execute(
            "DELETE FROM people WHERE person_id = ? "
            "AND NOT EXISTS (SELECT 1 FROM credits WHERE credits.person_id = ?)",
            (variant, variant),
        )
        removed += cur.rowcount if (cur.rowcount and cur.rowcount > 0) else 0
    return removed


def purge_suppressed(conn) -> tuple[int, int]:
    """Remove every SUPPRESSED_EDITORS person ENTIRELY — their credits first, then the people row —
    so a departed editor appears in no editor list, leaderboard, or historical view and leaves NO
    dangling person_id (credits.person_id is the only FK to people). Idempotent: runs every pass,
    so even a person some path just re-created is swept back out. Returns (credits_deleted,
    people_deleted). The content those credits were on resolves cleanly to unattributed."""
    if not SUPPRESSED_EDITORS:
        return 0, 0
    ids = tuple(sorted(SUPPRESSED_EDITORS))
    marks = ",".join("?" * len(ids))
    c = conn.execute(f"DELETE FROM credits WHERE person_id IN ({marks})", ids)
    credits_deleted = c.rowcount if (c.rowcount and c.rowcount > 0) else 0
    # A departed editor's channel-ownership ranges go with them (same rationale as
    # credits: they must appear in no leaderboard), and the FK would otherwise block
    # the people delete.
    if _has_channel_ownership(conn):
        conn.execute(f"DELETE FROM channel_ownership WHERE person_id IN ({marks})", ids)
    # UNMAP (don't delete) any Publer seat pointing at a suppressed person: the
    # seat still exists in Publer, but its posts must now SURFACE as unmapped
    # rather than credit a purged editor — and the FK would block the delete.
    if _has_publer_seats(conn):
        conn.execute(f"UPDATE publer_seats SET person_id = NULL WHERE person_id IN ({marks})", ids)
    p = conn.execute(f"DELETE FROM people WHERE person_id IN ({marks})", ids)
    people_deleted = p.rowcount if (p.rowcount and p.rowcount > 0) else 0
    return credits_deleted, people_deleted


def apply_identity_aliases(conn) -> int:
    """Merge every IDENTITY_ALIASES variant into its canonical id via the SAME prune_merged mechanism
    the name-bridge uses (re-point credits, drop the variant person). Standalone (no ClickUp) + fully
    idempotent, so it can run on any DB — including a one-shot on the live/hosted DB. Only merges an
    alias whose CANONICAL person actually exists, so a re-point can never fail the credits FK and lose
    rows. Returns the number of variant person rows removed."""
    existing = {r[0] for r in conn.execute("SELECT person_id FROM people")}
    safe = {v: c for v, c in IDENTITY_ALIASES.items() if c in existing and v != c}
    return prune_merged(conn, safe)


# --------------------------------------------------------------------------- #
# Dry-run printing
# --------------------------------------------------------------------------- #
def print_attribution(rec: dict, plan: dict) -> None:
    plats = ", ".join(rec.get("platforms") or []) or "(none)"
    title = rec.get("title") or "(no title)"
    print(f"\n[{plats}] task {rec.get('task_id')} — {title}")
    editors = [c for c in plan["credits"] if c["role"] == "editor"]
    if editors:
        by_id = {p["person_id"]: p for p in plan["people"]}
        for cr in editors:
            p = by_id.get(cr["person_id"], {})
            # Make the confidence path explicit: a confirmed assignee vs a recovered
            # asset-drop fallback.
            via = "asset drop (fallback)" if cr.get("method") == "asset_provider_fallback" else "assignee"
            print(f"  {via:>21} -> editor : {p.get('display_name') or cr['person_id']} "
                  f"<{p.get('drive_email') or '-'}>  [person_id={cr['person_id']}]")
    else:
        raw = [(u.get('username'), u.get('email'), u.get('id')) for u in (rec.get('assignees_raw') or [])]
        reason = f"raw assignees={raw}" if raw else "no assignee on ticket"
        print(f"                assignee -> editor : (none eligible — {reason})")


# --------------------------------------------------------------------------- #
# Run
# --------------------------------------------------------------------------- #
def run(
    limit: Optional[int] = None,
    dry_run: bool = False,
    list_filter: Optional[str] = None,
    client: Optional["clickup.ClickUpClient"] = None,
    tasks: Optional[list[dict]] = None,
    resolve_asset_fallback: bool = False,
) -> int:
    cfg = clickup.load_config()
    if client is None:
        client = clickup.ClickUpClient(cfg["token"])
    now_iso = datetime.now(timezone.utc).isoformat()

    lists = client.list_lists(cfg["folder_id"])
    by_id, by_name = clickup.build_platform_maps(lists)

    platform_filter = None
    if list_filter:
        platform_filter = list_filter.strip().lower()
        if platform_filter not in by_name:
            print(f"No platform list named {list_filter!r}.", file=sys.stderr)
            return 1

    scope_list_ids = [clickup.PARENT_EVENTS_LIST_ID] + list(by_id.keys())
    print(f"{'DRY-RUN: ' if dry_run else ''}attributing editors from ClickUp assignees "
          f"(workspace {cfg['workspace_id']}, Parent Events + {len(by_id)} platform list(s)).")

    # PHASE 1 — ONE streaming pass over the team-task list. Collect a lightweight
    # record per in-scope ticket plus every normalized identity. No DB writes, no
    # per-ticket API calls; the only network is paging the bulk endpoint.
    task_iter = iter(tasks) if tasks is not None else client.iter_team_tasks(
        cfg["workspace_id"], scope_list_ids
    )
    records: list[dict] = []
    all_identities: list[dict] = []
    seen = skipped = no_platform = 0
    for task in task_iter:
        if clickup.should_skip_task(task.get("name")):
            skipped += 1
            continue
        platforms = clickup.task_platforms(task, by_id, by_name, platform_filter)
        if not platforms:
            no_platform += 1
            continue
        if limit is not None and seen >= limit:
            print(f"\nReached --limit {limit}.")
            break
        idents = ticket_identities(task)
        records.append({
            "content_id": content_id_for(task),
            "title": task.get("name"),
            "task_id": str(task.get("id")),
            "clickup_url": task.get("url"),
            "platforms": platforms,
            "identities": idents,
            "assignees_raw": task.get("assignees") or [],
        })
        all_identities.extend(idents)
        seen += 1

    # OPT-IN FALLBACK — for empty-assignee tickets ONLY, recover the likely editor from
    # the asset-delivery comment author. This is the ONE per-ticket network call in the
    # module (one get_task_comments each), gated behind the flag and run only on this
    # minority subset, so default runs stay assignee-only and fast. The recovered person
    # is fed into the identity universe BELOW so it merges with its assignee identity.
    fallback_targets = [r for r in records if not r["identities"]]
    fallback_attempted = len(fallback_targets) if resolve_asset_fallback else 0
    fallback_recovered = 0
    if resolve_asset_fallback and fallback_targets:
        print(f"  resolving asset-provider fallback for {len(fallback_targets)} "
              f"empty-assignee ticket(s) — one comment fetch each…")
        for i, rec in enumerate(fallback_targets, 1):
            try:
                person = asset_provider_person(rec["task_id"], client)
            except Exception as exc:  # noqa: BLE001 — one bad ticket must not kill the pass
                person = None
                print(f"    [warn] comment fetch failed for task {rec['task_id']}: {exc}",
                      file=sys.stderr)
            if person:
                rec["fallback"] = {**person, "role": "editor"}
                all_identities.append(rec["fallback"])
                fallback_recovered += 1
            if i % 100 == 0:
                print(f"    …{i}/{len(fallback_targets)} processed, {fallback_recovered} recovered")

    # Resolve canonical identities across THIS run (assignees + any fallback) + everyone
    # already in the DB, so a split like Julia Fenn (corporate + personal email), or a
    # fallback-Bárbara vs assignee-Bárbara, collapses to one person_id.
    id_map, canon_records = resolve_identities(all_identities + load_existing_people())
    merged_variants = sum(1 for v, c in id_map.items() if v != c)

    # PHASE 2 — write (or print) under the canonical ids, then self-heal old splits.
    conn = None
    if not dry_run:
        db.init_db()
        conn = db.get_connection()

    with_assignee = with_fallback = without_editor = 0
    editor_people: set[str] = set()
    removed = 0
    try:
        for rec in records:
            if rec["identities"]:                      # gold standard — assignee
                plan = resolve_plan(rec["content_id"], rec["identities"],
                                    id_map, canon_records, method="assignee")
                bucket = "assignee"
            elif rec.get("fallback"):                  # recovered asset-drop author
                plan = resolve_plan(rec["content_id"], [rec["fallback"]],
                                    id_map, canon_records, method="asset_provider_fallback")
                bucket = "fallback"
            else:                                      # abstained — content row only
                plan = {"content_id": rec["content_id"], "people": [], "credits": []}
                bucket = "none"

            if dry_run:
                print_attribution(rec, plan)
            else:
                content_ref = {
                    "content_id": rec["content_id"],
                    "title": rec["title"],
                    "clickup_task_id": rec["task_id"],
                    "clickup_url": rec["clickup_url"],
                }
                write_attribution(conn, content_ref, plan, now_iso)
                if bucket == "assignee" and any(c["role"] == "editor" for c in plan["credits"]):
                    # An assignee supersedes any prior fallback credit on this content.
                    # Gated on a REAL editor credit in the plan: a designer-ONLY ticket
                    # (Designer set, no assignee) must not delete a prior fallback editor
                    # without replacing it.
                    _supersede_fallback(conn, rec["content_id"])

            if bucket == "assignee":
                with_assignee += 1
            elif bucket == "fallback":
                with_fallback += 1
            else:
                without_editor += 1
            editor_people.update(c["person_id"] for c in plan["credits"] if c["role"] == "editor")
        if conn is not None:
            removed = prune_merged(conn, id_map)
            purged_credits, purged_people = purge_suppressed(conn)  # remove departed editors, durably
            conn.commit()
    finally:
        if conn is not None:
            conn.close()

    verb = "would write" if dry_run else "wrote"
    print("\n" + "=" * 64)
    print(f"SUMMARY ({'dry-run' if dry_run else 'write'})")
    print(f"  tickets attributed (platform-scoped) : {seen}")
    print(f"  with an editor (assignee)            : {with_assignee}")
    if resolve_asset_fallback:
        rate = (100.0 * fallback_recovered / fallback_attempted) if fallback_attempted else 0.0
        print(f"  recovered via asset-drop fallback    : {with_fallback}  "
              f"({fallback_recovered}/{fallback_attempted} empty-assignee = {rate:.0f}%)")
    print(f"  still unattributed                   : {without_editor}")
    print(f"  distinct editors {verb:<11}        : {len(editor_people)}")
    print(f"  duplicate ids merged (name bridge)   : {merged_variants}")
    if not dry_run:
        print(f"  duplicate person rows pruned         : {removed}")
        print(f"  suppressed editors purged            : {purged_people} "
              f"person(s), {purged_credits} credit(s)")
    print(f"  skipped (TESTING/DO NOT USE)         : {skipped}")
    print(f"  no platform location (ignored)       : {no_platform}")
    print("=" * 64)
    return 0


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Attribute ClickUp ticket assignees as editors in attribution.db (read-only against ClickUp)."
    )
    parser.add_argument("--limit", type=int, default=None, help="Max tickets to process.")
    parser.add_argument("--dry-run", action="store_true", help="Print title + assignee->editor; write nothing.")
    parser.add_argument("--list", dest="list_filter", default=None, help="Restrict to one platform list (e.g. instagram).")
    parser.add_argument(
        "--resolve-asset-fallback", action="store_true",
        help="For empty-assignee tickets, recover the editor from the asset-delivery "
             "comment author (one comment fetch per such ticket — opt-in for performance).",
    )
    parser.add_argument(
        "--merge-aliases", action="store_true",
        help="Apply IDENTITY_ALIASES (e.g. LarryAlt->Larry) to the DB and exit — a standalone,"
             " idempotent one-shot that needs NO ClickUp access. Use to fold a known duplicate on"
             " the live/hosted DB immediately (a full run also applies them).",
    )
    args = parser.parse_args(argv)

    if args.merge_aliases:
        db.init_db()
        conn = db.get_connection()
        try:
            before = conn.execute("SELECT COUNT(*) FROM people").fetchone()[0]
            removed = apply_identity_aliases(conn)
            conn.commit()
            print(f"[attribute] identity aliases applied: {removed} duplicate person row(s) merged "
                  f"(people {before} -> {before - removed}). Aliases: {IDENTITY_ALIASES}")
        finally:
            conn.close()
        return 0

    try:
        return run(limit=args.limit, dry_run=args.dry_run, list_filter=args.list_filter,
                   resolve_asset_fallback=args.resolve_asset_fallback)
    except clickup.ConfigError as exc:
        print(f"[attribute] {exc}", file=sys.stderr)
        return 2
    except requests.HTTPError as exc:
        print(f"[attribute] ClickUp API error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

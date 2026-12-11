"""Editor-credit resolution — ONE precedence, shared by every surface.

A ticket's editor is resolved in strict precedence:

    assignee  ->  Ideator  ->  asset-drop fallback  ->  Drive file owner  ->  None

The first three are credit-table tiers (role/attribution_method written by the
ingest + the create-time write-through mirror). The fourth is a DISPLAY-ONLY
last resort: it infers the editor from who owns the Drive asset file, gated by
DRIVE_ALLOWED_ROOTS, and is NEVER written back to ClickUp as an assignee. The
fifth is a true blank — every prior tier was genuinely empty.

Why a shared module: the Review Queue, the post-detail panel, and the editor
profiles must agree on who made a piece. The bug this fixes (tickets 86e14apt6 /
86e1jzngn rendering "No editor credited" despite a real assignee) was a Review
Queue lookup that read only the orphan's OWN content row — but an orphan is the
Drive-asset content row, whose editor credit lives on the sibling `clickup:<id>`
row sharing its clickup_task_id. Callers pass the FULL set of content ids that
share the ticket (the orphan + its task-id siblings); this resolver buckets
their credits by tier and returns the highest non-empty one with provenance.

Split by side effect, on purpose:
  * resolve_editor_credit(conn, content_ids) is DB-ONLY and never raises — safe
    to call per-orphan when building a list.
  * drive_owner_credit(meta) builds the Drive-owner tier from an ALREADY-fetched
    ingest.drive.resolve_file_meta() result, so the network call (and its
    allowlist walk) stays OUT of any held DB connection and fires only when the
    credit tiers came back empty (rare — most tickets carry an assignee).
"""
from __future__ import annotations

from typing import Optional, Sequence

# Tier metadata: the provenance label + tooltip render IDENTICALLY everywhere
# because the copy lives here, not in each surface's JSX.
_TIER_LABEL = {
    "assignee": "via assignee",
    "ideator": "via Ideator",
    "asset_drop": "via asset drop",
    "publer_seat": "scheduled it",
    "automated": "automated",
    "drive_owner": "via Drive file owner",
}
_TIER_TOOLTIP = {
    "assignee": "Credited from the ClickUp ticket's assignee field.",
    "ideator": "Credited from the ClickUp ticket's Ideator field.",
    "asset_drop": ("Credited because they dropped the asset on the ticket — "
                   "no assignee or Ideator was set."),
    "publer_seat": ("Credited as the person who scheduled this post (its Publer "
                    "seat, per-post) — the shared-channel splitter, not a per-ticket "
                    "assignment."),
    "automated": ("Credited by an automated account-level rule (a non-human entity, "
                  "or a rule-derived owner) — not a per-ticket human assignment."),
    "drive_owner": ("Inferred from who owns the asset file — not a confirmed "
                    "editor assignment. Set an assignee or Ideator on the ticket "
                    "to credit precisely."),
}

# Each tier: (key, predicate over a lowered-role / method credit row). Strict
# order — the FIRST tier with any matching person wins; lower tiers never show.
_CREDIT_TIERS = (
    ("assignee", lambda role, method: role == "editor" and method == "assignee"),
    ("ideator", lambda role, method: role == "ideator"),
    ("asset_drop",
     lambda role, method: role == "editor" and method == "asset_provider_fallback"),
    # Per-post scheduling seat (the shared-channel splitter, ingest/publer.py):
    # a 99.6%-resolution PER-POST signal — it outranks the account-level
    # automated tier below, but any real ClickUp assignment above still wins.
    ("publer_seat",
     lambda role, method: role == "editor" and method == "publer_seat"),
    # LAST on purpose: a real human assignment (assignee/Ideator/asset-drop) always
    # outranks an automated account-level rule. Without this tier, a post credited
    # only by ingest/auto_credit.py (Larry/Perplexity, or Marco's FV-Arabic) would
    # render "Unattributed" on the post-detail / Review-Queue surfaces.
    ("automated",
     lambda role, method: role == "editor" and method == "automated_rule"),
)


# Tiers whose evidence is WEAKER than a confirmed per-ticket human assignment. A surface
# that names a person from one of these must say so — the name alone would read as
# confirmed. assignee/ideator are confirmed assignments; the rest are inferences or
# non-human rules. Kept here (not in each surface) so "weaker" has one definition.
WEAKER_TIERS: frozenset = frozenset({"asset_drop", "publer_seat", "automated", "drive_owner"})

# The label for a credit whose tier does NOT resolve — an unrecognised role/method pair.
# Distinct from every tier label on purpose: claiming "via asset drop" for a row we could
# not classify would be a false SPECIFIC claim, and treating it as confirmed is the
# fail-open shape this whole finding is about. Same words as the UI's unverified badge.
UNVERIFIED_LABEL = "provenance unverified"


def tier_for(role: Optional[str], method: Optional[str]) -> Optional[str]:
    """The provenance tier of ONE credit row — the same predicates resolve_editor_credit
    ranks with, exposed for surfaces that already have the row and only need its class.
    Returns None when no tier matches (an unknown role/method combination)."""
    r = (role or "").lower()
    for via, pred in _CREDIT_TIERS:
        if pred(r, method):
            return via
    return None


def tier_rank(via: Optional[str]) -> int:
    """Strength order of a tier — LOWER is stronger, matching _CREDIT_TIERS' own precedence
    ("the FIRST tier with any matching person wins; lower tiers never show"). An unresolved
    tier ranks worst, so it can never displace a real one.

    Surfaces that hold several credit rows for ONE person (the deck bridge joins a ticket's
    sibling content rows, so an assignee credit on `clickup:<id>` and a fallback credit on
    its Drive-asset sibling both come back) must rank them, not take whichever the database
    happened to return first — that made the rendered provenance depend on row order.
    """
    for i, (key, _pred) in enumerate(_CREDIT_TIERS):
        if key == via:
            return i
    return len(_CREDIT_TIERS)


def tier_label(via: Optional[str]) -> Optional[str]:
    """The house label for a tier ("via asset drop"). ONE vocabulary across every surface —
    the deck, the post-detail panel and the Review Queue must not invent their own words
    for the same evidence class."""
    return _TIER_LABEL.get(via or "")


def _person(person_id: Optional[str], display_name: Optional[str],
            drive_email: Optional[str]) -> dict:
    return {
        "person_id": person_id,
        "display_name": display_name or person_id,
        "drive_email": drive_email,
    }


def _credit(via: str, people: list) -> dict:
    return {
        "via": via,
        "label": _TIER_LABEL[via],
        "tooltip": _TIER_TOOLTIP[via],
        "people": people,
        "names": [p["display_name"] for p in people],
    }


def resolve_editor_credit(conn, content_ids: Sequence[str]) -> Optional[dict]:
    """The credit-table tiers (assignee -> Ideator -> asset-drop) over ALL the
    given content rows, highest non-empty tier wins. DB-only; returns None when
    no credit tier matches (the caller may then try the Drive-owner tier).

    `content_ids` should be every content row sharing the ticket — the orphan
    plus its clickup_task_id siblings — so a credit on the `clickup:<id>` row is
    found even when the orphan is the credit-less Drive-asset row.
    """
    ids = [c for c in dict.fromkeys(content_ids) if c]  # de-dup, keep order, drop falsy
    if not ids:
        return None
    marks = ",".join("?" * len(ids))
    rows = conn.execute(
        f"""SELECT LOWER(cr.role) AS role, cr.attribution_method AS method,
                   cr.person_id, pe.display_name, pe.drive_email
            FROM credits cr
            LEFT JOIN people pe ON pe.person_id = cr.person_id
            WHERE cr.content_id IN ({marks})""",
        ids,
    ).fetchall()
    if not rows:
        return None
    for via, pred in _CREDIT_TIERS:
        seen: set = set()
        people: list = []
        for r in rows:
            if not pred(r["role"], r["method"]):
                continue
            pid = r["person_id"]
            if pid in seen:
                continue
            seen.add(pid)
            people.append(_person(pid, r["display_name"], r["drive_email"]))
        if people:
            people.sort(key=lambda p: (p["display_name"] or "").lower())
            return _credit(via, people)
    return None


def drive_owner_credit(meta: Optional[dict]) -> Optional[dict]:
    """Build the Drive-owner tier from an ingest.drive.resolve_file_meta() result.

    Returns None unless the meta carries a resolved owner — which it only does
    for a configured, in-allowlist, readable file (resolve_file_meta blanks the
    owner for out-of-DRIVE_ALLOWED_ROOTS / missing / unconfigured files). So an
    out-of-allowlist file falls through to None (genuinely uncredited), never a
    credited owner. Display-only: this is NOT written back to ClickUp.
    """
    if not meta:
        return None
    owner_email = meta.get("owner_email")
    owner_name = meta.get("owner_name")
    if not owner_email and not owner_name:
        return None
    name = owner_name or owner_email.split("@")[0]
    # No person_id — a Drive owner is an inference, not a credits/people row, so
    # it never deep-links to a profile (there isn't one).
    return _credit("drive_owner", [_person(None, name, owner_email)])


def sibling_content_ids(conn, content_ids: Sequence[str]) -> list:
    """Expand a set of content ids to include every row sharing any of their
    clickup_task_ids — the task-id bridge between an orphan's Drive-asset row
    and its credit-bearing `clickup:<id>` row. Returns the union (de-duped)."""
    ids = [c for c in dict.fromkeys(content_ids) if c]
    if not ids:
        return []
    marks = ",".join("?" * len(ids))
    task_ids = [
        r["clickup_task_id"]
        for r in conn.execute(
            f"SELECT DISTINCT clickup_task_id FROM content "
            f"WHERE content_id IN ({marks}) AND clickup_task_id IS NOT NULL",
            ids,
        )
    ]
    out = list(ids)
    if task_ids:
        tmarks = ",".join("?" * len(task_ids))
        for r in conn.execute(
            f"SELECT content_id FROM content WHERE clickup_task_id IN ({tmarks})",
            task_ids,
        ):
            if r["content_id"] not in out:
                out.append(r["content_id"])
    return out

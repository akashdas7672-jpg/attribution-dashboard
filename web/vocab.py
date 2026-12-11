"""One vocabulary for ticket status. Leaf module — stdlib only, no app imports.

WHY THIS EXISTS
---------------
"Is this ticket done?" currently has THREE answers in this codebase, and they
disagree:

    ingest/title_candidates.py   LOWER(COALESCE(clickup_status,'')) IN ('complete','ready to post')
    web/api.py:902, 912, 923     clickup_status = 'complete'            <- case-SENSITIVE
    web/diag_unlinked.py:62      ("complete", "completed")              <- alias-tolerant

and nothing normalizes on the way in: `ingest/clickup.py:_clickup_status` returns
ClickUp's raw status string verbatim. So a ticket stored as `Complete` is inside
the matcher's scope, outside the dashboard's count, and inside the unlinked
diagnostic's — three surfaces, three numbers, one ticket. That is the same shape
as the 1,099-vs-245 confusion the Editors view already produced: not a bug in any
one query, a disagreement between them.

This module is the single definition. Every consumer imports it; nobody restates
it. It is deliberately a leaf (no `web.api`, no `db`) so ingest, web and the
diagnostics can all import it without a cycle — the same reason `web/handles.py`
exists.

NORMALIZE ON WRITE, TOLERATE ON READ. `normalize_status()` runs at ingest so new
rows land canonical; `status_sql()` expands aliases so rows already stored with an
old spelling still match. Neither alone is sufficient — the first does nothing for
history, the second silently accumulates variants forever.

SCOPES ARE NAMED, NOT INLINE. A query that says `IN ('complete','ready to post')`
does not say WHICH POPULATION it means, so the next reader cannot tell whether
`ready to post` is deliberate or inherited. The SCOPE_* tuples below carry that
intent in their name.
"""
from __future__ import annotations

from typing import Iterable, Optional

# ─────────────────────────────────────────────────────────────────────────────
# The canonical statuses. Lowercase is canonical because every existing
# comparison, mapping and ordering in the codebase already assumes it
# (ingest/clickup.py CLICKUP_STATUS_STATE, PIPELINE_STATUS_ORDER, api.py:1356).
# ─────────────────────────────────────────────────────────────────────────────
STATUS_STANDBY = "standby"
STATUS_IN_PROGRESS = "in progress"
STATUS_READY_TO_POST = "ready to post"
STATUS_COMPLETE = "complete"

CANONICAL_STATUSES: tuple[str, ...] = (
    STATUS_STANDBY, STATUS_IN_PROGRESS, STATUS_READY_TO_POST, STATUS_COMPLETE,
)

# Spellings observed or defended against in the wild -> canonical form.
# `completed` earns its place because web/diag_unlinked.py:62 already hedges on
# it; whether such rows exist is unmeasured, and an alias that matches nothing
# costs nothing while an absent alias silently drops a whole population.
STATUS_ALIASES: dict[str, str] = {
    "completed": STATUS_COMPLETE,
    "readytopost": STATUS_READY_TO_POST,
    "ready-to-post": STATUS_READY_TO_POST,
    "inprogress": STATUS_IN_PROGRESS,
    "in-progress": STATUS_IN_PROGRESS,
}


def normalize_status(raw: Optional[str]) -> Optional[str]:
    """ClickUp's raw status string -> canonical form. None stays None.

    Lowercases, trims, collapses internal whitespace, then applies the alias
    map. An UNRECOGNISED status is returned normalised but NOT invented into a
    canonical one — a workflow status we have never seen is a fact to surface,
    not a value to guess at.
    """
    if raw is None:
        return None
    s = " ".join(str(raw).strip().lower().split())
    if not s:
        return None
    return STATUS_ALIASES.get(s, s)


def aliases_of(status: str) -> tuple[str, ...]:
    """Every stored spelling that should match this canonical status, itself
    included. Used to build a read predicate that covers history."""
    canon = normalize_status(status) or ""
    out = {canon}
    out.update(k for k, v in STATUS_ALIASES.items() if v == canon)
    return tuple(sorted(out))


def status_sql(column: str = "clickup_status",
               statuses: Iterable[str] = (STATUS_COMPLETE,)) -> str:
    """A case- and alias-insensitive SQL predicate for a status set.

    The column is normalised IN THE QUERY (`LOWER(TRIM(COALESCE(...)))`) rather
    than trusting the stored value, because history predates normalize_status()
    and a case-sensitive `= 'complete'` is exactly the defect this module exists
    to remove.

    Returns a bare boolean expression — callers compose it into their own WHERE.
    """
    wanted: set[str] = set()
    for s in statuses:
        wanted.update(aliases_of(s))
    if not wanted:
        return "0"
    lits = ", ".join("'" + v.replace("'", "''") + "'" for v in sorted(wanted))
    return f"LOWER(TRIM(COALESCE({column}, ''))) IN ({lits})"


def matches_status(raw: Optional[str], statuses: Iterable[str]) -> bool:
    """Python twin of status_sql — identical semantics for code paths holding
    the value rather than querying it."""
    canon = normalize_status(raw)
    return canon is not None and canon in {normalize_status(s) for s in statuses}


# ─────────────────────────────────────────────────────────────────────────────
# NAMED SCOPES. Each says which population it means, so a query never has to be
# reverse-engineered from a literal tuple.
# ─────────────────────────────────────────────────────────────────────────────

# The work is finished and the post is out there. The only status that carries a
# Live Link: measured 2026-08-20, all 60 ticket-borne Live Links sit at
# `complete`, none at `ready to post` (web/diag_unlinked.py).
PUBLISHED_STATUSES: tuple[str, ...] = (STATUS_COMPLETE,)

# Statuses at which a finished creative asset should already exist in Drive.
# Mirrors what api.ASSET_EXPECTED_STATUSES and diag_unlinked both meant.
ASSET_EXPECTED_STATUSES: tuple[str, ...] = (STATUS_READY_TO_POST, STATUS_COMPLETE)

# ── Matcher scopes ───────────────────────────────────────────────────────────
# PHASE 1 of the live-link suggestion pilot. `complete` ONLY.
#
# A `complete` ticket ASSERTS the post went live, so matching it confirms
# something known to have happened and the only open question is WHICH post. A
# `ready to post` ticket asserts the opposite, and the wrong-answer rate there is
# structurally higher: approved-but-unposted drafts routinely share hooks and
# captions with content that DID ship (recuts, re-runs, series entries), and
# caption containment — the scorer's base signal — cannot separate those. Worse,
# affirming an RTP ticket flips its STATUS, which moves that editor's throughput
# numbers, so a false positive there corrupts the very per-Editor figures the
# pilot is meant to make trustworthy.
SCOPE_PILOT: tuple[str, ...] = (STATUS_COMPLETE,)

# PHASE 2, and the scope the EXISTING nightly text cascade already runs at.
# Named so that inheriting it is a visible decision rather than a default nobody
# re-examined. Do not point the suggestion writer at this without its own
# threshold and its own backtest.
SCOPE_ASSET_EXPECTED: tuple[str, ...] = ASSET_EXPECTED_STATUSES

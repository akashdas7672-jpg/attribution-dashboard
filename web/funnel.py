"""The canonical attribution funnel — ONE population, ONE state per ticket.

WHY THIS EXISTS
---------------
The Review Queue showed four rows of numbers from two engines and none of them
reconciled. On one screen, 2026-09-29:

    3235 cases · 57 matches to review
    Matches 57 | Suggested 60 | Matched 545 | No match 2624 | Dismissed 9
    403 tickets with a proposal · 60 suggested · 343 for review
    Pending 403 | Affirmed 0 | Rejected 0

Four different denominators. `3235` is the text cascade's case table, which is
stale the moment a ticket is linked elsewhere. `403` is the A.I.R. suggestion
table. `57` and `60` are two engines' verdicts on overlapping tickets — of the
60, fifty-six are tickets the cascade ABSTAINED on, and of the 57, forty-four
are `ready to post` tickets A.I.R. never scores. Clicking a tab labelled
"Suggested · 60" landed the reviewer on a panel whose own filter said
"Pending · 403".

None of those numbers was wrong. They were answers to four different questions,
presented as if they were one.

THE MODEL
---------
One population: ClickUp tickets on the main pipeline, at a status where a
finished asset should exist, that do not yet have a post. Every such ticket is
in EXACTLY ONE stage, and the stages are derived in a single pass so they sum
to the population by construction — `_assert_reconciles` raises if they ever
do not. A number that cannot drift is worth more than a number that is merely
correct today.

Stage is decided by the BEST-RANKED evidence, never by merging two scores.
This is DATA-STANDARDS rule 3 ("metric sources are RANKED, never MAX'd")
applied to verdicts:

    1. A.I.R.'s served matcher    — the one calibrated confidence (p_approve)
    2. the legacy text cascade    — TRANSITIONAL, fallback only

A.I.R. wins wherever it has an opinion. The cascade is consulted only for
tickets A.I.R. has not scored, which today means `ready to post` (A.I.R.'s
pilot scope is `complete` only). When the cascade is retired — the operator's
decision, 2026-09-29, gated on extending A.I.R. to `ready to post` behind its
own threshold and backtest — the `text_only` stage empties and the branch is
deleted. No other code and no UI changes: that is the point of ranking rather
than merging.

WHAT IS DELIBERATELY NOT A STAGE
--------------------------------
`confirmed` / `dismissed` / `rejected` are DECISIONS ALREADY MADE, reported
separately under `decided`. The old UI put "Matched · 545" beside
"Matches · 57" as though a lifetime total and a pending worklist were siblings
of the same kind. They are not: one is a backlog to work, the other is history.
Mixing them is what made "57 matches to review" and "3235 cases" look like they
should relate.
"""
from __future__ import annotations

from typing import Callable

from fastapi import FastAPI, HTTPException

from web import vocab
from ingest import predicates as _TC

# The population. A ticket is IN the funnel when all of these hold:
#   - it is a real ClickUp ticket on the main pipeline (not a Drive-derived row:
#     174,946 content rows carry no status at all and are not tickets)
#   - its status says a finished asset should exist (vocab.SCOPE_ASSET_EXPECTED
#     = ready to post + complete)
#   - nothing is linked to it yet
# Matching the matcher's own predicate (ingest.title_candidates) exactly, so the
# funnel counts the same rows the passes actually operate on.
_SCOPE = (
    "ct.origin = 'clickup' AND ct.pipeline = 'main' "
    "AND " + vocab.status_sql("ct.clickup_status", vocab.SCOPE_ASSET_EXPECTED)
)
# ONE definition, shared with the matcher (ingest.title_candidates). The UI
# disagreeing with the matcher about what "unlinked" means is the drift that
# matters most: this renders the population the operator SEES.
_UNLINKED = _TC.unlinked_sql("ct")
# The funnel the OPERATOR sees must agree with the matcher about what is
# visible and what A.I.R.'s bands are called (ingest.predicates).
_VISIBLE = _TC.visible_sql("s")

# The legacy cascade's branch. Built separately because the table is NOT part of
# db/schema.sql — the cascade script creates it — so it is absent on a fresh
# deployment, and will be absent again once the cascade is retired and dropped.
# Referencing a missing table unconditionally would 500 the whole funnel at both
# ends of that lifecycle. Deleting the cascade should cost this constant and
# nothing else.
_TEXT_ONLY_BRANCH = """
    WHEN EXISTS (SELECT 1 FROM match_proposals m
                  WHERE m.orphan_content_id = ct.content_id
                    AND m.decision = 'match' AND m.accepted_at IS NULL) THEN 'text_only'
"""


def _classify_sql(has_cascade: bool) -> str:
    """One row per open ticket with its stage. The CASE is the ONLY place a stage
    is decided — A.I.R. first, the cascade only where A.I.R. is silent."""
    return f"""
SELECT
  ct.content_id AS content_id,
  LOWER(TRIM(COALESCE(ct.clickup_status, ''))) AS status,
  CASE
    WHEN EXISTS (SELECT 1 FROM link_suggestions s
                  WHERE s.content_id = ct.content_id
                    AND {_VISIBLE} AND s.band = '{_TC.BAND_SUGGESTED}') THEN 'ready'
    WHEN EXISTS (SELECT 1 FROM link_suggestions s
                  WHERE s.content_id = ct.content_id
                    AND {_VISIBLE} AND s.band = '{_TC.BAND_REVIEW}')    THEN 'look'
    {_TEXT_ONLY_BRANCH if has_cascade else ""}
    WHEN COALESCE(ct.title_hook, '') = ''                               THEN 'unscorable'
    ELSE 'none'
  END AS stage
FROM content ct
WHERE {_SCOPE} AND {_UNLINKED}
"""


def _table_exists(conn, name: str) -> bool:
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (name,)
    ).fetchone() is not None

STAGES = ("ready", "look", "text_only", "unscorable", "none")

STAGE_MEANING = {
    "ready": "A.I.R. scored a candidate at or above its bar — confirm or reject it",
    "look": "A.I.R. found shared evidence but nothing cleared the bar — a human decides",
    "text_only": "no A.I.R. score; the legacy text cascade proposed a match (being retired)",
    "unscorable": "no title hook, so the matcher's base text signal has nothing to read",
    "none": "scorable, but no candidate has been admitted yet",
}


def _assert_reconciles(total: int, by_stage: dict) -> None:
    """The invariant the old UI lacked. Stages are derived in one pass from one
    population, so they MUST sum to it; if they ever do not, something added a
    stage without adding it here and the numbers have started drifting again.
    Fail loudly rather than serve four numbers that disagree."""
    s = sum(by_stage.get(k, 0) for k in STAGES)
    if s != total:
        raise AssertionError(
            f"funnel does not reconcile: stages sum to {s}, population is {total}. "
            f"by_stage={by_stage}"
        )


def attach(app: FastAPI, db_conn: Callable) -> None:

    @app.get("/api/review/funnel")
    def review_funnel(stage: str = "") -> dict:
        """The one set of numbers the Review Queue header and its filters read.

        Every count here comes from the same classification pass over the same
        population, so they reconcile by construction rather than by agreement
        between four independently-written queries.
        """
        want = (stage or "").strip()
        if want and want not in STAGES:
            raise HTTPException(status_code=422,
                                detail=f"stage must be one of {', '.join(STAGES)}")
        by_stage: dict[str, int] = {}
        by_status: dict[str, dict] = {}
        members: list[str] = []
        with db_conn() as conn:
            has_cascade = _table_exists(conn, "match_proposals")
            for r in conn.execute(_classify_sql(has_cascade)).fetchall():
                st, stg = r["status"], r["stage"]
                by_stage[stg] = by_stage.get(stg, 0) + 1
                slot = by_status.setdefault(st, {k: 0 for k in STAGES})
                slot[stg] += 1
                # Membership for ONE stage, so a rendered list can be filtered to
                # exactly the tickets its chip counted. Without this the chip says
                # 48 and the list shows 57 — the same class of mismatch this
                # module exists to remove, just moved one level down.
                if want and stg == want:
                    members.append(r["content_id"])

            # Decisions already made. Counted separately and labelled as history,
            # never as a stage of the open backlog.
            confirmed = conn.execute(
                "SELECT COUNT(DISTINCT orphan_content_id) n FROM match_proposals "
                "WHERE accepted_at IS NOT NULL").fetchone()["n"] if has_cascade else 0
            affirmed = conn.execute(
                "SELECT COUNT(DISTINCT content_id) n FROM link_suggestions "
                "WHERE status = 'affirmed'").fetchone()["n"]
            rejected = conn.execute(
                "SELECT COUNT(DISTINCT content_id) n FROM link_suggestions "
                "WHERE status = 'rejected'").fetchone()["n"]
            # Resolved: in scope and already carrying a post. The funnel's own
            # denominator context — what fraction of the work is done.
            resolved = conn.execute(
                f"SELECT COUNT(*) n FROM content ct WHERE {_SCOPE} AND NOT ({_UNLINKED})"
            ).fetchone()["n"]

        total = sum(by_stage.values())
        _assert_reconciles(total, by_stage)

        return {
            "scope": {
                "statuses": list(vocab.SCOPE_ASSET_EXPECTED),
                "description": ("ClickUp tickets on the main pipeline at a status where a "
                                "finished asset should exist"),
            },
            # The open backlog. These five sum to `open_total`, always.
            "open_total": total,
            "by_stage": {k: by_stage.get(k, 0) for k in STAGES},
            "stage_meaning": STAGE_MEANING,
            "by_status": by_status,
            # Already resolved / already decided — history, not a worklist.
            "resolved": resolved,
            "decided": {"confirmed": confirmed, "affirmed": affirmed, "rejected": rejected},
            # Which engine owns which stage, so the UI never has to guess.
            # Present only when ?stage= was asked for; len() always equals
            # by_stage[stage].
            "stage": want or None,
            "stage_ids": members if want else None,
            "engines": {
                "ready": "air", "look": "air",
                "text_only": "text_cascade (transitional — being retired)",
            },
        }

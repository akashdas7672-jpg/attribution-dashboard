"""Live-link suggestions: read the matcher's proposals, affirm one, reject one.

`matcher/suggest_links` fills `link_suggestions` with A.I.R.-scored ticket->post
pairs (`status='pending'`). Until 2026-09-23 nothing read that table and nothing
could act on it (docs/LIVE-LINK-MATCHER-2026-08-24.md §6). This module is the
read + write surface the Review Queue's "Suggested" tab renders.

THE WRITE PATH IS THE EXISTING ONE. An affirm goes through exactly what
/api/review/accept goes through — `require_writes`, `clickup_write.set_live_link`,
`verify_live_link` (read it back), `writethrough.record_accepted_link` (mirror the
posts row + link-state flip) — and the claimed-post guard is the SAME function
(`review.claimed_by_other_ticket`), extracted rather than copied. 545 human accepts
have gone through that path; this adds a second entrance, not a second path.

ONE POST, ONE TICKET. `uq_link_suggestions_affirmed_post` (db/schema.sql) refuses a
second affirm of the same post at the database, whatever the UI showed. The plan
reports the collision as an error BEFORE the ClickUp write so a reviewer sees it
as a message, not as a 500 after the external write already happened.

ONE TICKET, MANY LIVE POSTS (operator, 2026-09-24). A cross-posted creative has a
live post per platform, and a ticket links to ALL of them. The ClickUp Live Link
field holds one URL, so the FIRST affirm on a ticket writes it (and reads it back);
every later affirm on that ticket records the additional live post in Pulse only
(the posts row per platform, which is what per-creator reach is computed from) and
never overwrites the field. Affirming one candidate therefore does NOT retire the
ticket's other pending candidates — they stay for the reviewer to affirm or reject.

REJECT IS TRIAGE, NOT ATTRIBUTION. It flips the row to `rejected` in our own
SQLite, never touches ClickUp, and is not gated by WRITE_ENABLED — same policy as
/api/review/dismiss. Stamped with WHO, because the rejections are the labels a
later calibration of ticket->post pairs will read.
"""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from typing import Any, Callable, Optional

from fastapi import FastAPI, HTTPException, Request
from pydantic import BaseModel

import sys

from db import db
from ingest import predicates as _P
from ingest.predicates import eff_platform_sql

# The tiers a reviewer's PENDING queue is built from. `considered` rows are
# reachable per ticket (the detail endpoint) but do not open a queue entry.
_CLAIM_BANDS = _P.BANDS_DEFAULT_QUEUE

# "HIGH CONFIDENCE" on the subheader means the MEASURED rate is at least this.
# It is a reporting cut on an already-calibrated number, NOT a second scoring
# threshold — p_approve still ranks and A.I.R.'s bands still scope the queue.
HIGH_CONFIDENCE = 0.80
from web import vocab
from web.review import _candidate_platform, _month_label, claimed_by_other_ticket


class SuggestionInputs(BaseModel):
    suggestion_id: str


class RejectInputs(BaseModel):
    suggestion_id: str
    note: Optional[str] = None


class BulkInputs(BaseModel):
    # NO DEFAULT. The threshold is the whole decision — a default would make the
    # riskiest input the one nobody typed.
    threshold: float
    limit: int = 25
    # The token /bulk/preview handed back. It encodes the count AND the threshold,
    # so a token from an 0.80 preview cannot fire an 0.50 run, and a token goes
    # stale the moment the selection changes underneath it.
    confirm: Optional[str] = None


# Bulk apply writes the ClickUp Live Link for many tickets in one call. Two
# constants bound the blast radius, and neither is settable from the request.
BULK_MAX = 100              # hard cap per call, whatever `limit` asks for
BULK_MIN_THRESHOLD = 0.50   # below a coin flip there is no defensible bulk write
BULK_STOP_AFTER = 3         # consecutive failures => ClickUp is unhappy, stop


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _breakdown(raw) -> dict:
    if not raw:
        return {}
    try:
        v = json.loads(raw) if isinstance(raw, str) else raw
    except (ValueError, TypeError):
        return {}
    return v if isinstance(v, dict) else {}


# NULLIF so an unmatched label reaches the UI as absence, not as an empty chip.
_TICKET_PLATFORM = f"NULLIF({eff_platform_sql('c')}, '')"

# 🔴 ticket_platform IS THE CANONICAL RULE, NOT THE RAW COLUMN. This read
# `c.platform`, which is populated on 16.1% of pending candidate rows while the
# post side is at 100% — so the compare pane showed the post's platform and left
# the ticket's blank on 1,775 of 2,116 rows, and the reviewer could not check the
# one field most likely to disqualify a pair. eff_platform_sql (ingest/predicates,
# the module the matcher itself scopes on) takes the first VALID label of
# (platform, title_platform) and reaches 100%. Measured 2026-10-04: +1,775 rows
# gain a label, 0 disagree with what was shown before, 0 non-platform labels.
# The matcher already scoped on this rule; only the UI was still reading the raw
# column, which is the drift this removes.
_ROW_SQL = f"""
    SELECT s.suggestion_id, s.content_id, s.post_id, s.permalink, s.score, s.band,
           s.breakdown, s.contested, s.ambiguous, s.runner_up_score,
           s.rank, s.status, s.proposed_at, s.generated_by, s.decided_by, s.decided_at,
           s.decided_note,
           c.title AS ticket_title, c.title_hook, c.clickup_url, c.clickup_task_id,
           c.date_done, {_TICKET_PLATFORM} AS ticket_platform, c.title_format,
           (CASE WHEN COALESCE(c.source_drive_url,'') <> '' THEN 1 ELSE 0 END)
               AS ticket_has_asset,
           c.clickup_status
    FROM link_suggestions s
    LEFT JOIN content c ON c.content_id = s.content_id
"""

# 🔴 TWO JOINS DELETED 2026-10-04 — THEY COULD NOT MATCH, EVER. _ROW_SQL carried
# `LEFT JOIN posts sp ON sp.post_id = s.post_id` plus a second
# `LEFT JOIN content pc ON pc.content_id = sp.content_id`, and _candidate read six
# columns through them as fallbacks (`ap.get(k) or r["post_<k>"]`).
#
# The two id spaces are DISJOINT BY CONSTRUCTION:
#     link_suggestions.post_id   air:YT:eH58CqMeLDI        (A.I.R. corpus id)
#     posts.post_id              clickup:86e182ge5:ig:...  (Pulse local id)
# An `air:`-prefixed id can never equal a `clickup:`-prefixed one. Measured over
# the WHOLE history, every status: 5,114 suggestion rows, 0 join hits
# (pending 2,116 / superseded 1,986 / held 1,001 / affirmed 9 / rejected 2).
# Not "currently unused" — structurally impossible.
#
# So the fallbacks were unreachable twice over: the join never matches, AND
# A.I.R.'s `post` block is present on 100% of rows. The one field with NO other
# source, `duration_secs`, was therefore always None, was shipped to the browser
# on all 2,116 rows, and no JSX reads it — A.I.R.'s block carries no duration
# either, so it is gone rather than repointed.


# The ONLY breakdown keys the card reads (sugEvidence + the confidence tooltip in
# web/ui-next/screens-suggestions.jsx). Everything else in A.I.R.'s breakdown —
# notably the `post` block, which _candidate() has already consumed to build
# caption/platform/handle/thumbnail — was being shipped to the browser as well.
#
# Measured 2026-10-04: the queue response was 4.22 MB for 859 tickets and 2,116
# candidate rows, of which 2.14 MB (51%) was breakdown, to render ONE card. The
# operator reported the queue "still very slow"; the query was 17ms warm, so the
# cost was download + JSON parse, not the database.
# Enumerated from every actual read, not guessed: the nine b.<key> lookups in
# sugEvidence plus p_approve, which is A.I.R.'s own provenance for the score and
# is asserted by tests/web/test_suggestions. Dropping p_approve on the first
# attempt broke that test immediately — which is the right outcome: the trim has
# to be driven by what is consumed, not by what looks unused.
_UI_BREAKDOWN_KEYS = (
    "tau", "unified", "p_approve", "base_containment", "jaccard_specific",
    "duration_bonus", "hashtag_bonus", "signals_available",
    "air_model_version", "air_build",
    # Crosspost provenance — small, and the only explanation a reviewer has for
    # why a sibling post was proposed at all (tests/web/test_crosspost_rows_render
    # pins these: the lineage, who formed it, the anchor post, the publish gap).
    "lineage_id", "lineage_source", "lineage_confidence",
    "anchor_permalink", "delta_seconds",
    # Crosspost rows carry the sibling post here and _candidate() reads it to
    # build caption/platform/handle/thumbnail. It is consumed BEFORE this trim,
    # so it is deliberately NOT forwarded to the browser — it was ~half the
    # payload (2.14 MB of 4.22 MB) and the card never reads it.
)


def _ui_breakdown(bd: dict) -> dict:
    """Just the evidence the card shows. Keeps the tooltip whole; drops the rest."""
    return {k: bd[k] for k in _UI_BREAKDOWN_KEYS if k in bd}


def _confidence_key(c) -> tuple:
    """How good is this candidate? Measured confidence first, raw score as tiebreak.

    Orders candidates ACROSS tickets. 🔴 `rank` IS DELIBERATELY ABSENT, and that
    absence is the fix for a live regression: one key was once used for both this
    order and the within-ticket order, so `rank` led the cross-ticket comparison.
    The moment a reviewer rejected a ticket's rank-0 candidate, that ticket's best
    REMAINING option had rank 1 — and sorted after EVERY ticket still holding a
    rank-0 candidate, whatever its confidence. Measured after two real rejections
    (operator, 2026-10-04):

        clickup:86e2dj3jq   best remaining 0.88, suggested, shows 75%
                            -> position 832 of 859

    A 75% card, the same confidence as the cards at the very top, buried at 832
    because one candidate above it had been decided. Nothing was lost, but the
    order was wrong. A ticket now keeps its place on the strength of what REMAINS.

    See _within_ticket_key for the order that DOES use rank, and
    tests/web/test_queue_order_matches_display.py, which originally asserted the
    single shared key as a requirement and so pinned the bug in place.
    """
    measured = c.get("measured_rate")
    return (-(measured if measured is not None else -1), -(c["score"] or 0))


def _within_ticket_key(c) -> tuple:
    """Order a single ticket's own candidates: its rank, then confidence.

    `rank` is the matcher's per-ticket ordinal — 0 is THIS ticket's best
    candidate. It orders one ticket's options and says nothing comparable across
    tickets.
    """
    return (c["rank"],) + _confidence_key(c)


def _candidate(r) -> dict:
    bd = _breakdown(r["breakdown"])
    # WHAT THIS SCORE HAS BEEN WORTH, measured (web/calibration). p_approve stays
    # the ranking key and the band stays A.I.R.'s own cut; this only changes what
    # the card CLAIMS, because `SUGGESTED 99%` on a bucket measured at 26% is a
    # promise the model does not keep. None = not measured well enough to say,
    # which the UI must render as absence rather than falling back to the score.
    from web import calibration as _CAL  # noqa: PLC0415

    # 🔴 runner_up_score IS BACK IN THE QUERY, and the irony is instructive: it was
    # removed this morning as 123 KB of payload nothing read, which was true at the
    # time. It is now the most informative input to the confidence number.
    # Measured over 831 scored tickets, INSIDE the single 0.8-0.9 bucket:
    #     margin >= 0.40  n=149  -> 88.6%
    #     margin <  0.05  n= 24  -> 41.7%
    # Both were being shown "76%". The margin is how far the winner stood clear of
    # the next candidate for the SAME ticket; it is still not SHIPPED to the
    # browser, only read here to pick the calibration cell.
    # RANK IS PASSED, AND IT IS THE FIX. This called measured(score, runner_up)
    # with no rank, so a stepped-to RUNNER-UP card rendered the hit-rate measured
    # on TOP candidates -- and the tooltip said "X% had this exact post as the
    # human's choice", which on a rank>0 card is false. Measured on production
    # 2026-10-05: ~800 pending rank>0 rows carried such a number. measured() now
    # returns None for rank > 0, and the UI already renders a null rate as absence.
    _m = _CAL.measured(r["score"], r["runner_up_score"], rank=r["rank"])
    # The post as A.I.R. identified it, from the breakdown (matcher/suggest_links).
    # There is NO second source: the `posts` fallback this once had could not join
    # (see the note under _ROW_SQL). Present on 100% of rows; a missing block
    # renders as absence, which is the honest answer and not a silent zero.
    ap = bd.get("post") or {}
    return {
        "suggestion_id": r["suggestion_id"],
        "measured_rate": (_m or {}).get("rate"),
        "measured_n": (_m or {}).get("n"),
        "measured_bucket": (_m or {}).get("bucket"),
        # Which margin band answered, or None when the score bucket did. The
        # tooltip names it so the reviewer knows what population the % describes.
        "measured_margin": ((_m or {}).get("margin")
                            if (_m or {}).get("basis") == "score+margin" else None),
        "post_id": r["post_id"],
        "permalink": r["permalink"],
        "caption": ap.get("caption"),
        "platform": ap.get("platform"),
        "handle": ap.get("handle"),
        "published_at": ap.get("published_at"),
        "post_format": ap.get("post_type"),
        # A.I.R.'s thumbnail, verbatim. None on rows written before the pass
        # started carrying it (they refresh on the next re-score) and on the
        # platforms A.I.R. has no thumbnail for — LinkedIn 0%, Threads 2%,
        # X 19% — so the UI must degrade, never assume an image.
        "thumbnail": ap.get("thumbnail_url"),
        "source": "air",
        "score": r["score"],                       # A.I.R.'s calibrated p_approve
        "band": r["band"],
        "rank": r["rank"],
        "contested": bool(r["contested"]),
        "ambiguous": bool(r["ambiguous"]),
        # runner_up_post_id is NOT shipped, and runner_up_score is READ (above, for
        # the calibration cell) but not shipped either. The matcher writes
        # them (matcher/suggest_links) and they stay in the table as provenance for
        # backtests, but nothing downstream reads them: the UI uses `ambiguous`,
        # which already encodes the same comparison, and the ambiguous warning was
        # removed on 2026-10-04. Measured: 114 KB of a 3.1 MB queue payload for
        # zero reads. Verified by grepping every .py/.jsx/.sql reference.
        "breakdown": _ui_breakdown(bd),
        "status": r["status"],
        "proposed_at": r["proposed_at"],
        "decided_by": r["decided_by"],
        "decided_at": r["decided_at"],
        "decided_note": r["decided_note"],
    }


# 🔴 MODULE LEVEL ON PURPOSE. This was a closure inside attach(), which made it
# unreachable from anything but a live request — so scripts/bulk_link_report.py
# would have had to reimplement the six selection rules, and the report would
# have been free to disagree with what the endpoint actually writes. One
# implementation, callable from a request and from the command line.
def _bulk_select(conn, threshold: float) -> list[dict]:
    """The rows a bulk apply at `threshold` would write, best first.

    FIVE RULES, each one a refusal to guess (plus the two de-dupes below):
      * band in _CLAIM_BANDS — a `considered` row claims nothing by
        construction, so it can never be auto-applied.
      * rank == 0 — only a ticket's OWN best candidate. Bulk-applying a
        runner-up would assert a pairing the matcher itself ranked second.
      * measured_rate is not None — an unmeasured cell has no error rate, so
        there is no number to justify the write with. 90 of the pending rows
        are in that state and they are excluded, not defaulted to the score.
      * clickup_status IS `complete` — an ALLOWLIST, so a new status
        appearing in ClickUp cannot widen it. This is what keeps `ready to
        post` out: writing the Live Link there fires a ClickUp automation
        that ADVANCES the ticket and moves an editor's throughput numbers.
        _plan makes that a WARNING, right for one card a human reads before
        clicking; in bulk nobody reads it. Empty today (the matcher's scope
        is complete-only) and deliberately so — if SUGGEST_LINKS_SCOPE is
        ever widened, bulk must not start advancing statuses on its own.
      * the ticket is UNLINKED — _plan warns about an existing link and stays
        ready, because a cross-posted creative really does have a live post
        per platform and a reviewer adds them one at a time. In bulk that
        would quietly record SECOND live posts on already-linked tickets.
    """
    from web import calibration as _CAL  # noqa: PLC0415

    rows = conn.execute(_ROW_SQL + " WHERE s.status = 'pending'").fetchall()
    # The tickets that ALREADY have a live post, by either route: an affirm
    # recorded here, or a Live Link the ClickUp ingest already carried. Two
    # set queries up front rather than two per row.
    already_linked = {r[0] for r in conn.execute(
        "SELECT content_id FROM link_suggestions WHERE status = 'affirmed'")}
    already_linked |= {r[0] for r in conn.execute(
        "SELECT content_id FROM posts WHERE source = 'clickup' "
        "AND permalink IS NOT NULL")}
    picked, skipped_status, skipped_linked = [], 0, 0
    for r in rows:
        if r["band"] not in _CLAIM_BANDS or (r["rank"] or 0) != 0:
            continue
        # COMPLETED, positively — not "anything that is not ready to post".
        # Operator, 2026-10-05: bulk linking is for the "completed + unlinked
        # + high match confidence set specifically", with ready-to-post a
        # secondary workstream. An allowlist cannot be widened by a new
        # status appearing in ClickUp; a denylist silently can.
        if vocab.normalize_status(r["clickup_status"]) != vocab.STATUS_COMPLETE:
            skipped_status += 1
            continue
        # UNLINKED. _plan reports an existing link as a WARNING and stays
        # ready — correct for one card, because a cross-posted creative
        # really does have a live post per platform and a reviewer adds them
        # one at a time. In bulk it would quietly record SECOND live posts on
        # tickets that are already linked, which is not the set this is for.
        if r["content_id"] in already_linked:
            skipped_linked += 1
            continue
        # rank is already forced to 0 by the guard above; passed explicitly so this
        # call cannot quietly start claiming a rate if that filter is ever moved.
        m = _CAL.measured(r["score"], r["runner_up_score"], rank=r["rank"]) or {}
        rate = m.get("rate")
        if rate is None or rate < threshold:
            continue
        picked.append({
            "suggestion_id": r["suggestion_id"], "content_id": r["content_id"],
            "post_id": r["post_id"], "permalink": r["permalink"],
            "score": r["score"], "rank": r["rank"], "band": r["band"],
            "measured_rate": rate, "measured_n": m.get("n"),
            "measured_bucket": m.get("bucket"), "measured_margin": m.get("margin"),
            "ticket_title": r["ticket_title"], "ticket_platform": r["ticket_platform"],
            "clickup_url": r["clickup_url"], "clickup_status": r["clickup_status"],
        })
    picked.sort(key=lambda c: _confidence_key(c))
    # One ticket once and one post once. exclusivity already guarantees this,
    # so a duplicate here is a bug upstream — it is DROPPED and COUNTED rather
    # than trusted, because the failure mode is a double ClickUp write.
    seen_t, seen_p, uniq, collisions = set(), set(), [], 0
    for c in picked:
        if c["content_id"] in seen_t or c["post_id"] in seen_p:
            collisions += 1
            continue
        seen_t.add(c["content_id"]); seen_p.add(c["post_id"])
        uniq.append(c)
    if collisions or skipped_status or skipped_linked:
        print(f"[bulk] threshold {threshold}: dropped {collisions} duplicate "
              f"ticket/post row(s), refused {skipped_status} not-completed and "
              f"{skipped_linked} already-linked ticket(s)", file=sys.stderr)
    return uniq


def attach(app: FastAPI, db_conn: Callable, require_writes: Callable[[], None],
           writes_enabled: Callable[[], bool],
           session_email: Optional[Callable] = None) -> None:
    """Wire the suggestion endpoints. Same injection shape as web.review.attach."""

    def _who(request: Optional[Request]) -> Optional[str]:
        """The reviewer's email for the audit stamp, or None.

        🔴 A FAILED LOOKUP IS NOT AN ABSENT ONE. Callers write
        `_who(request) or "anonymous"`, and the human-verdict rule elsewhere in
        this system is `reviewed_by LIKE '%@%'` — so an exception here silently
        converts a real person's decision into a non-human one, and every later
        count of human review is wrong by that much. No gate is bypassed (it was
        never a gate), but the audit trail quietly loses a name.

        Absent identity (no session wiring, no request) stays silent because it
        is a legitimate state — the test suite runs that way. A RAISE is logged.
        """
        if session_email is None or request is None:
            return None
        try:
            return session_email(request)
        except Exception as exc:  # noqa: BLE001 — never a gate; but never silent either
            print(f"[suggestions] identity lookup FAILED ({exc!r}) — this decision "
                  "will be stamped 'anonymous' and will not count as human review",
                  file=sys.stderr, flush=True)
            return None

    # WHAT THE TICKET LIST ROW ACTUALLY READS off the best candidate
    # (web/ui-next/screens-suggestions.jsx: the rev-row thumbnail, the tier
    # chip's sugMeasuredTitle, the band). Everything else a candidate carries is
    # for the COMPARE PANE, which only ever shows one ticket at a time.
    #
    # 🔴 THE QUEUE WAS SHIPPING EVERY CANDIDATE OF EVERY TICKET UP FRONT.
    # Measured on production 2026-10-04: 3,113 KB for 859 tickets and 2,116
    # candidates, to render ONE card. 80.7% of it was candidates (2.5 per ticket)
    # and 22.9% was `breakdown` alone. The query is 70ms warm, so the cost was
    # download and JSON.parse in the browser — which is the "RQ is slow" the
    # operator has reported repeatedly.
    #
    # The list now carries each ticket's BEST candidate with every field the
    # first card needs (so it renders with no second round-trip and no flash of
    # empty), minus the breakdown; the rest arrive from
    # /api/suggestions/ticket/{content_id} when a ticket is selected.
    _LIST_OMITS = ("breakdown",)

    def _build_groups(view: str, content_id: Optional[str] = None,
                      bands: Optional[tuple] = None) -> list:
        """Every group for `view`, candidates sorted, tickets sorted. THE builder.

        One definition feeding the list, the per-ticket detail and the counts, so
        "this ticket's best candidate" and "how many are suggested" cannot drift
        between them. The band and the counts depend on the measured-rate order,
        which lives in Python (web/calibration), so deriving the counts in SQL
        would be a second, divergent definition of `best`.
        """
        sql = _ROW_SQL + " WHERE s.status = ?"
        params: list = [view]
        if content_id is not None:
            sql += " AND s.content_id = ?"
            params.append(content_id)
        # 🔴 THE DEFAULT QUEUE IS STILL A QUEUE OF CLAIMS.
        #
        # scan_ticket now retains the sub-bar tail as `considered` instead of
        # deleting it (the 46.4% -> 72.7% recall fix). Those rows must NOT turn
        # into queue entries of their own: a ticket whose every candidate sits
        # below A.I.R.'s bar has nothing for a reviewer to lead with, and adding
        # ~2,000 such tickets to the list would bury the 859 that do.
        #
        # So the LIST asks for claiming bands and the per-ticket DETAIL asks for
        # all of them. The tail is reachable exactly where it is useful — on the
        # ticket being worked, after its claims are rejected — which is what the
        # stepper walks.
        if bands:
            sql += " AND s.band IN (" + ", ".join("?" * len(bands)) + ")"
            params.extend(bands)
        with db_conn() as conn:
            rows = conn.execute(sql + " ORDER BY s.content_id, s.rank", params).fetchall()
        groups: dict[str, dict] = {}
        for r in rows:
            g = groups.get(r["content_id"])
            if g is None:
                g = groups[r["content_id"]] = {
                    "content_id": r["content_id"],
                    "title": r["ticket_title"],
                    "title_hook": r["title_hook"],
                    "clickup_url": r["clickup_url"],
                    "clickup_task_id": r["clickup_task_id"],
                    "month": _month_label(r["date_done"]),
                    "date_done": r["date_done"],
                    "platform": r["ticket_platform"],
                    "title_format": r["title_format"],
                    # Does the ticket have a creative the reviewer can SEE? A card
                    # without one has only its text to go on, and the card must
                    # lead with that instead of an empty picture frame.
                    "has_asset": bool(r["ticket_has_asset"]),
                    "candidates": [],
                }
            g["candidates"].append(_candidate(r))
        out = []
        for g in groups.values():
            # ORDER BY THE NUMBER THE CARD SHOWS. These used to sort on the raw
            # p_approve while the card displayed the MEASURED rate, so "ranked
            # first" and "52% confidence" could contradict each other on the
            # same card (operator, 2026-10-04). The measured rate leads; the raw
            # score is the tiebreak WITHIN a bucket, where it is the only thing
            # that separates two cards showing the same percentage.
            g["candidates"].sort(key=_within_ticket_key)
            best = g["candidates"][0]
            g["best_score"] = best["score"]
            g["band"] = best["band"]
            g["contested"] = any(c["contested"] for c in g["candidates"])
            g["ambiguous"] = best["ambiguous"]
            g["proposed_at"] = max((c["proposed_at"] or "") for c in g["candidates"]) or None
            g["decided_by"] = best["decided_by"]
            g["decided_at"] = best["decided_at"]
            out.append(g)
        # TICKET ORDER — three terms, in this order, and each one is load-bearing.
        #
        # 1. CONFIDENCE, the number the card actually shows. The reviewer meets
        #    the most reliable card first, not the highest-scoring one: the
        #    0.9-1.0 band measures 52% and 0.8-0.9 measures 75% (z=3.72,
        #    p=0.0002), so those are genuinely different cards.
        #    🔴 `rank` is NOT a term here. It is a per-ticket ordinal, so leading
        #    with it buried any ticket whose rank-0 had been decided beneath
        #    every ticket that still had one — a 75% card at position 832 of 859
        #    after a single reject (operator, 2026-10-04). A ticket keeps its
        #    place on the strength of what REMAINS.
        # 2. DECIDABILITY, which only orders equals. Within one measured bucket
        #    every card shows the same percentage, so the tiebreak is free: a
        #    ticket with a visible creative is judgeable, one with only text is
        #    harder. 54 of 859 tickets (6%) have no asset; unordered they
        #    interleave and the reviewer meets an un-judgeable card at the top.
        # 3. content_id, so the order is total and the queue is stable across
        #    reloads.
        out.sort(key=lambda g: (_confidence_key(g["candidates"][0]),
                                0 if g.get("has_asset") else 1,
                                g["content_id"]))
        # affirmed_posts is a property of the GROUP, so it is set here and not in
        # the envelope: _trim_for_list copies each group BEFORE the envelope runs,
        # so an envelope-side assignment never reached the list — and the UI reads
        # it to choose between "This is the match" and "Also live here".
        with db_conn() as conn:
            affirmed = {x["content_id"]: x["n"] for x in conn.execute(
                "SELECT content_id, COUNT(*) AS n FROM link_suggestions "
                "WHERE status = 'affirmed' GROUP BY 1")}
        for g in out:
            g["affirmed_posts"] = affirmed.get(g["content_id"], 0)
        if bands and out:
            # The full-pool sizes for the tickets we are returning, so the card
            # can be honest about the tail it is not shipping.
            ids = [g["content_id"] for g in out]
            qs = ", ".join("?" * len(ids))
            with db_conn() as conn:
                tot = {r["content_id"]: (r["n"], r["p"]) for r in conn.execute(
                    f"SELECT content_id, COUNT(*) AS n, "
                    f"SUM(CASE WHEN status = 'pending' THEN 1 ELSE 0 END) AS p "
                    f"FROM link_suggestions WHERE content_id IN ({qs}) "
                    f"AND status IN ('pending','affirmed','rejected') GROUP BY 1", ids)}
            for g in out:
                n, pend = tot.get(g["content_id"], (None, None))
                if n is not None:
                    g["_n_all"], g["_n_all_pending"] = n, pend
        return out

    def _trim_for_list(g: dict) -> dict:
        """One ticket as the LIST needs it: its best candidate, no breakdown.

        n_candidates / n_decidable keep the stepper honest before the detail
        fetch lands — "Deciding 1 of 4" must not read "1 of 1" for a moment.
        """
        best = g["candidates"][0]
        return {**g,
                "candidates": [{k: v for k, v in best.items() if k not in _LIST_OMITS}],
                # Counted over the ticket's FULL pool, not the claiming slice the
                # list was built from — otherwise the stepper would say "1 of 1"
                # on a ticket that has a tail behind it and then grow when the
                # detail lands.
                "n_candidates": g.get("_n_all", len(g["candidates"])),
                "n_decidable": g.get("_n_all_pending",
                                     sum(1 for c in g["candidates"] if c["status"] == "pending"))}

    def _envelope(view: str, out: list, groups: Optional[list]) -> dict:
        model = next((c["breakdown"].get("air_model_version") for g in out
                      for c in g["candidates"] if c["breakdown"].get("air_model_version")), None)
        tau = next((c["breakdown"].get("tau") for g in out
                    for c in g["candidates"] if c["breakdown"].get("tau") is not None), None)
        with db_conn() as conn:
            # `pending` counts the tickets the list would SHOW — i.e. those with a
            # claim — so the chip and the rows cannot disagree. A decided row
            # counts whatever tier it came from.
            _cb = ", ".join("?" * len(_CLAIM_BANDS))
            counts = {"pending": conn.execute(
                f"SELECT COUNT(DISTINCT content_id) FROM link_suggestions "
                f"WHERE status = 'pending' AND band IN ({_cb})", _CLAIM_BANDS).fetchone()[0]}
            counts.update({k: conn.execute(
                "SELECT COUNT(DISTINCT content_id) FROM link_suggestions WHERE status = ?", (k,)
            ).fetchone()[0] for k in ("affirmed", "rejected")})
            # Tickets reachable ONLY through the considered view: pending, and
            # with no claim anywhere. This is the coverage number — how many
            # tickets the default queue cannot show at all.
            considered_only = conn.execute(
                f"SELECT COUNT(DISTINCT content_id) FROM link_suggestions s "
                f"WHERE s.status = 'pending' AND s.band = ? "
                f"AND NOT EXISTS (SELECT 1 FROM link_suggestions c "
                f"  WHERE c.content_id = s.content_id AND c.status = 'pending' "
                f"  AND c.band IN ({_cb}))",
                (_P.BAND_CONSIDERED, *_CLAIM_BANDS)).fetchone()[0]
        body = {
            "available": bool(out) or counts["pending"] > 0,
            "view": view,
            "writes_enabled": writes_enabled(),
            "scorer": "A.I.R. served matcher (p_approve)",
            "calibration": __import__("web.calibration", fromlist=["x"]).status(),
            "air_model_version": model,
            "tau": tau,
            # default="": max() on an empty generator RAISES, so an empty view
            # (every row rejected, or all of them held behind a better claim)
            # 500'd the whole queue. A reviewer reaches that by deciding the last
            # card in a view, which is the one moment the UI must not break.
            "generated_at": max(((g["proposed_at"] or "") for g in out), default="") or None,
            "counts": {
                "tickets": counts,
                "suggested": sum(1 for g in out if g["band"] == "suggested"),
                "review": sum(1 for g in out if g["band"] == "review"),
                "contested": sum(1 for g in out if g["contested"]),
                "ambiguous": sum(1 for g in out if g["ambiguous"]),
                # THE COVERAGE NUMBER: tickets the claims queue cannot show at
                # all, reachable only through view=considered. 0 would mean every
                # pending ticket has something A.I.R. vouched for.
                "considered_only": considered_only,
            },
        }
        if groups is not None:
            body["groups"] = groups
        return body

    # VIEW -> (status queried, bands kept).
    #
    # `considered` is a VIEW, not a status: the rows are `pending`, they are just
    # the tier A.I.R. declined to vouch for. It exists because of a measurement —
    # a dry run over 100 tickets found 57 of 68 scored tickets (84%) produce ONLY
    # sub-bar candidates. The pending queue shows claims, so without this view
    # those tickets would not appear anywhere, and the tail retained for them
    # (the 46.4% -> 72.7% recall fix) would be unreachable. The tickets that most
    # need it would have been the ones excluded from it.
    _VIEWS = {
        "pending": ("pending", _CLAIM_BANDS),
        # Human decisions stay visible whatever tier they came from.
        "affirmed": ("affirmed", None),
        "rejected": ("rejected", None),
        "considered": ("pending", (_P.BAND_CONSIDERED,)),
    }

    def _headline(conn, groups) -> dict:
        """THE SIX NUMBERS THE SUBHEADER SHOWS, defined once, here.

        🔴 WHY THIS EXISTS. The review header carried "ready to confirm" TWICE,
        from two different sources — a chip reading the suggestion counts and a
        status pip reading the review funnel's own stage tally — so the same
        label showed 643 in one place and 593 in another (operator, 2026-10-05).
        Alongside them sat `open_total`, `resolved`, `confirmed by a human` and a
        no-candidate pip, each counted over a slightly different population.
        Four of those are gone and these six replace them, computed in ONE place
        from ONE set of predicates so two fields cannot disagree again.

        Every number is over the SAME population: complete, clickup/main tickets.
        `pending` and `no_match` partition the unlinked half exactly.
        """
        from ingest.title_candidates import matchable_orphan_where  # noqa: PLC0415
        from ingest.predicates import eff_platform_sql  # noqa: PLC0415
        base = ("origin='clickup' AND pipeline='main' AND "
                + vocab.status_sql("clickup_status", vocab.SCOPE_PILOT))
        linked = ("EXISTS (SELECT 1 FROM posts p WHERE p.content_id=content.content_id "
                  "AND p.source='clickup' AND p.permalink IS NOT NULL)")
        claim = ("EXISTS (SELECT 1 FROM link_suggestions s "
                 "WHERE s.content_id=content.content_id AND s.status='pending' "
                 "AND s.band IN ('suggested','review'))")
        matchable = matchable_orphan_where(vocab.SCOPE_PILOT)
        eff = eff_platform_sql("content")
        one = lambda q: conn.execute(q).fetchone()[0]  # noqa: E731

        pending = one(f"SELECT COUNT(*) FROM content WHERE {matchable} "
                      f"AND NOT {linked} AND {claim}")
        no_match = one(f"SELECT COUNT(*) FROM content WHERE {base} "
                       f"AND NOT {linked} AND NOT {claim}")
        linked_n = one(f"SELECT COUNT(*) FROM content WHERE {base} AND {linked}")
        no_match_fb = one(f"SELECT COUNT(*) FROM content WHERE {base} "
                          f"AND NOT {linked} AND NOT {claim} AND {eff}='facebook'")
        here = one("SELECT COUNT(DISTINCT content_id) FROM link_suggestions "
                   "WHERE status='affirmed' AND decided_by LIKE '%@%'")

        # HIGH CONFIDENCE IS THE MEASURED NUMBER, not a band. The band is
        # A.I.R.'s raw-score cut and is not monotonic in accuracy, so counting
        # "suggested" here would re-introduce the claim the card stopped making.
        #
        # 🔴 READ OFF THE GROUPS THE ENDPOINT ALREADY BUILT. The first version ran
        # a correlated subquery per ticket to find its best candidate's
        # runner_up_score, then called measured() again for each — 830 tickets,
        # and it took the counts endpoint from 53ms to 20,257ms. The subheader is
        # the first thing that loads, so that was the worst possible place to put
        # 20 seconds. _build_groups has already sorted each ticket's candidates
        # and _candidate has already resolved measured_rate; this is the same
        # number, for free.
        hi = sum(1 for g in (groups or [])
                 if ((g.get("candidates") or [{}])[0].get("measured_rate") or 0)
                 >= HIGH_CONFIDENCE)
        return {
            "pending": pending,
            "pending_high_confidence": hi,
            "high_confidence_at": HIGH_CONFIDENCE,
            "no_match": no_match,
            "no_match_facebook": no_match_fb,
            "linked": linked_n,
            "linked_confirmed_here": here,
            "linked_other_routes": linked_n - here,
        }

    def _check_view(view: str) -> None:
        if view not in _VIEWS:
            raise HTTPException(
                status_code=422,
                detail="view must be " + ", ".join(sorted(_VIEWS)))

    @app.get("/api/suggestions/queue")
    def suggestions_queue(view: str = "pending") -> dict:
        """Tickets with A.I.R.-scored suggestions, grouped per ticket, best first.

        `view` = pending (default) | affirmed | rejected. Each group carries the
        ticket and its BEST candidate; the remaining candidates and every
        breakdown come from /api/suggestions/ticket/{content_id} on selection.
        """
        _check_view(view)
        status, bands = _VIEWS[view]
        out = _build_groups(status, bands=bands)
        if view == "considered":
            # Only the tickets with NOTHING in the default queue. A ticket that
            # already has a claim is worked there; showing it here too would be
            # the same ticket in two places.
            claimed = {g["content_id"] for g in _build_groups("pending", bands=_CLAIM_BANDS)}
            out = [g for g in out if g["content_id"] not in claimed]
        return _envelope(view, out, [_trim_for_list(g) for g in out])

    @app.get("/api/suggestions/ticket/{content_id:path}")
    def suggestions_ticket(content_id: str, view: str = "pending") -> dict:
        """One ticket, every candidate, every breakdown — the compare pane's data.

        content_id is `clickup:<task id>`, so the route takes :path (a bare {}
        would 404 on the colon).
        """
        _check_view(view)
        status, _ = _VIEWS[view]
        # EVERY band here, whatever the view asked for — this is where the
        # retained tail becomes reachable, so the compare pane and the stepper
        # see the whole ticket.
        out = _build_groups(status, content_id=content_id)
        if not out:
            raise HTTPException(status_code=404, detail="no suggestions for that ticket")
        return {"view": view, "group": out[0]}

    @app.get("/api/suggestions/counts")
    def suggestions_counts(view: str = "pending") -> dict:
        """The counts ONLY — no groups.

        🔴 THE REVIEW SCREEN WAS DOWNLOADING THE WHOLE QUEUE FOR ONE NUMBER.
        screens-review.jsx called /api/suggestions/queue purely to read
        counts.suggested for a badge, under a comment calling it "a separate,
        light read". It was the heaviest read in the app: 3,113 KB to render an
        integer, on every load of a screen the operator was already calling
        slow. Same builder, same numbers, groups omitted.
        """
        _check_view(view)
        status, bands = _VIEWS[view]
        out = _build_groups(status, bands=bands)
        body = _envelope(view, out, None)
        # Only on the counts endpoint: the queue response is already ~1.3 MB and
        # the subheader fetches this one. `out` is handed in so the
        # high-confidence tally reuses the measured rates already computed.
        with db_conn() as conn:
            body["headline"] = _headline(conn, out)
        return body

    def _plan_platform(r) -> str:
        """The affirmed post's platform — A.I.R.'s own label, then the permalink.

        This fed `_candidate_platform` a synthetic "<post_platform>:" prefix built
        from the `posts` join, which never matched (see _ROW_SQL), so the first
        argument was ALWAYS None and the resolver fell through to inferring the
        platform from the permalink domain, then to a hardcoded "instagram" —
        the default its own docstring records as having "mislabeled FB accepts".

        It was not wrong: measured over 2,116 pending rows the domain fallback
        agreed with A.I.R. on 100% of them. But agreement by inference is a proxy,
        and A.I.R. states the platform outright on 100% of rows. Passing the
        actual value keeps today's answer and removes the drift exposure — a new
        platform whose domain is not in _DOMAIN_PLATFORMS would silently have
        been written as instagram.

        Note the id itself is NOT usable here: s.post_id is `air:YT:...`, whose
        prefix is the SOURCE ("air"), not the platform.
        """
        air = ((_breakdown(r["breakdown"]).get("post") or {}).get("platform") or "").strip().lower()
        return _candidate_platform(f"{air}:" if air else None, r["permalink"])

    def _plan(suggestion_id: str) -> dict:
        """Resolve everything the affirm would use — NO write."""
        plan: dict[str, Any] = {
            "suggestion_id": suggestion_id, "content_id": None, "post_id": None,
            "clickup_task_id": None, "task_url": None, "orphan_title": None,
            "live_link": None, "platform": None, "score": None, "band": None,
            # True when this affirm writes the ClickUp Live Link (the ticket's FIRST live
            # post); False when the ticket already has one and this is an additional post.
            "clickup_write": True, "existing_links": [],
            "ready": False, "errors": [], "warnings": [],
        }
        try:
            with db_conn() as conn:
                r = conn.execute(_ROW_SQL + " WHERE s.suggestion_id = ?", (suggestion_id,)).fetchone()
                if not r:
                    plan["errors"].append("no such suggestion")
                    return plan
                plan.update(clickup_status=r["clickup_status"],
                            content_id=r["content_id"], post_id=r["post_id"],
                            clickup_task_id=r["clickup_task_id"], task_url=r["clickup_url"],
                            orphan_title=r["ticket_title"], live_link=r["permalink"],
                            score=r["score"], band=r["band"],
                            platform=_plan_platform(r))
                if r["status"] != "pending":
                    plan["errors"].append(f"suggestion is already {r['status']}")
                # TWO WARNINGS REMOVED 2026-10-04, both describing the system's
                # own behaviour back at the reviewer rather than informing a
                # decision:
                #
                #   contested — impossible since one-post-one-ticket
                #     (web/exclusivity). A post is offered to ONE ticket;
                #     verified live, 0 posts appear on more than one.
                #   ambiguous — "the matcher could not separate this post from
                #     the ticket's runner-up". The one-card stepper already
                #     advances to the runner-up on a reject, so this warned
                #     about a thing the UI does anyway. Operator: "not helpful
                #     text language ... does not need to be flagged
                #     excessively".
                #
                # The flags themselves stay on the row — they are matcher
                # provenance and the backtest reads `ambiguous`. They are just
                # not a reviewer-facing warning any more.
                other = conn.execute(
                    "SELECT content_id FROM link_suggestions WHERE post_id = ? AND status = 'affirmed' "
                    "AND content_id <> ?", (r["post_id"], r["content_id"])).fetchone()
                if other:
                    plan["errors"].append(f"this post was already affirmed onto ticket "
                                          f"{other['content_id']}")
                # The ticket's existing live posts: earlier affirms here, or a Live Link the
                # ingest already carries. Either means ClickUp's field is taken — this affirm
                # adds a live post in Pulse and leaves the field alone.
                existing = [x["permalink"] for x in conn.execute(
                    "SELECT permalink FROM link_suggestions WHERE content_id = ? AND status = 'affirmed'",
                    (r["content_id"],))]
                existing += [x["permalink"] for x in conn.execute(
                    "SELECT permalink FROM posts WHERE source = 'clickup' AND content_id = ? "
                    "AND permalink IS NOT NULL", (r["content_id"],)) if x["permalink"] not in existing]
                plan["existing_links"] = existing
                if existing:
                    plan["clickup_write"] = False
                    plan["warnings"].append(
                        f"this ticket already has {len(existing)} live post(s); affirming records "
                        f"an ADDITIONAL live post for it in Pulse — ClickUp's Live Link keeps "
                        f"the first")
                if plan["live_link"]:
                    claimed = claimed_by_other_ticket(conn, plan["live_link"], r["content_id"])
                    if claimed:
                        plan["errors"].append(claimed)
        except (HTTPException, sqlite3.Error) as exc:
            detail = exc.detail if isinstance(exc, HTTPException) else str(exc)
            plan["errors"].append(f"database unavailable: {detail}")
        if not plan["clickup_task_id"]:
            plan["errors"].append("ticket has no ClickUp task — nothing to write the Live Link to")
        # READY-TO-POST SIDE EFFECT. Pulse writes ONLY the Live Link custom
        # field (ingest/clickup_write.set_live_link) and never a status. But a
        # ClickUp-side automation advances a `ready to post` ticket when that
        # field is set, which moves an editor's throughput numbers — the reason
        # the pilot was `complete`-only. The reviewer is told, rather than the
        # scope being silently narrowed on their behalf.
        if vocab.normalize_status(plan.get("clickup_status")) == vocab.STATUS_READY_TO_POST:
            plan["warnings"].append(
                "this ticket is READY TO POST — writing the Live Link may advance its "
                "status in ClickUp and move throughput reporting; affirm only if the "
                "post really is live")
        if not plan["live_link"]:
            plan["errors"].append("suggestion carries no permalink")
        plan["ready"] = not plan["errors"]
        return plan

    @app.post("/api/suggestions/affirm/preview")
    def suggestions_affirm_preview(inputs: SuggestionInputs) -> dict:
        require_writes()
        return _plan(inputs.suggestion_id)

    # 🔴 ONE WRITER. The body below WAS the /api/suggestions/affirm endpoint. It is
    # now a function so the bulk endpoint can call the SAME path rather than
    # batching its own SQL — every guard (the plan's errors, the 409 concurrency
    # check, exclusivity.rebalance, resolve_ticket, the writethrough mirror) is
    # inherited, not reimplemented. A second writer is how the two surfaces drift.
    def _affirm_one(suggestion_id: str, who: str) -> dict:
        """The write: resolve the plan, refuse unless ready, set the Live Link via
        the proven path, READ IT BACK, mirror, then flip the row to affirmed.

        Raises HTTPException on every refusal — the single endpoint lets it
        propagate, the bulk loop catches it and records the reason."""
        require_writes()
        plan = _plan(suggestion_id)
        if not plan["ready"]:
            raise HTTPException(status_code=422, detail={
                "message": "Suggestion not affirmed — the plan is not writable.",
                "errors": plan["errors"], "plan": plan,
            })
        verification = None
        if plan["clickup_write"]:
            from ingest import clickup_write as cw  # noqa: PLC0415
            try:
                cfg = cw.load_write_config()
            except cw.WriteConfigError as exc:
                raise HTTPException(status_code=503, detail=str(exc))
            client = cw.shared_client(cfg["token"])
            try:
                cw.set_live_link(client, plan["clickup_task_id"], plan["live_link"])
                verification = cw.verify_live_link(client, plan["clickup_task_id"], plan["live_link"])
            except Exception as exc:  # noqa: BLE001 — surface, never swallow, a write failure
                raise HTTPException(status_code=502, detail=f"ClickUp error: {exc}")
        # `who` is a parameter: the bulk loop resolves the reviewer once.
        now = _now()
        # db_conn() is the API's READ handle; decisions are written through the app's own
        # writable connection, exactly as writethrough does.
        conn = db.get_connection()
        try:
            cur = conn.execute(
                "UPDATE link_suggestions SET status = 'affirmed', decided_by = ?, decided_at = ? "
                "WHERE suggestion_id = ? AND status = 'pending'",
                (who, now, suggestion_id))
            if cur.rowcount != 1:
                conn.rollback()
                raise HTTPException(status_code=409, detail="suggestion was decided concurrently")
            # The ticket's other pending candidates STAY: a cross-posted creative has a
            # live post per platform, and each one is affirmed or rejected on its own.
            #
            # But THIS POST is now spoken for, so its pairings with every OTHER
            # ticket are retired here. They used to stay visible, and clicking one
            # raised 409 AFTER the ClickUp Live Link had been written — a trap
            # dressed as a guard (web/exclusivity).
            from web import exclusivity as _EX  # noqa: PLC0415

            _EX.rebalance(conn, post_ids=[plan["post_id"]], commit=False)
            # THE TICKET IS NOW RESOLVED AND LEAVES THE POOL (operator,
            # 2026-10-03). It used to keep its other candidates pending, so the
            # queue re-presented the same ticket and asked whether to add more
            # posts — and the reviewer could not tell their decision had landed.
            # The matcher already considered the ticket finished the moment a
            # post was linked; this makes the queue agree.
            _EX.resolve_ticket(conn, plan["content_id"], commit=False)
            conn.commit()
        except sqlite3.IntegrityError:
            conn.rollback()
            # uq_link_suggestions_affirmed_post: the ClickUp field IS written; say so.
            raise HTTPException(status_code=409, detail=(
                "ClickUp Live Link written, but this post is already affirmed onto another "
                "ticket — the database refused a second affirm; resolve the collision by hand"))
        finally:
            conn.close()
        from web import writethrough  # noqa: PLC0415
        mirrored = writethrough.record_accepted_link(plan["content_id"], plan["live_link"],
                                                     platform=plan.get("platform") or "instagram",
                                                     accepted_by=who)
        from web import usage  # noqa: PLC0415
        usage.bump(who, "accepts")
        return {
            "affirmed": True,
            "suggestion_id": suggestion_id,
            "content_id": plan["content_id"],
            "post_id": plan["post_id"],
            "clickup_task_id": plan["clickup_task_id"],
            "live_link": plan["live_link"],
            "platform": plan.get("platform"),
            "affirmed_by": who,
            "clickup_written": bool(plan["clickup_write"]),
            "existing_links": plan["existing_links"],
            "verification": verification,
            "mirrored": mirrored,
        }

    @app.post("/api/suggestions/affirm")
    def suggestions_affirm(inputs: SuggestionInputs, request: Request = None) -> dict:
        """One affirm, by hand, from the card. Thin — the write is _affirm_one."""
        require_writes()
        return _affirm_one(inputs.suggestion_id, _who(request) or "anonymous")

    def _bulk_token(n: int, threshold: float) -> str:
        return f"APPLY {n} AT {threshold:.2f}"

    def _bulk_plan(threshold: float, limit: int) -> dict:
        if threshold < BULK_MIN_THRESHOLD:
            raise HTTPException(status_code=422, detail=(
                f"threshold {threshold} is below {BULK_MIN_THRESHOLD} — a bulk write at "
                f"worse than a coin flip is not offered"))
        capped = max(1, min(int(limit or 0) or BULK_MAX, BULK_MAX))
        with db_conn() as conn:          # a context manager, as everywhere else here
            selected = _bulk_select(conn, threshold)
        eligible = len(selected)
        selected = selected[:capped]
        # Every row gets the SAME plan the single card gets, before anything is
        # written. This is the read-only half: _plan touches ClickUp not at all.
        ready, blocked = [], []
        for c in selected:
            plan = _plan(c["suggestion_id"])
            row = dict(c, clickup_task_id=plan.get("clickup_task_id"),
                       live_link=plan.get("live_link"),
                       clickup_write=plan.get("clickup_write"),
                       warnings=plan.get("warnings") or [])
            if plan["ready"]:
                ready.append(row)
            else:
                blocked.append(dict(row, errors=plan["errors"]))
        # The honest cost of pressing the button: these rates ARE the error rates.
        exp_wrong = sum(1.0 - (c["measured_rate"] or 0) for c in ready)
        return {
            "threshold": threshold, "limit": capped,
            "eligible": eligible, "selected": len(selected),
            "ready": ready, "blocked": blocked,
            "would_write": len(ready),
            "expected_wrong": round(exp_wrong, 1),
            "expected_wrong_pct": (round(100 * exp_wrong / len(ready), 1) if ready else None),
            # `eligible` is the WHOLE tier; `selected` is this batch. They differ
            # whenever the cap bites, and the caller must be able to see that
            # rather than read `selected` as "all of them".
            "truncated": eligible > len(selected),
            "confirm_token": _bulk_token(len(ready), threshold),
            "rules": ["band in claiming bands", "rank 0 only", "measured rate required",
                      "clickup status is complete", "ticket not already linked",
                      "one ticket once", "one post once", f"hard cap {BULK_MAX}"],
        }

    @app.post("/api/suggestions/bulk/preview")
    def suggestions_bulk_preview(inputs: BulkInputs) -> dict:
        """Read-only. What a bulk apply WOULD write, with its expected error count."""
        require_writes()
        return _bulk_plan(inputs.threshold, inputs.limit)

    @app.post("/api/suggestions/bulk/apply")
    def suggestions_bulk_apply(inputs: BulkInputs, request: Request = None) -> dict:
        """The bulk write. Refuses without the exact token from a fresh preview.

        Each row goes through _affirm_one — the same function the single card
        calls — so this loop owns no write logic of its own. It stops early after
        BULK_STOP_AFTER consecutive failures rather than hammering a sick ClickUp.
        """
        require_writes()
        plan = _bulk_plan(inputs.threshold, inputs.limit)
        expected = plan["confirm_token"]
        if (inputs.confirm or "") != expected:
            raise HTTPException(status_code=428, detail={
                "message": "Bulk apply needs the token from a fresh preview.",
                "expected_confirm": expected, "received": inputs.confirm,
                "would_write": plan["would_write"],
                "expected_wrong": plan["expected_wrong"],
            })
        who = _who(request) or "anonymous"
        applied, failed, streak = [], [], 0
        for c in plan["ready"]:
            try:
                res = _affirm_one(c["suggestion_id"], who)
            except HTTPException as exc:
                failed.append({"suggestion_id": c["suggestion_id"],
                               "content_id": c["content_id"],
                               "status_code": exc.status_code, "detail": exc.detail})
                streak += 1
                if streak >= BULK_STOP_AFTER:
                    break
                continue
            streak = 0
            applied.append({"suggestion_id": c["suggestion_id"],
                            "content_id": c["content_id"], "post_id": c["post_id"],
                            "live_link": res.get("live_link"),
                            "clickup_written": res.get("clickup_written"),
                            "verification": res.get("verification"),
                            "measured_rate": c["measured_rate"]})
        # WHAT IS LEFT, re-counted after the writes rather than inferred from the
        # arithmetic — the whole point is that the caller is never told a batch
        # finished the job when the cap truncated it. The UI continues on this.
        with db_conn() as conn:
            remaining = len(_bulk_select(conn, inputs.threshold))
        return {
            "threshold": inputs.threshold, "applied": len(applied),
            "failed": len(failed), "remaining": remaining,
            "stopped_early": streak >= BULK_STOP_AFTER,
            "expected_wrong_among_applied": round(
                sum(1.0 - (a["measured_rate"] or 0) for a in applied), 1),
            "applied_rows": applied, "failed_rows": failed, "applied_by": who,
        }

    @app.post("/api/suggestions/reject")
    def suggestions_reject(inputs: RejectInputs, request: Request = None) -> dict:
        """Not a match. Local triage state, never ClickUp, not gated by WRITE_ENABLED."""
        who = _who(request) or "anonymous"
        conn = db.get_connection()
        try:
            cur = conn.execute(
                "UPDATE link_suggestions SET status = 'rejected', decided_by = ?, decided_at = ?, "
                "decided_note = ? WHERE suggestion_id = ? AND status = 'pending'",
                (who, _now(), (inputs.note or None), inputs.suggestion_id))
            conn.commit()
            if cur.rowcount != 1:
                exists = conn.execute("SELECT status FROM link_suggestions WHERE suggestion_id = ?",
                                      (inputs.suggestion_id,)).fetchone()
                if not exists:
                    raise HTTPException(status_code=404, detail="no such suggestion")
                raise HTTPException(status_code=409, detail=f"suggestion is already {exists['status']}")
            # ONE POST, ONE TICKET: this post is now free, so it moves to the
            # next-best ticket that is still open and unlinked (web/exclusivity).
            # Rejecting a pairing is not the same as rejecting the post.
            from web import exclusivity as _EX  # noqa: PLC0415

            moved = _EX.on_decision(conn, inputs.suggestion_id)
        finally:
            conn.close()
        return {"rejected": True, "suggestion_id": inputs.suggestion_id, "rejected_by": who,
                "rerouted": moved.get("promoted", 0)}

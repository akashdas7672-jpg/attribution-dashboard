"""The pilot: score `complete` + needs_link tickets against live posts, propose.

WHAT THIS DOES, AND WHAT IT REFUSES TO DO
-----------------------------------------
For every ticket in `vocab.SCOPE_PILOT` (status `complete`) with no linked post,
it composes a draft post from the ticket (hook, poster frame, duration, format,
tags), sends it with a scope to A.I.R.'s SERVED matcher, which selects and scores
every post of every portfolio handle in the window from ITS OWN dataset
(matcher/air_client via matcher/ticket_adapter — this repo carries no scorer and
reads no posts table for candidates), and writes the ranked survivors to
`link_suggestions` as `status='pending'`.

IT NEVER TOUCHES CLICKUP. Not once, at any score. A `pending` row is a proposal;
the ClickUp Live Link write is what a human's AFFIRM does, through the path
web/review.py:868 already uses and that has served 545 accepts. Splitting those
means a wrong suggestion costs a click, not a correction in someone else's system.

IT NEVER TOUCHES ANY AGGREGATE. `pending` is invisible to every Editor number by
construction — nothing reads this table but the review surface. An affirm moves
the numbers; a proposal does not, so the Editors view cannot drift with the size
of the review backlog.

ONE SCORE, A.I.R.'S BANDS
-------------------------
There is a SINGLE number per pair — A.I.R.'s calibrated `p_approve`, the
probability a human approves the pair, from the same model that ranks A.I.R.'s
own review queue. The two bands are A.I.R.'s own cuts of it, served with every
response rather than pinned here:

    p_approve >= tau       'suggested'  a badge on the ticket, one-click confirm/reject
                                        (tau = A.I.R.'s auto-link bar, 0.80 as of 2026-09-23)
    is_candidate           'review'     ranked in the queue, no badge — the pair shares
                                        CONTENT evidence (A.I.R.'s candidate net)
    otherwise              not written at all

Until 2026-09-23 the number here was a transcribed composite with a local 0.95
"suggested" line the docstring itself admitted was uncalibrated. `p_approve`
IS calibrated (A.I.R. refits it nightly on its human decisions and validates it
out of sample), so 0.80 here means what it means there. Whether A.I.R.'s
post<->post calibration transfers exactly to ticket->post is a measurement for
/api/diag/suggest-preview against the human accepts — the bar can move, but it
moves in ONE place, A.I.R.

CONTESTED IS A FLAG, NOT A RESOLUTION
-------------------------------------
When one live post is the best answer for more than one ticket, every one of
those suggestions is marked `contested=1` and a human decides. The scorer does
not arbitrate — it has no information the reviewer lacks. The DATABASE prevents
the only irreversible outcome (`uq_link_suggestions_affirmed_post`: one post,
at most one affirmed ticket), so a collision costs attention rather than data.

RE-RUNNING IS SAFE
------------------
A human decision is never overwritten. Rows with `status != 'pending'` are left
exactly as they are; only `pending` rows are refreshed, and a `pending` row whose
ticket has since found a better pairing is marked `superseded` rather than
deleted, so the history of what the matcher thought stays readable.

A RUN THAT CANNOT SCORE STOPS. If A.I.R. is unreachable, unconfigured, or serves
no calibrated model, `matcher.air_client.AirScorerError` propagates out of run().
"Nothing matched" and "nothing was scored" are different facts and the second
must never be written as the first.

    python -m matcher.suggest_links --dry-run
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time as _time
from datetime import datetime, timedelta, timezone
from typing import Optional

from db import db
from ingest import title_candidates as TC
from ingest.title_candidates import (
    candidate_window,
    linked_permalinks,
    matchable_orphans,
)
from matcher import air_client as AC
from matcher import ticket_adapter as TA
from web import vocab

# The Drive poster frame is fetched at this preview size (Drive's =sNNN). Large enough
# for a stable dHash (A.I.R. hashes at 9x8 after a LANCZOS resize), small on the wire.
ASSET_THUMB_SIZE = 640

# Per ticket, how many scored candidates to keep. Mirrors matcher/text_match.TOP_K
# so the review surface renders the same depth it always has.
# CANDIDATES KEPT PER TICKET. The reviewer meets ONE card at a time
# (screens-suggestions, oneAtATime), so a deeper pool costs nothing until they
# reject their way into it — and the queue list now ships only the best
# candidate, fetching the rest per ticket, so it costs no payload either.
#
# 🔴 25 -> 4 (operator, 2026-10-06), on a measured trade rather than a hunch.
#
# Backtest over 969 confirmed pairs, 907 scored. WHERE THE HUMAN'S POST LANDED,
# cumulative over the 564 tickets where it was found at all:
#     K=1   75.2%        K=5   89.2%
#     K=2   82.8%        K=10  93.6%
#     K=4   88.5%        K=25  100%
# So K=4 forgoes 65 of 564 findable truths (11.5%) and retains ~4 rows per
# ticket instead of ~13 — measured on production, 15,068 pending rows of which
# 13,738 (92.3%) were rank>0 fallbacks.
#
# WHY THAT COST IS CLOSE TO ZERO IN PRACTICE, which is the actual argument: the
# reviewer meets one card at a time and across 77 human affirms NOT ONE was a
# rank>0 row. Truth at rank 5-25 is unreachable whatever we retain, so the lost
# 65 are theoretical recall, not realised recall. It becomes a real cost only if
# the UI ever makes deep stepping practical, and then this constant is the
# single place to raise.
#
# WHY NOT A SCORE FLOOR, which was tried first and reverted: 62 of the 140
# tail truths scored UNDER 0.10, so a 0.10 floor would have deleted 62 confirmed
# human matches. A rank cap prices the trade visibly; a score floor hides the
# same trade behind a number that merely looks principled.
TOP_K = 4

# A winner must beat its OWN RUNNER-UP by this much (in p_approve), or the ticket
# is flagged `ambiguous`. Mirrors matcher/text_match.MARGIN_EXACT, which already
# requires the same separation for its highest tier — Pulse's own matcher has
# always treated "best by a hair" as different from "best".
#
# It matters here because caption containment SATURATES: a hook whose every token
# appears in two different captions scores the same against both, and the
# calibrated probability inherits that tie. Without this flag the tiebreak is
# `post_id` ascending — deterministic, and completely meaningless as evidence.
#
# The suggestion is still WRITTEN. Flagged, not suppressed: a human choosing
# between two candidates is the design, and hiding the ambiguity would just move
# the arbitrary choice from a reviewer to a sort key.
AMBIGUOUS_MARGIN = 0.10

# ONE home for the band vocabulary (ingest/predicates). These were defined here
# AND there, which is the drift this repo keeps paying for.
from ingest import predicates as _P  # noqa: E402
from ingest.predicates import (  # noqa: E402
    BAND_CONSIDERED,
    BAND_REVIEW,
    BAND_SUGGESTED,
)

# NOT EVERY TICKET EVERY NIGHT. The first full pass (2026-09-24) scored 1,015 tickets
# against ~5.9k A.I.R. posts each — 6M comparisons, an hour of A.I.R. time — and the
# answer for a ticket whose window closed months ago does not change from one night
# to the next. A ticket is re-scored when it has no pending proposal yet, when its
# date is recent enough that new posts can still land in its window, or when its
# proposals are older than RESCORE_AFTER_DAYS. A dry run (the diagnostic) scores
# everything it is asked for: measuring must never be throttled.
RECENT_TICKET_DAYS = 30
RESCORE_AFTER_DAYS = 7

# 🔴 A PASS MUST NOT START WHILE A HUMAN IS REVIEWING.
#
# The run's code-level guard (re-reading the linked set before the write) stops
# the damage from a pass that OVERLAPS a session. This stops the overlap itself,
# because the damage is not the only cost: a reviewer watching counts move under
# them cannot tell a bug from their own click.
#
# WHAT IT COST (2026-10-05): a pass started mid-session handed 14 already-affirmed
# tickets 32 fresh pending rows and re-offered 11 affirmed posts through 41 more.
# I had committed earlier the same day not to run heavy jobs during a session and
# did it anyway — which is exactly why this is a gate in the code rather than a
# note in a doc.
#
# `--force` still runs (the operator asking for it IS the authorisation), and a
# dry run never blocks, because measuring must never be gated.
REVIEWER_ACTIVE_MINUTES = 20


def enabled() -> bool:
    return (os.environ.get("SUGGEST_LINKS_ENABLED") or "").strip().lower() \
        in ("1", "true", "yes", "on")


def band_for(result: dict, tau: float) -> str | None:
    """A.I.R.'s result for one pair -> its band, or None when it is not worth writing.

    `tau` is served by A.I.R. with the result (its auto-link bar); `is_candidate`
    is A.I.R.'s content-evidence net. Neither number lives in this repo.
    """
    if result["p_approve"] >= tau:
        return BAND_SUGGESTED
    if result["is_candidate"]:
        return BAND_REVIEW
    return None


def _eff_platform(orphan) -> Optional[str]:
    """The ticket's platform, or None.

    🔴 `eff_platform` is an ALIAS (title_candidates: LOWER(COALESCE(platform,
    title_platform))), not a column, so a caller that selects `content.*` does
    NOT get it. This used to swallow that KeyError and return None, which
    silently disabled platform scoping for that caller — the backtest ran a whole
    883-pair pass on 2026-10-03 believing it measured the new behaviour and
    measured the old one. A missing alias is a CALLER BUG, not an absent value,
    so it is counted and announced rather than returned as None.
    """
    try:
        return orphan["eff_platform"]
    except (KeyError, IndexError, TypeError):
        global _EFF_PLATFORM_MISSING
        _EFF_PLATFORM_MISSING += 1
        if _EFF_PLATFORM_MISSING == 1:
            print("[suggest_links] WARNING: ticket rows carry no `eff_platform` alias — "
                  "platform scoping is NOT applying for this caller "
                  "(select LOWER(COALESCE(platform, title_platform)) AS eff_platform)",
                  file=sys.stderr, flush=True)
        return None


_EFF_PLATFORM_MISSING = 0


def asset_file_id(orphan) -> tuple[Optional[str], Optional[str]]:
    """The Drive FILE the ticket's asset lives in, or (None, reason).

    Measured 2026-09-24 over 1,040 unlinked complete tickets: 166 `source_drive_url`s
    are FOLDER links (a folder has no poster frame), and 57 of those tickets carry the
    actual file in `primary_asset_file_id`. So: the primary asset file id first, the
    ingest's `source_drive_file_id` second, a `/file/d/` url third; a folder link on
    its own is 'folder_only', not 'no_thumbnail'."""
    for col in ("primary_asset_file_id", "source_drive_file_id"):
        fid = _col(orphan, col)
        if fid:
            return str(fid), None
    url = _col(orphan, "source_drive_url")
    if not url:
        return None, "no_asset"
    from ingest import drive  # noqa: PLC0415
    if "/folders/" in url:
        return None, "folder_only"
    fid = drive.extract_file_id(url)
    return (fid, None) if fid else (None, "no_file_id")


def resolve_folder_asset(orphan, conn) -> tuple[Optional[str], Optional[str]]:
    """A ticket whose Drive link is a FOLDER: list it once, pick the primary asset the
    same way ingest/backfill_content does (largest video, else largest image), persist
    `primary_asset_file_id` / `asset_type` on the content row, return (file id, reason).

    88 of the first pass's 1,015 tickets were folder_only. Read-only against Drive;
    never raises (a Drive hiccup costs one ticket's image).

    🔴 IT RETURNS A REASON, because it used to return a bare None. A Drive
    OUTAGE was then indistinguishable from "this folder holds nothing usable":
    folder assets would silently stop resolving, the pass would report
    folder_only / no_thumbnail, and no counter anywhere would say Drive had
    broken. That is the shape of the five weeks in which the matcher's visual
    signal never fired and every surface read green.
    """
    url = _col(orphan, "source_drive_url")
    try:
        from ingest import drive  # noqa: PLC0415
        from ingest.backfill_content import classify_asset  # noqa: PLC0415
        fid = drive.extract_file_id(url) if url else None
        children = drive.list_folder_children(fid) if fid else []
        atype, primary = classify_asset(_col(orphan, "title"), children or [])
    except Exception as exc:  # noqa: BLE001
        return None, f"fetch_error:folder_list:{type(exc).__name__}"
    if not primary:
        return None, "folder_no_usable_asset"
    if conn is not None:
        conn.execute("UPDATE content SET asset_type = COALESCE(asset_type, ?), "
                     "primary_asset_file_id = COALESCE(primary_asset_file_id, ?) WHERE content_id = ?",
                     (atype, primary, orphan["content_id"]))
        conn.commit()
    return primary, None


def asset_image_b64(orphan, conn=None) -> tuple[Optional[str], Optional[str]]:
    """The ticket's Drive poster frame as base64, or (None, reason). Read-only,
    allowlist-gated inside drive.fetch_thumbnail, never raises. A ticket with no
    resolvable file is the common case (60 of 1,040 unlinked tickets had one on
    2026-09-24) and is a named reason, not a failure."""
    fid, why = asset_file_id(orphan)
    if not fid and why == "folder_only":
        # Keep the FOLDER's own reason — a Drive failure and an empty folder are
        # different facts and the stats must be able to tell them apart.
        fid, folder_why = resolve_folder_asset(orphan, conn)
        why = None if fid else (folder_why or "folder_only")
    if not fid:
        return None, why
    try:
        from ingest import drive  # noqa: PLC0415 — network path, run-time only
        import base64  # noqa: PLC0415
        got = drive.fetch_thumbnail(fid, size=ASSET_THUMB_SIZE)
    except Exception as exc:  # noqa: BLE001 — a Drive hiccup costs one ticket's image, never the run
        return None, f"fetch_error:{type(exc).__name__}"
    if not got:
        return None, "no_thumbnail"
    return base64.b64encode(got[0]).decode("ascii"), None


SCOPE_PORTFOLIO = "FounderHQ"   # A.I.R.'s portfolio name; the ticket pipeline is the FounderHQ team's
# How many ranked posts A.I.R. returns per ticket. TOP_K of them are kept; the rest
# make the runner-up / ambiguity call honest.
# A.I.R.'s DOCUMENTED MAXIMUM (it 400s above 200: "top_k must be 1..200").
#
# This was 25, against a median of 1,991 in-scope posts — we looked at 1.3% of
# the corpus A.I.R. had already selected and scored. Measured over the 131
# tickets whose truth never reached the pool: top_k=25 returned the true post
# for 38 of them, top_k=200 for 69. One request either way; no extra handoff.
MATCH_TOP_K = 200


def ticket_scope(orphan, back_days: int, fwd_days: int,
                 platform_scoped: bool = True) -> Optional[dict]:
    """The A.I.R. scope for one ticket: the portfolio, the publish window, and —
    since 2026-10-03 — the ticket's OWN platform. None when it has no date.

    WHY THIS CHANGED. It used to scan EVERY platform, on this reasoning
    (operator, 2026-09-24): "a cross-posted creative has a live post per platform
    and the ticket links to ALL of them, so the platform the ticket is filed
    under says where its first post is expected, not where its only post is."

    That premise was REVERSED on 2026-10-03: a ticket now links to exactly one
    post and leaves the pool (web/exclusivity.resolve_ticket). So the platform it
    is filed under IS where its only post goes, and scanning every platform just
    invites the wrong copy of the right creative.

    MEASURED, which is why this is a scope change and not a guess:
      * 123 of 498 backtest cases picked a post in the SAME LINEAGE as the
        human's answer but a different post — the right creative, wrong platform.
        That is the whole gap between 51.0% exact and 66.3% right-creative.
      * 1,288 of 1,293 matchable tickets (99.6%) have a known platform.
      * 889 of 899 human-confirmed pairs (98.9%) link a post on the ticket's OWN
        platform. Only 10 do not.

    This is CANDIDATE GENERATION, not scoring — the same kind of decision as the
    publish window, the portfolio and the already-linked exclusion. p_approve and
    A.I.R.'s bands are untouched, so ONE CONFIDENCE NUMBER still holds. And
    A.I.R. does the narrowing itself: `scope.platforms` is its own documented
    contract, so Pulse keeps no copy of the corpus and no second opinion about
    what is in scope.

    `platform_scoped=False` is the FALLBACK, for the 1.1%: when a platform-scoped
    scan finds nothing, scan_ticket retries unscoped rather than abandoning a
    ticket whose post genuinely lives on another platform.
    """
    window = candidate_window(_col(orphan, "date_done"), _col(orphan, "title_month"),
                              back_days, fwd_days)
    if window is None:
        return None
    scope = {"portfolio": SCOPE_PORTFOLIO,
             "published_from": window[0], "published_to": window[1]}
    if platform_scoped:
        code = AC.PLATFORM_CODE.get((_eff_platform(orphan) or "").strip().lower())
        if code:
            # A.I.R.'s own key, uppercase codes, non-empty list (matcher_score_api).
            scope["platforms"] = [code]
    return scope


def _col(row, key):
    try:
        return row[key]
    except (KeyError, IndexError, TypeError):
        return None


def scan_ticket(conn, orphan, linked: set,
                back_days: int = TC.WINDOW_BACK_DAYS,
                fwd_days: int = TC.WINDOW_FWD_DAYS) -> dict:
    """EVERYTHING one ticket produced — the banded winners AND the evidence for
    why it produced nothing.

    The draft (hook, poster frame, duration, format, tags) goes to A.I.R. with a
    SCOPE; A.I.R. selects every post of every handle in the portfolio inside the
    window from ITS OWN dataset, scores them all, and returns the ranked top. This
    repo reads no posts table for candidates (operator, 2026-09-24).

    Three unrelated failures stay separate, because they need three fixes:

        the ticket carried no usable text or image       -> usable=False + reason
        A.I.R. found no posts at all in the scope         -> candidates == 0
        posts WERE scored and A.I.R. admitted none        -> candidates > 0, scored == []

    `best` is the highest-p_approve post REGARDLESS of band — the number that says
    whether the scorer was close or nowhere.
    """
    image, image_reason = asset_image_b64(orphan, conn)
    t = TA.from_ticket(orphan, image_b64=image)
    out: dict = {
        "content_id": orphan["content_id"],
        "usable": t["side"] is not None,
        "reason": None if t["side"] is not None else "no_title_text",
        "text_source": t["text_source"],
        "ticket_tokens": None,   # A.I.R.'s count, once probed
        "asset_image": image is not None,
        "asset_image_reason": image_reason,   # no_asset | no_thumbnail | fetch_error:* | None
        "scope": None,
        "candidates": 0,         # posts A.I.R. selected and scored for this ticket
        "admitted": 0,           # ...of which its candidate net admitted
        "truncated": False,      # A.I.R. hit its per-request candidate cap for this window
        "already_linked": 0,     # ranked posts another ticket already carries (excluded)
        "unresolved": 0,         # kept for the stats shape; corpus posts are always A.I.R.'s own
        "resolved": 0,
        "air": None,             # {"tau", "model_version", "build", ...} for this scan
        "scored": [],
        "best": None,            # (p_approve, breakdown, AirPost) or None
        "_best_rank": None,      # private: (p_approve, unified score, caption_len)
    }
    if not out["usable"]:
        return out
    # 🔴 THE [POD] SLATE REFUSAL IS GONE (2026-10-05, operator).
    #
    # This refused any podcast ticket with no parsed hook and no image — a slate
    # card like "[Podcast] - 2026-05-15 | My First Million" — on the reasoning
    # that the only text reaching the scorer is the show name, so it would match
    # any post from that show.
    #
    # Two things changed. First, the operator's point: a podcast ticket can still
    # pertain to a real social post, and refusing outright guarantees ZERO
    # coverage for 52 complete, unlinked tickets on an assumed definition of what
    # those tickets are. Second, the risk this was guarding changed shape — the
    # sub-bar tail is retained now, so a weak show-name match lands in
    # `considered` (reachable, claims nothing) instead of becoming a false claim.
    #
    # MEASURED, and the honest version of it: there are only TWO podcast-platform
    # pairs in the whole confirmed-pair set and one is a slate, so there is NO
    # statistical basis to judge accuracy on this class either way. That one case
    # found no truth in its pool and also manufactured no false above-tau claim.
    # So this is a COVERAGE decision taken knowingly, not an accuracy finding —
    # and the band tiers are what keep a weak match from reading as a strong one.
    #
    # A.I.R.'s OWN usability floor still applies below (min_caption_tokens): a
    # ticket it cannot score is still not scored. This removes OUR extra refusal,
    # not A.I.R.'s.
    scope = ticket_scope(orphan, back_days, fwd_days)
    out["scope"] = scope
    if scope is None:
        return out                       # no date, no month: nothing to window on
    probe, results, meta = TA.match_ticket(orphan, scope, image_b64=image, top_k=MATCH_TOP_K)
    # THE 1.1% FALLBACK. 889 of 899 human-confirmed pairs link a post on the
    # ticket's own platform; ten do not (7 FB->IG, 3 TikTok->IG). A ticket whose
    # post genuinely lives elsewhere must not become unmatchable just because we
    # narrowed the scope, so an EMPTY platform-scoped scan retries across every
    # platform — the old behaviour, now the exception rather than the rule.
    if scope.get("platforms") and not results:
        wide = ticket_scope(orphan, back_days, fwd_days, platform_scoped=False)
        probe, results, meta = TA.match_ticket(orphan, wide, image_b64=image,
                                               top_k=MATCH_TOP_K)
        out["scope"] = wide
        out["platform_fallback"] = True
    out["air"] = meta
    out["ticket_tokens"] = (probe.get("a") or {}).get("caption_tokens")
    usable, reason = TA.usability(probe, meta["min_caption_tokens"])
    if not usable:
        out.update(usable=False, reason=reason)
        return out
    out["candidates"] = int(meta.get("candidates_total") or 0)
    out["admitted"] = int(meta.get("admitted") or 0)
    out["truncated"] = bool(meta.get("truncated"))
    from web.api import post_key  # noqa: PLC0415 — the same key linked_permalinks uses
    scored = []
    for post, res in results:
        if post.permalink and (post.permalink in linked or (post_key(post.permalink) or post.permalink) in linked):
            out["already_linked"] += 1
            continue
        out["resolved"] += 1
        p = res["p_approve"]
        bd = dict(res["breakdown"] or {})
        bd.update(p_approve=p, unified=res["score"], is_candidate=res["is_candidate"],
                  signals_available=res["signals_available"], text_source=t["text_source"],
                  tau=meta["tau"], air_model_version=meta["model_version"], air_build=meta["build"],
                  # The post as A.I.R. identifies it — the queue renders from here, since
                  # an A.I.R. post need not exist in any local table.
                  post={"caption": post.caption, "platform": post.platform, "handle": post.handle,
                        "published_at": post.published_at, "native_post_id": post.native_post_id,
                        "post_type": post.post_type, "air_id": post.air_id,
                        # The post's own image, so the reviewer can COMPARE rather
                        # than read two captions and guess.
                        "thumbnail_url": post.thumbnail_url})
        rank = (p, res["score"] or 0.0, len(post.caption or ""))
        if out["best"] is None or rank > out["_best_rank"]:
            out["best"] = (p, bd, post)
            out["_best_rank"] = rank
        # 🔴 NO DISCARD. This was `if b is None: continue` — every candidate below
        # A.I.R.'s own evidence bar was deleted before a human could ever see it.
        # Measured over 832 confirmed pairs (2026-10-04): that one line was the
        # largest single source of error in the matcher.
        #
        #     the human's post reachable at all   46.4%  ->  72.7%
        #     ...and ranked first                 40.9%  ->  43.4%
        #
        # It is not a recall-for-precision trade: rank-1 accuracy ROSE. There
        # were tickets where the true post was A.I.R.'s RANK-1 result and we
        # deleted it because p_approve < tau and is_candidate was false.
        #
        # A.I.R.'s cuts are untouched — suggested/review are still exactly tau
        # and is_candidate. `considered` is our retention tier and claims
        # nothing; the UI's default tabs filter on the other two.
        scored.append((p, band_for(res, meta["tau"]) or BAND_CONSIDERED, post, bd))
    scored.sort(key=lambda r: (-r[0], r[2].post_id))
    out["scored"] = scored[:TOP_K]
    return out


def score_ticket(conn, orphan, linked: set,
                 back_days: int = TC.WINDOW_BACK_DAYS,
                 fwd_days: int = TC.WINDOW_FWD_DAYS) -> list:
    """Scored candidates for ONE ticket, best first, band-worthy only.

    The window is a parameter so the same scorer can be run at two widths and
    the winners compared — see /api/diag/suggest-preview.
    """
    return scan_ticket(conn, orphan, linked, back_days, fwd_days)["scored"]


def run(dry_run: bool = False, limit: int | None = None,
        statuses=vocab.SCOPE_PILOT,
        back_days: int = TC.WINDOW_BACK_DAYS,
        fwd_days: int = TC.WINDOW_FWD_DAYS,
        on_scan=None, force: bool = False,
        require_asset: bool = False, content_ids: set | None = None) -> dict:
    """Score the pilot population and write suggestions. Returns a stats dict.

    `on_scan(orphan_row, scan_dict)` is called ONCE per ticket, with the result
    of scan_ticket(). It exists so a reader (/api/diag/suggest-preview) can
    render the pairs and the near-misses from THIS pass instead of scoring the
    whole corpus a second and third time — the preview took 31-39s in production
    precisely because it did. It cannot influence the run: the callback's return
    value is discarded, and an exception from it is the caller's problem.
    """
    stats: dict = {"dry_run": dry_run, "force": force, "scope": list(statuses), "tickets": 0,
                   "tickets_scored": 0, "tickets_abstained": 0,
                   "tickets_no_candidate": 0,
                   # The split of tickets_no_candidate, which on its own cannot
                   # distinguish "the window was empty" from "we scored them and
                   # they all lost". Those two always sum to it.
                   "tickets_no_candidates_in_window": 0,
                   "tickets_none_admitted": 0,
                   "unusable_reasons": {},
                   "unresolved_refs": 0,
                   # What travelled: tickets that carried a Drive poster frame, why the
                   # others did not, and how many candidates A.I.R. scored from its own row.
                   "tickets_with_asset_image": 0, "asset_image_reasons": {},
                   "candidates_scored": 0, "candidates_resolved_by_air": 0,
                   "already_linked_excluded": 0, "tickets_truncated": 0,
                   "tickets_skipped_fresh": 0,
                   # Per-band tallies, keyed off the ONE band vocabulary so a new
                   # tier cannot KeyError the run (BAND_CONSIDERED did, 2026-10-04).
                   **{b: 0 for b in _P.BANDS},
                   "contested_posts": 0, "contested_rows": 0,
                   "platform_fallbacks": 0,
                   "ambiguous_tickets": 0, "ambiguous_margin": AMBIGUOUS_MARGIN,
                   "written": 0, "preserved_decisions": 0, "superseded": 0,
                   # Rows discarded because a human finished that ticket/post
                   # while this pass was still scoring.
                   "dropped_raced_reviewer": 0,
                   # A.I.R.'s bands, as served on this run (None until a ticket is scored).
                   "tau": None, "air_model_version": None, "air_build": None,
                   "window": {"back_days": back_days, "fwd_days": fwd_days},
                   "skipped": None}
    if not dry_run and not enabled():
        stats["skipped"] = "SUGGEST_LINKS_ENABLED is not set"
        print("[suggest_links] SUGGEST_LINKS_ENABLED is not set — skipping.")
        return stats

    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    run_id = f"suggest:{now}"
    conn = db.get_connection()
    try:
        orphans = matchable_orphans(conn, statuses)
        # TARGETING. Scoring is not free — each ticket is one A.I.R. corpus match
        # over ~196k posts — and a large slice of the population cannot produce a
        # result no matter how good the scorer is. Measured over the unlinked
        # `complete` population on 2026-09-30:
        #
        #   has a Drive asset        172   the visual signal applies; 24 of 25
        #                                  above-tau results in the 150-ticket
        #                                  sample came from this cohort
        #   hook but no asset      1,018   text-only, weaker
        #   neither                   98   cannot be matched by anything
        #   (podcast, no asset)      134   refused as pod_slate downstream anyway
        #
        # `require_asset` runs the first cohort only. `content_ids` scores an
        # explicit set, for resuming or for a targeted re-run.
        if content_ids is not None:
            orphans = [o for o in orphans if o["content_id"] in content_ids]
        if require_asset:
            def _has_asset(o) -> bool:
                return any((_col(o, c) or "") for c in
                           ("primary_asset_file_id", "source_drive_file_id", "source_drive_url"))
            orphans = [o for o in orphans if _has_asset(o)]
        stats["targeted"] = {"require_asset": require_asset,
                             "content_ids": (len(content_ids) if content_ids is not None else None)}
        keep_ids: set = set()      # pending rows of tickets skipped as fresh: never superseded
        # force=True re-scores EVERY in-scope ticket, ignoring the freshness
        # gate. The gate exists because the answer for a ticket whose window
        # closed months ago does not change from one night to the next — true
        # while the SCORER is unchanged, and false the moment it improves.
        #
        # It became false on 2026-09-30: Drive credentials came online and the
        # visual signal began contributing for the first time. Every existing
        # proposal had been scored blind, and all 403 of them were inside
        # RESCORE_AFTER_DAYS, so a normal run would have skipped the entire
        # corpus and the improvement would have reached nothing.
        #
        # Use it after a scorer or signal change, not on the nightly tick.
        if not dry_run and not force:
            # Is a human mid-session? A decision in the last
            # REVIEWER_ACTIVE_MINUTES says yes.
            cutoff_live = (datetime.now(timezone.utc)
                           - timedelta(minutes=REVIEWER_ACTIVE_MINUTES)).isoformat()
            live = conn.execute(
                "SELECT COUNT(*), MAX(decided_at) FROM link_suggestions "
                "WHERE decided_by LIKE '%@%' AND decided_at > ?", (cutoff_live,)
            ).fetchone()
            if live and live[0]:
                stats["skipped"] = (
                    f"a human decided {live[0]} suggestion(s) in the last "
                    f"{REVIEWER_ACTIVE_MINUTES} minutes (most recent {live[1]}); "
                    f"refusing to run a pass under an active reviewer. Re-run with "
                    f"--force if that is what you intend.")
                print(f"[suggest_links] {stats['skipped']}", flush=True)
                return stats

            newest = {r[0]: r[1] for r in conn.execute(
                "SELECT content_id, MAX(proposed_at) FROM link_suggestions WHERE status = 'pending' GROUP BY 1")}
            cutoff_recent = (datetime.now(timezone.utc) - timedelta(days=RECENT_TICKET_DAYS)).date().isoformat()
            cutoff_stale = (datetime.now(timezone.utc) - timedelta(days=RESCORE_AFTER_DAYS)).isoformat()
            due = []
            for o in orphans:
                last = newest.get(o["content_id"])
                recent = (o["date_done"] or "") >= cutoff_recent
                if last is None or recent or last < cutoff_stale:
                    due.append(o)
                else:
                    stats["tickets_skipped_fresh"] += 1
                    keep_ids.update(r[0] for r in conn.execute(
                        "SELECT suggestion_id FROM link_suggestions WHERE content_id = ? AND status = 'pending'",
                        (o["content_id"],)))
            orphans = due
        if limit:
            orphans = orphans[:limit]
        stats["tickets"] = len(orphans)
        linked = linked_permalinks(conn)
        print(f"[suggest_links] scoring {len(orphans)} ticket(s) at scope "
              f"{tuple(statuses)}" + ("  [FORCE: freshness gate bypassed]" if force else ""))

        rows = []
        for o in orphans:
            scan = scan_ticket(conn, o, linked, back_days, fwd_days)
            if scan.get("platform_fallback"):
                stats["platform_fallbacks"] += 1
            if on_scan is not None:
                on_scan(o, scan)
            if scan["air"]:
                stats["tau"] = scan["air"]["tau"]
                stats["air_model_version"] = scan["air"]["model_version"]
                stats["air_build"] = scan["air"]["build"]
            stats["unresolved_refs"] += scan["unresolved"]
            if scan["asset_image"]:
                stats["tickets_with_asset_image"] += 1
            elif scan["asset_image_reason"]:
                stats["asset_image_reasons"][scan["asset_image_reason"]] = \
                    stats["asset_image_reasons"].get(scan["asset_image_reason"], 0) + 1
            stats["candidates_scored"] += scan["candidates"]
            stats["candidates_resolved_by_air"] += scan["resolved"]
            stats["already_linked_excluded"] += scan["already_linked"]
            stats["tickets_truncated"] += 1 if scan["truncated"] else 0
            scored = scan["scored"]
            if not scored:
                # THREE failures, three fixes. See scan_ticket's docstring for
                # why collapsing the last two made the first real batch unreadable.
                if not scan["usable"]:
                    stats["tickets_abstained"] += 1
                    why = scan["reason"] or "unusable"
                    stats["unusable_reasons"][why] = \
                        stats["unusable_reasons"].get(why, 0) + 1
                else:
                    stats["tickets_no_candidate"] += 1
                    if not scan["candidates"]:
                        stats["tickets_no_candidates_in_window"] += 1
                    else:
                        stats["tickets_none_admitted"] += 1
                continue
            stats["tickets_scored"] += 1
            # NONE ADMITTED keeps its original meaning: A.I.R. scored posts and its
            # own net (tau / is_candidate) admitted none of them. `scored` is no
            # longer empty in that case — the long tail is retained as
            # `considered` — so the fact is now read off the BANDS, which is what
            # it always described.
            if not any(b in _P.BANDS_DEFAULT_QUEUE for _, b, _, _ in scored):
                stats["tickets_none_admitted"] += 1
            # Did the winner actually separate from the field?
            top = scored[0][0]
            runner = scored[1] if len(scored) > 1 else None
            ambiguous = bool(runner and (top - runner[0]) < AMBIGUOUS_MARGIN)
            if ambiguous:
                stats["ambiguous_tickets"] += 1
            for rank, (s, b, cand, bd) in enumerate(scored):
                stats[b] += 1
                rows.append({
                    "suggestion_id": f"{o['content_id']}::{cand.post_id}",
                    "content_id": o["content_id"],
                    "post_id": cand.post_id,
                    "post_key": None,
                    "permalink": cand.permalink,
                    "score": round(s, 4),
                    "band": b,
                    "breakdown": json.dumps(bd, sort_keys=True, default=str),
                    "rank": rank,
                    "ambiguous": 1 if (ambiguous and rank == 0) else 0,
                    "runner_up_score": (round(runner[0], 4)
                                        if (runner and rank == 0) else None),
                    "runner_up_post_id": (runner[2].post_id
                                          if (runner and rank == 0) else None),
                    "proposed_at": now,
                    "generated_by": run_id,
                })

        # CONTESTED: one live post proposed for more than one ticket. Computed
        # over the whole batch, because a collision is only visible once every
        # ticket has been scored.
        # 🔴 ONLY CLAIMS COLLIDE. `contested` means "another ticket is queued
        # behind this card, so a reject has somewhere to go" — which says nothing
        # about a `considered` row, because a considered row does not claim the
        # post and web/exclusivity (CLAIMING_BANDS) does not arbitrate it. Before
        # this restriction, lifting the band discard made every row of every
        # ticket contested — 4 of 4 in the fixture — which is noise, not a flag.
        counts: dict = {}
        for r in rows:
            if r["band"] not in _P.BANDS_DEFAULT_QUEUE:
                continue
            counts[r["post_id"]] = counts.get(r["post_id"], 0) + 1
        contested = {pid for pid, n in counts.items() if n > 1}
        stats["contested_posts"] = len(contested)
        for r in rows:
            r["contested"] = (1 if (r["post_id"] in contested
                                    and r["band"] in _P.BANDS_DEFAULT_QUEUE) else 0)
            stats["contested_rows"] += r["contested"]

        if dry_run:
            return stats

        # 🔴 A PASS MUST NOT RACE A REVIEWER.
        #
        # `orphans` and `linked` are read at the START of the run, and a full pass
        # takes ~15 minutes. Anything a human links in that window is still in the
        # orphan list, so the pass happily proposes for a ticket that is now
        # finished and re-offers a post that is now claimed.
        #
        # Measured on 2026-10-05, when a pass I started overlapped the operator's
        # review session: 14 affirmed tickets were handed 32 fresh pending rows,
        # and 11 affirmed posts were re-offered by 41 rows. No card in the default
        # queue was affected (exclusivity arbitrates claims at the end) but the
        # "below the bar" view could have double-linked a post.
        #
        # So the linked set is RE-READ here, immediately before writing, and rows
        # for work that finished mid-run are dropped. This is cheap — one query —
        # and it is the only point at which the pass can see what happened while
        # it was thinking.
        from web.api import post_key as _pk  # noqa: PLC0415 — same key as linked_permalinks
        linked_now = linked_permalinks(conn)
        done_now = {r[0] for r in conn.execute(
            "SELECT DISTINCT content_id FROM posts "
            "WHERE source = 'clickup' AND permalink IS NOT NULL")}
        before = len(rows)
        rows = [r for r in rows
                if r["content_id"] not in done_now
                and (r["permalink"] or "") not in linked_now
                and (_pk(r["permalink"] or "") or r["permalink"] or "") not in linked_now]
        stats["dropped_raced_reviewer"] = before - len(rows)
        if stats["dropped_raced_reviewer"]:
            print(f"[suggest_links] dropped {stats['dropped_raced_reviewer']} row(s) for "
                  f"tickets or posts a human resolved WHILE this pass ran", flush=True)

        for r in rows:
            # A HUMAN DECISION IS NEVER OVERWRITTEN. The WHERE clause on the
            # UPDATE half is what makes re-running safe on a table that carries
            # human judgement.
            cur = conn.execute(
                """
                INSERT INTO link_suggestions
                  (suggestion_id, content_id, post_id, post_key, permalink, score,
                   band, breakdown, contested, ambiguous, runner_up_score,
                   runner_up_post_id, rank, status, proposed_at, generated_by)
                VALUES
                  (:suggestion_id, :content_id, :post_id, :post_key, :permalink,
                   :score, :band, :breakdown, :contested, :ambiguous,
                   :runner_up_score, :runner_up_post_id, :rank, 'pending',
                   :proposed_at, :generated_by)
                ON CONFLICT(content_id, post_id) DO UPDATE SET
                   score        = excluded.score,
                   band         = excluded.band,
                   breakdown    = excluded.breakdown,
                   contested    = excluded.contested,
                   ambiguous         = excluded.ambiguous,
                   runner_up_score   = excluded.runner_up_score,
                   runner_up_post_id = excluded.runner_up_post_id,
                   rank         = excluded.rank,
                   permalink    = excluded.permalink,
                   proposed_at  = excluded.proposed_at,
                   generated_by = excluded.generated_by
                 WHERE link_suggestions.status = 'pending'
                """,
                r,
            )
            stats["written"] += cur.rowcount if cur.rowcount > 0 else 0

        # Pending rows this run did NOT re-propose: the matcher no longer
        # believes them. Marked, not deleted — what the matcher used to think is
        # evidence when a human disagrees with what it thinks now.
        #
        # 🔴 ONLY FOR TICKETS THIS RUN ACTUALLY SCORED. This used to sweep EVERY
        # pending row in the table, which silently equated "not re-proposed" with
        # "not looked at". Those are different, and the gap is every ticket the
        # run never considered:
        #
        #   * `limit` truncates `orphans` AFTER keep_ids is built, so a bounded
        #     run superseded the proposals of every due-but-truncated ticket;
        #   * a scope-restricted run (statuses=("complete",)) would do the same
        #     to every pending row belonging to a ticket outside that scope.
        #
        # Measured 2026-09-30: a limit=100 run over a due set of ~944 wiped 207
        # pending rows across 59 tickets it never scored — including six with
        # p_approve at or above tau (0.950, 0.949, 0.937, 0.924, 0.894), which
        # were the strongest items in the review queue. Re-scanning one of them
        # immediately afterwards returned admitted=25, best p_approve=0.9391:
        # the matcher believed it all along and had simply never been asked.
        #
        # The rows were restored. The rule that prevents a repeat is that a run
        # may only retire a belief it actually re-evaluated.
        considered = {o["content_id"] for o in orphans}
        fresh = {r["suggestion_id"] for r in rows} | keep_ids
        stale = [x[0] for x in conn.execute(
            "SELECT suggestion_id, content_id FROM link_suggestions WHERE status = 'pending'")
            if x[1] in considered and x[0] not in fresh]
        if stale:
            conn.executemany(
                "UPDATE link_suggestions SET status = 'superseded', decided_at = ? "
                "WHERE suggestion_id = ? AND status = 'pending'",
                [(now, sid) for sid in stale])
            stats["superseded"] = len(stale)

        stats["preserved_decisions"] = conn.execute(
            "SELECT COUNT(*) FROM link_suggestions WHERE status IN "
            "('affirmed', 'rejected')").fetchone()[0]

        # ONE POST, ONE TICKET (web/exclusivity). Candidate generation stays
        # generous — the pass scores every plausible pairing — but a reviewer is
        # asked about a post ONCE, on its best open ticket. The losers become
        # `held`: kept, because that is the re-route path when the winner is
        # rejected, not discarded work.
        #
        # INSIDE the transaction deliberately. This first sat after the stats
        # printout, which is below `finally: conn.close()` — it would have raised
        # on a closed connection the first time a real pass ran.
        from web import exclusivity as EX  # noqa: PLC0415

        # SCOPED to the posts this pass actually wrote. Rebalancing the whole
        # table would let a narrow pass (a --limit run, or one scoped to a few
        # tickets) reshuffle queues it never examined — the same error class as
        # the supersede incident of 2026-09-30, which retired 207 rows across 59
        # tickets that were never scored.
        bal = EX.rebalance(conn, post_ids={r["post_id"] for r in rows}, commit=False)
        stats["exclusivity"] = bal
        print(f"[suggest_links] one-post-one-ticket: {bal['posts']} posts, "
              f"{bal['promoted']} visible, {bal['held']} held behind a better claim, "
              f"{bal['retired_claimed']} retired (post already linked), "
              f"{bal['retired_ticket_linked']} retired (ticket already linked)")
        conn.commit()
    finally:
        conn.close()

    print("=" * 64)
    print(f"[suggest_links] tickets        : {stats['tickets']} (skipped as fresh: {stats['tickets_skipped_fresh']})")
    print(f"[suggest_links] scored         : {stats['tickets_scored']}")
    print(f"[suggest_links] unusable ticket: {stats['tickets_abstained']} "
          f"{stats['unusable_reasons'] or ''}")
    print(f"[suggest_links] no candidate   : {stats['tickets_no_candidate']} "
          f"(empty window {stats['tickets_no_candidates_in_window']}, "
          f"none admitted {stats['tickets_none_admitted']})")
    print(f"[suggest_links] A.I.R. model {stats['air_model_version']} build {stats['air_build']}"
          f" (posts scored {stats['candidates_scored']}, ranked returned "
          f"{stats['candidates_resolved_by_air']}, already-linked excluded {stats['already_linked_excluded']})")
    print(f"[suggest_links] tickets with a Drive poster frame: {stats['tickets_with_asset_image']} "
          f"{stats['asset_image_reasons'] or ''}")
    print(f"[suggest_links] suggested (p_approve >= tau {stats['tau']}): {stats['suggested']}")
    print(f"[suggest_links] review    (A.I.R. candidate net): {stats['review']}")
    print(f"[suggest_links] platform-scoped to the ticket's own platform; "
          f"all-platform fallbacks: {stats['platform_fallbacks']}")
    print(f"[suggest_links] contested posts: {stats['contested_posts']} "
          f"({stats['contested_rows']} rows flagged)")
    print(f"[suggest_links] ambiguous      : {stats['ambiguous_tickets']} "
          f"(winner within {AMBIGUOUS_MARGIN} of its own runner-up)")
    print(f"[suggest_links] human decisions preserved: {stats['preserved_decisions']}")
    print("=" * 64)
    return stats


def _checkpoint_dir():
    from pathlib import Path as _Path
    d = _Path(os.environ.get("DATA_DIR") or "/data")
    return d if d.is_dir() else _Path(".")


def _assert_scoring_is_sane(orphans, statuses) -> dict:
    """REFUSE TO SCORE what cannot be scored correctly.

    On 2026-10-03 an 883-pair BACKTEST completed, printed a full result, and had
    measured nothing: the graded rows lacked the `eff_platform` alias, so
    platform scoping silently did not apply. A re-score reads tickets through a
    different entry point and could lose the same column the same way — and a
    silently unscoped re-score would write 3,000+ proposals from the WRONG
    candidate pool, which is far more expensive than a bad measurement.

    So the same gates run here, before any writing, and they RAISE.
    """
    if not orphans:
        raise RuntimeError(
            f"no matchable tickets for scope {tuple(statuses)} — nothing to score. "
            "A zero-ticket pass must not be reported as a completed one.")
    sample = orphans[: min(25, len(orphans))]
    if "eff_platform" not in sample[0].keys():
        raise RuntimeError(
            "ticket rows carry no `eff_platform` alias — platform scoping cannot "
            "apply and this pass would score against every platform while "
            "reporting otherwise. Refusing to score.")
    before = _EFF_PLATFORM_MISSING
    scoped = sum(1 for o in sample
                 if (ticket_scope(o, TC.WINDOW_BACK_DAYS, TC.WINDOW_FWD_DAYS) or {}).get("platforms"))
    if _EFF_PLATFORM_MISSING != before:
        raise RuntimeError("ticket_scope reported a missing eff_platform alias — "
                           "the ticket row shape is wrong. Refusing to score.")
    with_plat = sum(1 for o in sample if (_col(o, "eff_platform") or "").strip())
    if with_plat and not scoped:
        raise RuntimeError(
            f"{with_plat} of {len(sample)} sampled tickets have a platform, yet NONE "
            "produced scope.platforms. Scoping is silently not applying; refusing "
            "to score.")
    return {"gate_sampled": len(sample), "gate_with_platform": with_plat,
            "gate_scoped": scoped}


def run_chunked(chunk_size: int = 20, statuses=vocab.SCOPE_PILOT,
                force: bool = False, require_asset: bool = False,
                resume: bool = True, checkpoint: str | None = None,
                back_days: int = TC.WINDOW_BACK_DAYS,
                fwd_days: int = TC.WINDOW_FWD_DAYS) -> dict:
    """Run the pass in committed chunks, so a long pass banks progress as it goes.

    WHY. A full `complete`-scope pass is ~1,258 tickets and about an hour, and
    run() writes NOTHING until the whole scan loop finishes — it collects rows,
    computes `contested` across all of them, and only then writes. That deferral
    is deliberate (a collision is invisible until every ticket is scored) but it
    makes the pass ALL-OR-NOTHING: on 2026-09-30 an ssh session dropped ~45
    minutes into a full run and the entire pass was lost with the database
    untouched at baseline.

    This drives the SAME run() in slices. Each slice writes and commits through
    the proven path, so a dropped connection costs one chunk instead of the run.
    The checkpoint records completed content_ids on the volume, so resume=True
    continues rather than re-scoring what is already done.

    WHAT CHUNKING COSTS. `contested` is computed within a chunk, so a collision
    between two tickets in DIFFERENT chunks is not flagged. That is a reviewer
    HINT, not a correctness gate — `claimed_by_other_ticket` still runs at
    accept time, and that is the guard that actually stops two tickets owning
    one post. Worth knowing; not worth serialising an hour of work to avoid.

    Supersede stays correct per chunk: since the scoping fix it retires only
    tickets a run actually scored, and a chunk scores exactly its own slice.
    """
    import json as _json
    from pathlib import Path as _Path

    cp = _Path(checkpoint) if checkpoint else (_checkpoint_dir() / "suggest_links_progress.json")
    # 🔴 A CHECKPOINT IS ONLY VALID FOR THE CONFIG THAT PRODUCED IT. "done" means
    # "scored under THESE parameters". Resuming a require_asset=True checkpoint
    # with require_asset=False, or a different status scope, would mark tickets
    # complete that this configuration never looked at — the same
    # not-re-proposed-vs-not-looked-at confusion that cost 207 rows earlier
    # today, arriving by a different door. So the config is fenced: a mismatch
    # starts clean and SAYS SO rather than silently inheriting.
    cfg = {"statuses": sorted(statuses), "force": bool(force),
           "require_asset": bool(require_asset),
           "back_days": back_days, "fwd_days": fwd_days}
    done: set = set()
    checkpoint_note = None
    if resume and cp.is_file():
        try:
            raw = _json.loads(cp.read_text())
            if raw.get("config") == cfg:
                done = set(raw.get("done") or [])
            else:
                checkpoint_note = ("ignored a checkpoint written under a different "
                                   "config; starting clean")
        except Exception:  # noqa: BLE001 — a corrupt checkpoint must never block a run
            checkpoint_note = "checkpoint unreadable; starting clean"

    conn = db.get_connection()
    try:
        orphans = matchable_orphans(conn, statuses)
    finally:
        conn.close()
    ids = [o["content_id"] for o in orphans]
    if require_asset:
        keep = {o["content_id"] for o in orphans
                if any((_col(o, c) or "") for c in
                       ("primary_asset_file_id", "source_drive_file_id", "source_drive_url"))}
        ids = [i for i in ids if i in keep]
    todo = [i for i in ids if i not in done]
    gates = _assert_scoring_is_sane(orphans, statuses)

    total = {"chunks": 0, "tickets": 0, "written": 0, "superseded": 0,
             **{b: 0 for b in _P.BANDS}, "tickets_with_asset_image": 0,
             "resumed_from": len(done), "remaining_at_start": len(todo),
             "in_scope": len(ids), "chunk_size": chunk_size, "checkpoint": str(cp),
             "config": cfg, "checkpoint_note": checkpoint_note,
             # A run whose checkpoint stopped persisting is still doing useful
             # work, but it is no longer resumable — that has to be visible in
             # the result, not only in a stderr line nobody reads.
             "checkpoint_write_failures": 0,
             # Provenance travels WITH the counts, so a reader never has to ask
             # whether the pass exercised what it claims to have exercised.
             **gates}
    print(f"[suggest_links] chunked pass: {len(todo)} to do of {len(ids)} in scope, "
          f"chunk_size={chunk_size}, resumed_from={len(done)}"
          + (f" | {checkpoint_note}" if checkpoint_note else ""), flush=True)
    for i in range(0, len(todo), chunk_size):
        batch = set(todo[i:i + chunk_size])
        # Announce BEFORE the work: a chunk that dies mid-flight then leaves a
        # "starting" line with no matching "done" line, which distinguishes a
        # hung chunk from a process that vanished between chunks.
        print(f"[suggest_links] chunk {total['chunks'] + 1} starting "
              f"({len(batch)} tickets)...", flush=True)
        # PER-TICKET HEARTBEAT. A chunk of 50 at a few seconds each is minutes of
        # silence, in which a hung A.I.R. call looks exactly like steady work.
        # run() already calls on_scan once per ticket; using it turns "is it
        # stuck?" into a question the log answers.
        _seen = {"n": 0, "t0": _time.time()}
        # Same rule as the backtest: a stuck pass has already failed, and holding
        # IO on a network volume is how a background job takes down the queue.
        from ingest.progress import StallWatchdog  # noqa: PLC0415

        _dog = StallWatchdog(float(os.environ.get("SUGGEST_STALL_S") or 300),
                             "suggest_links")

        def _beat(orphan, scan, _tot=total, _seen=_seen, _n=len(batch)):
            _dog.beat()
            _seen["n"] += 1
            el = _time.time() - _seen["t0"]
            print(f"[suggest_links]   {_seen['n']}/{_n} in chunk "
                  f"{_tot['chunks'] + 1} | {_col(orphan, 'content_id')} "
                  f"| {el / max(_seen['n'], 1):.1f}s/ticket", flush=True)

        st = run(dry_run=False, statuses=statuses, force=force, on_scan=_beat,
                 content_ids=batch, back_days=back_days, fwd_days=fwd_days)
        total["chunks"] += 1
        for k in ("tickets", "written", "superseded", "suggested", "review",
                  "tickets_with_asset_image"):
            total[k] += int(st.get(k) or 0)
        # Bank the checkpoint only AFTER the chunk's writes committed, so a crash
        # mid-chunk RE-DOES that chunk rather than silently skipping it.
        done |= batch
        try:
            cp.parent.mkdir(parents=True, exist_ok=True)
            cp.write_text(_json.dumps({
                "done": sorted(done), "config": cfg,
                "updated_at": datetime.now(timezone.utc).isoformat()}))
        except Exception as exc:  # noqa: BLE001
            total["checkpoint_write_failures"] += 1
            print(f"[suggest_links] checkpoint write FAILED ({exc!r}) — this run is "
                  f"no longer resumable from chunk {total['chunks']}", file=sys.stderr, flush=True)
        print(f"[suggest_links] chunk {total['chunks']}: {len(batch)} tickets, "
              f"written={st.get('written')} suggested={st.get('suggested')} "
              f"| done {len(done)}/{len(ids)}", flush=True)
    total["done_total"] = len(done)
    total["eff_platform_missing"] = _EFF_PLATFORM_MISSING
    # COMPLETENESS. A pass that stopped early must not read as a finished one —
    # the counts would look like a smaller corpus rather than an interrupted run.
    if len(done) < len(ids):
        raise RuntimeError(
            f"scored {len(done)} of {len(ids)} in-scope tickets — an INCOMPLETE "
            "pass must not be reported as a complete one. The checkpoint is "
            f"intact at {cp}; re-run to resume.")
    if _EFF_PLATFORM_MISSING:
        raise RuntimeError(
            f"ticket_scope hit a missing eff_platform alias {_EFF_PLATFORM_MISSING} "
            "time(s) during the pass — some tickets were scored WITHOUT platform "
            "scoping. The result is mixed and must not be reported as clean.")
    return total


def scope_from_name(name: Optional[str] = None):
    """Ticket-status population for a pass, by name.

    `complete` is the pilot default and stays the default everywhere. The
    `asset_expected` scope ADDS `ready to post`, which is opt-in for one reason,
    recorded in ingest/title_candidates.matchable_orphan_where: Pulse writes
    only the Live Link custom field, but a ClickUp automation advances a RTP
    ticket when that field is set, which moves an editor's throughput numbers.
    So a false positive there corrupts the very figures the pilot exists to make
    trustworthy.

    The answer is not to hide the population — it is 1,563 more tickets at 93.4%
    asset coverage — but to make entering it deliberate, and to warn the reviewer
    on those specific cards (web/suggestions builds that warning).

    SUGGEST_LINKS_SCOPE sets it for the nightly phase; --scope for a CLI run.
    """
    name = (name or os.environ.get("SUGGEST_LINKS_SCOPE") or "complete").strip().lower()
    if name in ("asset_expected", "ready_to_post", "rtp"):
        return vocab.SCOPE_ASSET_EXPECTED
    return vocab.SCOPE_PILOT


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--limit", type=int, default=None)
    ap.add_argument("--require-asset", action="store_true",
                    help="Only score tickets carrying a Drive asset — the cohort the "
                         "visual signal applies to, and where nearly all above-tau "
                         "results come from.")
    ap.add_argument("--force", action="store_true",
                    help="Re-score every in-scope ticket, ignoring the freshness gate. "
                         "For after a scorer or signal change; not for the nightly tick.")
    ap.add_argument("--chunk-size", type=int, default=None,
                    help="Run in committed chunks of this many tickets, banking progress "
                         "and a resumable checkpoint as it goes. Use for long passes.")
    ap.add_argument("--scope", choices=("complete", "asset_expected"), default=None,
                    help="complete (default, the pilot population) or asset_expected, which "
                         "ADDS `ready to post`. RTP is opt-in because writing a Live Link "
                         "triggers a ClickUp automation that advances the ticket's status "
                         "and moves an editor's throughput numbers — see web/suggestions, "
                         "which warns the reviewer on those cards.")
    ap.add_argument("--no-resume", action="store_true",
                    help="Ignore an existing checkpoint and start the pass over.")
    args = ap.parse_args()
    statuses = scope_from_name(args.scope)
    if args.chunk_size:
        out = run_chunked(chunk_size=args.chunk_size, force=args.force, statuses=statuses,
                          require_asset=args.require_asset, resume=not args.no_resume)
        print(json.dumps(out, indent=2, default=str))
        return 0
    run(dry_run=args.dry_run, limit=args.limit, force=args.force, statuses=statuses,
        require_asset=args.require_asset)
    return 0


if __name__ == "__main__":
    sys.exit(main())

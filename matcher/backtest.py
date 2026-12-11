"""Would the matcher have chosen what the human chose?

The only ground truth this system has is the set of ticket->post pairs a person
confirmed. This scores those tickets as if they were unlinked and asks whether
the matcher's ranking puts the human's post first — which is the honest measure
of whether a proposal can be trusted, and the evidence any threshold change
should rest on.

🔴 THE TRAP THIS EXISTS TO AVOID. scan_ticket() EXCLUDES candidates whose
permalink is already linked to a ticket (suggest_links.py: "ranked posts another
ticket already carries"). That is right in production — a post another ticket
owns is not available — and it is fatal in a backtest, because the human's post
is BY DEFINITION linked. Left alone, the matcher can never find the right
answer, every ticket scores a miss, and the result reads as a catastrophic model
failure rather than a rigged test.

So the target's own permalink is removed from the exclusion set for its own
scan, and only its own: every OTHER ticket's post stays excluded, exactly as in
production. The ticket is scored in the world it would have faced.

WHAT THE NUMBERS MEAN.
  top1      the human's post ranked FIRST. This is the number that matters: it
            is what a reviewer would have been shown.
  topk      it appeared anywhere in the returned candidates — recall, not
            precision. A high topk with a low top1 means the evidence is there
            and the ranking is wrong, which is a different problem.
  above_tau the matcher would have SURFACED something at or above A.I.R.'s bar.
            Pair it with top1: above_tau without top1 is a confident WRONG
            answer, the most expensive kind.
  missed    the human's post was not in the candidate set at all — a candidate
            generation or window problem, not a scoring one.

Read precision as top1 / (tickets where something was proposed), never over all
tickets: a ticket the matcher declined to answer is an abstention, not an error.
"""
from __future__ import annotations

import hashlib
import json
import os
import json as _json_mod
import sys
import time
from typing import Optional

from db import db
from ingest import predicates as _P
# The margin bands are DEFINED in web/calibration; importing them here
# keeps the generator and the reader on one rule.
from web import calibration as _CALMOD
from ingest.title_candidates import linked_permalinks
from matcher import suggest_links as SL
from web import vocab
from web.post_key import post_key


_LINEAGE_STATUS: dict = {"state": "unknown", "error": None}


def _lineage_by_key(since: str = "2026-01-01") -> dict:
    """post_key -> lineage_id, from A.I.R.'s own grouping. {} when unreachable.

    WHY THE BACKTEST NEEDS THIS. `top1` asks whether the matcher picked the EXACT
    post row the human linked. A cross-posted sibling — the same creative on
    another platform, which A.I.R. groups into one lineage — scores as a MISS.
    That is the honest answer to "did it pick the human's post", and the wrong
    answer to "did it find the right creative", and the two were being conflated
    into a single 26.1% that drove a UI decision.

    Read-only, and a clean {} when AIR_DATABASE_URL is unset or Postgres is
    unreachable: the lineage cut is an EXTRA column on the report, never a
    precondition for measuring at all.
    """
    import os as _os  # noqa: PLC0415

    dsn = _os.environ.get("AIR_DATABASE_URL")
    if not dsn:
        # NOT CONFIGURED is a legitimate absence, and it is stated.
        _LINEAGE_STATUS["state"] = "not_configured"
        return {}
    try:
        import psycopg2  # noqa: PLC0415
        import psycopg2.extras  # noqa: PLC0415

        conn = psycopg2.connect(dsn, connect_timeout=20)
    except Exception as exc:  # noqa: BLE001
        # FAILED is NOT an absence. It used to return {} identically to "not
        # configured", so a dead Postgres produced a run that reported accuracy
        # with lineage_known: 0 and nothing saying the cut had not run.
        _LINEAGE_STATUS.update(state="failed", error=f"{type(exc).__name__}: {exc}")
        print(f"[backtest] LINEAGE MAP FAILED ({exc!r}) — the sibling cut will be "
              "ABSENT from this run, not zero", file=sys.stderr, flush=True)
        return {}
    out: dict = {}
    try:
        conn.set_session(readonly=True, autocommit=True)
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(
                "SELECT pp.post_url, plm.lineage_id "
                "  FROM post_performance pp "
                "  JOIN post_lineage_members plm ON plm.post_performance_id = pp.id "
                " WHERE pp.post_url IS NOT NULL AND pp.published_date >= %s", [since])
            for r in cur.fetchall():
                k = post_key(r["post_url"]) or r["post_url"]
                if k:
                    out[k] = r["lineage_id"]
    except Exception as exc:  # noqa: BLE001
        _LINEAGE_STATUS.update(state="failed", error=f"{type(exc).__name__}: {exc}")
        print(f"[backtest] LINEAGE MAP FAILED mid-query ({exc!r}) — the sibling cut "
              "will be ABSENT from this run, not zero", file=sys.stderr, flush=True)
        return {}
    finally:
        conn.close()
    _LINEAGE_STATUS["state"] = "ok"
    return out


def _confirmed_pairs(conn, statuses, limit: Optional[int]) -> list:
    """The grading population, from the SAME builder production scores with.

    🔴 THIS USED TO BE ITS OWN SQL — a `SELECT content.*` plus a hand-flipped
    predicate — and that is how an 883-pair run came to measure nothing. The
    production projection computes `eff_platform` as an ALIAS; `content.*` does
    not carry it, so the graded rows silently lacked the column the matcher
    scopes on, platform scoping never applied, and the result was reported as if
    it had.

    A grader that reads a different row from the thing it grades is not a
    measurement. ingest.title_candidates owns the one projection and derives the
    confirmed predicate by INVERTING the orphan one rather than restating it, so
    "the population we score" and "the population we grade on" cannot drift.
    """
    from ingest.title_candidates import confirmed_pairs  # noqa: PLC0415

    return confirmed_pairs(conn, statuses, limit=limit)


def run(limit: Optional[int] = None, statuses=vocab.SCOPE_PILOT,
        only_ids: Optional[set] = None, on_ticket=None, lineage: Optional[dict] = None,
        on_case=None,
        back_days: int = SL.TC.WINDOW_BACK_DAYS,
        fwd_days: int = SL.TC.WINDOW_FWD_DAYS) -> dict:
    conn = db.get_connection()
    try:
        pairs = _confirmed_pairs(conn, statuses, limit)
        if only_ids is not None:
            pairs = [p for p in pairs if p["content_id"] in only_ids]
        all_linked = linked_permalinks(conn)
        out: dict = {
            "scope": list(statuses), "tickets": len(pairs),
            "scored": 0, "unusable": 0, "no_candidates": 0,
            "top1": 0, "topk": 0, "missed": 0,
            "above_tau": 0, "above_tau_and_top1": 0, "above_tau_but_wrong": 0,
            "with_asset": 0, "top1_with_asset": 0,
            "top1_text_only": 0, "scored_text_only": 0,
            "tau": None, "rank_hist": {}, "unusable_reasons": {},
            # (rank, score decile) -> {n, correct}. The rank-aware calibration, and
            # the ONLY new accumulator needed: `correct` at (rank>0, bucket 0) IS
            # the count of truths sitting in the sub-0.10 tail, so a separate
            # list of truth scores would have been a second copy of this answer.
            # It would also have CRASHED the chunk delta, which does
            # `vv - (b or 0)` for any non-dict value (line ~215) — a list minus an
            # int. Numeric-valued dicts only, in here.
            "rank_cells": {},
            # Why each miss missed, and against how big a pool. Numeric-valued
            # dicts only — the chunk delta subtracts, so no lists in here.
            "miss_anatomy": {},
            "miss_pool_size": {},
            # CALIBRATION, the question "is 99% really 99%?" in measurable form.
            # Keyed by the decile of the TOP candidate's p_approve; each bucket
            # counts how often that confidence was actually right. A calibrated
            # score has empirical == predicted; anything else is the UI making a
            # promise the model does not keep.
            "calibration": {},
            # (score decile | margin band) -> the same shape as `calibration`.
            "calibration_cells": {},
            # THE LINEAGE CUT. top1_or_sibling counts a pick that is the same
            # CREATIVE as the human's post even when it is a different post row
            # — the cross-post case. sibling_not_exact is the gap between "found
            # the right creative" and "found the exact post", and it is the
            # number that says whether 26.1% understates the matcher.
            # top1_on_known is top1 RESTRICTED to the lineage-known subset. It
            # exists because top1_rate_exact_on_known was top1/lineage_known —
            # a whole-population numerator over a subset denominator, which can
            # exceed 1 and produced the contradiction `top1_or_sibling 306 <
            # top1 332` on 2026-10-03. Same population, or it is not a rate.
            "top1_or_sibling": 0, "sibling_not_exact": 0, "lineage_known": 0,
            "top1_on_known": 0,
            # 🔴 TWO POPULATIONS, REPORTED SEPARATELY, because a rate over the
            # wrong one is how a coverage WIN reads as an accuracy LOSS.
            #
            # Retaining the sub-bar tail (2026-10-04) took `scored` from 517 to
            # 831 — 314 tickets that previously produced NOTHING now produce
            # candidates. Absolute correctness rose (top1 340 -> 361, topk
            # 386 -> 506) while top1_rate FELL from 0.6576 to 0.4344, purely
            # because the denominator grew. Both numbers are true and only one
            # of them answers "did the reviewer's queue get better".
            #
            # on_claims = tickets with at least one candidate A.I.R. vouched for
            # (suggested/review). That is the queue a reviewer actually works, and
            # it is the population comparable to every pre-2026-10-04 figure.
            "scored_with_claim": 0, "top1_on_claims": 0,
        }
        _SNAP = BANKED_COUNTERS

        def _fire(o, before):
            """Hand the caller THIS ticket's contribution so it can be banked now.

            Banking an id without its counters would resume with the item marked
            done and its numbers missing, which is a quieter kind of wrong than
            losing the work outright.
            """
            if on_ticket is None:
                return
            d = {k: out[k] - before[k] for k in _SNAP if out[k] != before[k]}
            dd = {}
            for k in BANKED_DICTS:
                for kk, vv in out[k].items():
                    b = before[k].get(kk)
                    if b != vv:
                        dd.setdefault(k, {})[kk] = (
                            {m: vv[m] - (b or {}).get(m, 0) for m in vv}
                            if isinstance(vv, dict) else vv - (b or 0))
            on_ticket(o["content_id"], d, dd, out.get("tau"))

        for o in pairs:
            import copy as _copy
            _before = {k: out[k] for k in _SNAP}
            _before.update({k: _copy.deepcopy(out[k])
                            for k in BANKED_DICTS})
            truth = o["truth_permalink"]
            tkey = post_key(truth) or truth
            # THE ONE EXCLUSION WE LIFT: this ticket's own post. Every other
            # ticket's stays excluded, exactly as production would have it.
            linked = {x for x in all_linked
                      if x != truth and (post_key(x) or x) != tkey}
            scan = SL.scan_ticket(conn, o, linked, back_days, fwd_days)
            has_asset = bool(scan.get("asset_image"))
            if has_asset:
                out["with_asset"] += 1
            if not scan.get("usable"):
                out["unusable"] += 1
                r = scan.get("reason") or "unknown"
                out["unusable_reasons"][r] = out["unusable_reasons"].get(r, 0) + 1
                _fire(o, _before)
                continue
            scored = scan.get("scored") or []
            if not scored:
                out["no_candidates"] += 1
                _fire(o, _before)
                continue
            out["scored"] += 1
            if not has_asset:
                out["scored_text_only"] += 1
            if out["tau"] is None:
                out["tau"] = (scan.get("air") or {}).get("tau")
            ranked = sorted(scored, key=lambda x: -(x[0] or 0))
            rank = None
            for i, entry in enumerate(ranked):
                cand = entry[2]
                ck = post_key(cand.permalink) or cand.permalink
                if ck == tkey:
                    rank = i + 1
                    break
            # RANK-AWARE OBSERVATIONS. `ranked` already carries every candidate's
            # OWN score, so this is a direct measurement and not an extrapolation:
            # at position i with score bucket b, was that candidate the truth?
            #
            # It exists to answer two questions nothing could answer before:
            #   1. a card the reviewer STEPPED TO has no honest number, because
            #      every calibration cell was measured on rank-0 candidates only
            #      (see the note in web/calibration.measured). These cells are
            #      that number.
            #   2. is the low-scoring tail load-bearing? Recall rose 6.5 points
            #      from K=8 to K=25 (see TOP_K in matcher/suggest_links), so truth
            #      DOES sit deep — but nothing recorded what it SCORED when it did,
            #      and a retention floor cannot be set without that.
            #
            # Capped at 25 because TOP_K is 25: beyond it nothing is persisted, so
            # observations there would describe rows that never reach a reviewer.
            for _i, _e in enumerate(ranked[:25]):
                _s = _e[0]
                if _s is None:
                    continue
                _ck = post_key(_e[2].permalink) or _e[2].permalink
                _key = "%d|%d" % (_i, min(int(float(_s) * 10), 9))
                _rc = out["rank_cells"].setdefault(_key, {"n": 0, "correct": 0})
                _rc["n"] += 1
                if _ck == tkey:
                    _rc["correct"] += 1
            if rank is None:
                out["missed"] += 1
                # WHY IT MISSED, from fields scan_ticket already returns — four
                # causes that need four different fixes, and lumping them into
                # one 37.8% number hid which was worth attacking:
                #
                #   no_pool        A.I.R. found no posts at all in the scope.
                #                  A WINDOW or PLATFORM-SCOPE problem.
                #   pool_truncated A.I.R. hit its per-request candidate cap, so
                #                  the truth may sit beyond the cut. A RANKING /
                #                  RETRIEVAL problem, and the only one more
                #                  ranking effort can fix.
                #   not_in_pool    the WHOLE pool was considered and the truth was
                #                  not in it. The post is absent from A.I.R.'s
                #                  scoped corpus — not fixable by ranking, and
                #                  13.8% of FB human links are already known to
                #                  be absent outright.
                #   none_admitted  posts were scored but A.I.R.'s net admitted
                #                  none, so nothing was offered.
                #
                # Deliberately NOT a single "recall" number: the previous figure
                # could not tell a corpus gap from a cut pool, which are opposite
                # conclusions about where to spend effort.
                if not scan.get("candidates"):
                    _why = "no_pool"
                elif scan.get("truncated"):
                    _why = "pool_truncated"
                elif not scan.get("admitted"):
                    _why = "none_admitted"
                else:
                    _why = "not_in_pool"
                out["miss_anatomy"][_why] = out["miss_anatomy"].get(_why, 0) + 1
                # The pool size the miss happened against, bucketed — a miss
                # against 12 candidates and one against 2,000 are different
                # failures wearing the same label.
                _n = int(scan.get("candidates") or 0)
                _b = ("0" if _n == 0 else "1-24" if _n < 25 else "25-99" if _n < 100
                      else "100-199" if _n < 200 else "200+")
                out["miss_pool_size"][_b] = out["miss_pool_size"].get(_b, 0) + 1
            else:
                out["topk"] += 1
                out["rank_hist"][str(rank)] = out["rank_hist"].get(str(rank), 0) + 1

                if rank == 1:
                    out["top1"] += 1
                    if has_asset:
                        out["top1_with_asset"] += 1
                    else:
                        out["top1_text_only"] += 1
            # Same-lineage credit, computed before the calibration bucket so the
            # curve can be read either way.
            if lineage and ranked:
                tk_lin = lineage.get(tkey)
                top_cand = ranked[0][2]
                top_k = post_key(top_cand.permalink) or top_cand.permalink
                if tk_lin is not None:
                    out["lineage_known"] += 1
                    if rank == 1:
                        out["top1_on_known"] += 1
                        out["top1_or_sibling"] += 1
                    elif lineage.get(top_k) == tk_lin:
                        out["top1_or_sibling"] += 1
                        out["sibling_not_exact"] += 1
            if on_case is not None and ranked:
                _top = ranked[0][2]
                _tp = post_key(_top.permalink) or _top.permalink
                on_case({
                    "content_id": o["content_id"],
                    "eff_platform": o["eff_platform"],
                    "ticket_date": o["date_done"],
                    "score": ranked[0][0],
                    "rank_of_truth": rank,
                    "n_scored": len(scored),
                    "truth": truth,
                    "top_permalink": _top.permalink,
                    "top_platform": _top.platform,
                    "top_published": _top.published_at,
                    "top_caption": (_top.caption or "")[:160],
                    "same_lineage": (bool(lineage) and lineage.get(tkey) is not None
                                     and lineage.get(_tp) == lineage.get(tkey)),
                    "had_asset": has_asset,
                    "runner_up_score": ranked[1][0] if len(ranked) > 1 else None,
                })
            # Which population is this ticket in? A claim is a band A.I.R. vouched
            # for; `considered` rows are retained but not vouched for.
            if any(e[1] in _P.BANDS_DEFAULT_QUEUE for e in ranked):
                out["scored_with_claim"] += 1
                if rank == 1:
                    out["top1_on_claims"] += 1
            best_p = ranked[0][0] if ranked else None
            if best_p is not None:
                b = min(int(float(best_p) * 10), 9)
                cal = out["calibration"].setdefault(str(b), {"n": 0, "correct": 0, "sum_p": 0.0})
                cal["n"] += 1
                cal["sum_p"] += float(best_p)
                if rank == 1:
                    cal["correct"] += 1
                # THE SECOND DIMENSION. The score bucket alone averages over two
                # populations: a winner that SEPARATED from its field and one
                # that did not. Inside 0.8-0.9, margin >= 0.40 measures 88.6%
                # (n=149) and margin < 0.05 measures 41.7% (n=24) — and both were
                # shown the same 76%. Accumulated here so a run produces the
                # cells natively rather than depending on a one-off script over
                # the cases file.
                _ru = ranked[1][0] if len(ranked) > 1 else None
                _band = _CALMOD.margin_band(best_p, _ru)
                if _band:
                    ck = f"{b}|{_band}"
                    cc = out["calibration_cells"].setdefault(
                        ck, {"n": 0, "correct": 0, "sum_p": 0.0})
                    cc["n"] += 1
                    cc["sum_p"] += float(best_p)
                    if rank == 1:
                        cc["correct"] += 1
            tau = out["tau"]
            if best_p is not None and tau is not None and best_p >= tau:
                out["above_tau"] += 1
                if rank == 1:
                    out["above_tau_and_top1"] += 1
                else:
                    out["above_tau_but_wrong"] += 1
            _fire(o, _before)
        # Precision is over tickets the matcher ANSWERED, never over all of them:
        # an abstention is not a wrong answer.
        if out["scored"]:
            out["top1_rate"] = round(out["top1"] / out["scored"], 4)
            out["topk_rate"] = round(out["topk"] / out["scored"], 4)
        if out["above_tau"]:
            out["precision_at_tau"] = round(out["above_tau_and_top1"] / out["above_tau"], 4)
        return out
    finally:
        conn.close()


def _assert_measurable(pairs, statuses) -> dict:
    """REFUSE TO MEASURE what cannot be measured.

    On 2026-10-03 an 883-pair run completed, printed a full result, and had
    measured NOTHING: `eff_platform` is an ALIAS the production projection
    computes, the grading query did not select it, so platform scoping never
    applied and the old behaviour was reported as the new one. The tell was
    sibling_not_exact coming back bit-identical.

    A measurement that cannot fail loudly is not a measurement. These are the
    gates I ran BY HAND before trusting that run; running them by hand is
    exactly the part that does not survive, so they run here, every time, and
    they RAISE rather than warn.
    """
    from matcher import suggest_links as _SL  # noqa: PLC0415

    if not pairs:
        raise RuntimeError(
            f"no confirmed pairs for scope {tuple(statuses)} — nothing to grade. "
            "Either the population is genuinely empty or the predicate is wrong; "
            "a zero-row grade must never be reported as a result.")

    sample = pairs[: min(25, len(pairs))]
    if "eff_platform" not in sample[0].keys():
        raise RuntimeError(
            "graded rows carry no `eff_platform` — the grading query is not the "
            "production projection (ingest.title_candidates.TICKET_PROJECTION). "
            "Platform scoping cannot apply, so this run would measure the OLD "
            "behaviour and report it as the new one. This exact defect invalidated "
            "an 883-pair run on 2026-10-03.")

    before = _SL._EFF_PLATFORM_MISSING
    scoped = sum(
        1 for p in sample
        if (_SL.ticket_scope(p, _SL.TC.WINDOW_BACK_DAYS, _SL.TC.WINDOW_FWD_DAYS) or {}).get("platforms"))
    if _SL._EFF_PLATFORM_MISSING != before:
        raise RuntimeError(
            "ticket_scope reported a missing eff_platform alias while building a "
            "scope — the graded row shape is wrong. Refusing to measure.")
    with_platform = sum(1 for p in sample if (p["eff_platform"] or "").strip())
    if with_platform and not scoped:
        raise RuntimeError(
            f"{with_platform} of {len(sample)} sampled tickets have a platform, yet "
            "NONE produced scope.platforms. Scoping is silently not applying; "
            "refusing to measure.")
    return {"gate_sampled": len(sample), "gate_with_platform": with_platform,
            "gate_scoped": scoped}


# EVERY counter banked per ticket. Module-level on purpose: the checkpoint fence
# hashes this, so adding or renaming a counter invalidates an old checkpoint
# automatically.
#
# 🔴 WHY. On 2026-10-04 `top1_on_known` was added BETWEEN two runs of a resumed
# checkpoint. The fence keys on {statuses, limit, chunk_size} — it can see the
# PARAMETERS change and (per docs/LIVE-LINK-MATCHER) cannot see the DATA move,
# but it also could not see the CODE move. So 198 tickets banked by the older
# counter set were resumed as "done", having contributed to top1_or_sibling and
# never to top1_on_known, and the run reported
# top1_rate_exact_on_known=0.4005 / crosspost_tax=0.3617 from two different
# accountings. The true values, recovered from the or_sibling identity, were
# 0.6942 and 0.0680.
# The DICT accumulators banked per ticket, alongside BANKED_COUNTERS.
#
# 🔴 THESE BELONG IN THE FENCE TOO, and a resumed run proved it. The fence hashed
# only the scalar counters, so adding `calibration_cells` (a dict) on 2026-10-05
# left the signature unchanged — a checkpoint banked before it existed would have
# resumed as "done" with 674 tickets having contributed to `calibration` and
# never to `calibration_cells`, producing a cells table built from a quarter of
# the run. Exactly the mixed-vintage failure the fence was added to stop, one
# type short.
BANKED_DICTS = ("rank_hist", "unusable_reasons", "calibration", "calibration_cells",
                # Banked for the same reason calibration_cells had to be: a
                # chunked run that merged only the scalars would silently build
                # these from one chunk's worth of tickets.
                "rank_cells", "miss_anatomy", "miss_pool_size")

BANKED_COUNTERS = (
    "scored", "unusable", "no_candidates", "top1", "topk", "missed",
    "above_tau", "above_tau_and_top1", "above_tau_but_wrong",
    "with_asset", "top1_with_asset", "top1_text_only", "scored_text_only",
    "top1_or_sibling", "sibling_not_exact", "lineage_known", "top1_on_known",
    # The claims population. Banked like every other counter, so a chunked or
    # resumed run sums them instead of losing them — caught by
    # tests/matcher/test_reject_loop_and_populations.
    "scored_with_claim", "top1_on_claims",
)


# Whether the reject read actually ran, so "0 rejects" can be told apart from
# "the read never happened" in the run's own output.
_REJECT_STATUS: dict = {"state": "not_run"}


def human_reject_observations(conn, known_tickets=None) -> dict:
    """Calibration observations from HUMAN REJECTS. Closes the other half of the loop.

    THE LOOP WAS HALF-CLOSED. Every link a human CONFIRMS becomes a
    `source='clickup'` post, which _confirmed_pairs reads as ground truth, which
    refits data/calibration_curve.json — so approvals compound. A human REJECT
    was recorded and used to re-route the post (web/exclusivity.on_decision) and
    then read by NOTHING. A rejected 0.95 never lowered what 0.95 claims.

    That matters more since the sub-bar tail is retained: a reject is the ONLY
    signal separating a `considered` candidate that was right from one that was
    wrong, and that is exactly the population the tail adds.

    🔴 ONLY RANK-0 REJECTS COUNT, and the reason is the discipline this file
    learned the hard way. The curve measures ONE thing: "was the TOP candidate
    the human's post, given the bucket of the top score". A reject of a ticket's
    rank-0 candidate is a direct negative observation of exactly that. A reject
    of a rank-3 candidate says nothing about whether rank-0 was right, and
    counting it would mix populations the way top1/lineage_known once did.

    Tickets already in `known_tickets` (the confirmed pairs) are SKIPPED: the
    backtest measured them against their real answer, and counting them again
    here would double-count the same ticket with a worse estimate.
    """
    out: dict = {}
    known = set(known_tickets or ())
    # ABSENT IS NOT ZERO, AND NEITHER IS SWALLOWED. A database with no
    # link_suggestions table has genuinely recorded no rejects (nothing has ever
    # proposed a link), which is a real zero — but a bare try/except around the
    # read would hide a missing table in PRODUCTION, where its absence would be a
    # schema failure. So the table is checked by name and the state is announced.
    have = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='link_suggestions'"
    ).fetchone()
    if not have:
        _REJECT_STATUS["state"] = "no_table"
        print("[backtest] no link_suggestions table — 0 human rejects to learn from "
              "(expected only on a fresh database)", flush=True)
        return out
    _REJECT_STATUS["state"] = "ok"
    rows = conn.execute(
        "SELECT content_id, score, decided_by FROM link_suggestions "
        "WHERE status = ? AND rank = 0 AND score IS NOT NULL", (_P.REJECTED,)
    ).fetchall()
    for r in rows:
        # HUMAN means an email, the same rule the rest of this system uses for a
        # human verdict. An automated status change is not evidence.
        if not r["decided_by"] or "@" not in str(r["decided_by"]):
            continue
        if r["content_id"] in known:
            continue
        b = str(min(int(float(r["score"]) * 10), 9))
        cal = out.setdefault(b, {"n": 0, "correct": 0, "sum_p": 0.0})
        cal["n"] += 1
        cal["sum_p"] += float(r["score"])
        # correct stays 0 — that IS the observation.
    return out


def merge_calibration(a: dict, b: dict) -> dict:
    """Add two calibration accumulators. Buckets are summed field-wise."""
    out = {k: dict(v) for k, v in (a or {}).items()}
    for k, v in (b or {}).items():
        cur = out.setdefault(k, {"n": 0, "correct": 0, "sum_p": 0.0})
        for f in ("n", "correct", "sum_p"):
            cur[f] = cur.get(f, 0) + v.get(f, 0)
    return out


def lineage_rates(totals: dict) -> dict:
    """The three lineage rates, all over the lineage-known subset.

    Pure and module-level ON PURPOSE: the invariant below is the only thing that
    catches a mixed population, and an invariant asserted by grepping the source
    is not tested. {} when the cut did not run — absent, never zero.

    🔴 WHAT THIS FIXES. top1_rate_exact_on_known was `top1 / lineage_known`:
    `top1` counts EVERY scored ticket whose rank-1 pick was right, while
    `lineage_known` counts only the subset with a lineage. A whole-population
    numerator over a subset denominator can exceed 1, and on 2026-10-03 it
    reported 0.8177 alongside `top1_or_sibling 306 < top1 332` — a flat
    contradiction, since "or sibling" is a strictly WEAKER condition than
    "exact" and cannot be rarer on one population. `top1_on_known` is the
    correctly scoped numerator.
    """
    lk = totals.get("lineage_known") or 0
    if not lk:
        return {}
    exact = totals.get("top1_on_known") or 0
    or_sib = totals.get("top1_or_sibling") or 0
    # 🔴 THE IDENTITY, NOT JUST AN INEQUALITY. By construction every
    # lineage-known case increments or_sibling exactly once — via rank==1 (which
    # also increments top1_on_known) or via the sibling branch (which also
    # increments sibling_not_exact). So this must hold EXACTLY, and when it does
    # not, the counters were accumulated by different code.
    #
    # It did not hold on 2026-10-04: or_sibling=314 but top1_on_known=165 and
    # sibling_not_exact=28 (=193). top1_on_known was added BETWEEN two runs of a
    # resumed checkpoint, so the 198 tickets banked by the earlier run
    # contributed to or_sibling and never to top1_on_known. The `>=` check below
    # missed it because the undercount made `exact` SMALLER, not larger.
    sib_only = totals.get("sibling_not_exact") or 0
    if or_sib != exact + sib_only:
        raise RuntimeError(
            f"top1_or_sibling ({or_sib}) != top1_on_known ({exact}) + "
            f"sibling_not_exact ({sib_only}). Every lineage-known case increments "
            "or_sibling through exactly one of those two branches, so this is an "
            "identity. A mismatch means the counters come from different code — a "
            "resumed checkpoint banked by an older counter set, most likely. "
            "Re-run with --no-resume."
        )
    # NO SEPARATE `or_sib < exact` CHECK. With sibling_not_exact >= 0 the identity
    # above already implies or_sib >= exact, so that branch was unreachable once
    # the identity landed — and an unreachable guard reads like a second line of
    # defence it is not.
    if exact > lk or or_sib > lk:
        raise RuntimeError(
            f"lineage numerators exceed the subset they are scoped to "
            f"(exact={exact}, or_sibling={or_sib}, lineage_known={lk}).")
    return {
        # Read these TOGETHER. exact = "picked the human's post row";
        # or_sibling = "picked the right CREATIVE". The gap is the cross-post tax.
        "top1_rate_exact_on_known": round(exact / lk, 4),
        "top1_rate_or_sibling": round(or_sib / lk, 4),
        "crosspost_tax_on_known": round((or_sib - exact) / lk, 4),
    }


def run_chunked(chunk_size: int = 40, limit: Optional[int] = None,
                statuses=vocab.SCOPE_PILOT, resume: bool = True,
                checkpoint: Optional[str] = None, cases_path: Optional[str] = None) -> dict:
    """Measure the full set, banking EVERY TICKET as it lands.

    This used to bank at the end of a 40-ticket chunk, which is only resumable
    if chunks finish. Each ticket calls A.I.R., whose client allows 120s with 3
    retries, so one slow upstream holds a chunk for hours — and on 2026-10-01 a
    "Sleep when idle" scale-to-zero killed the container mid-chunk and took the
    unbanked work with it. Chunked and all-or-nothing at the same time.

    Now the unit of durability is the TICKET: its id AND its counters are
    written together, so a resume never carries an item marked done whose
    numbers are missing. A heartbeat prints per ticket, so a stall is VISIBLE
    rather than looking like silence.
    """
    from ingest.progress import Checkpoint, StallWatchdog  # noqa: PLC0415

    # The counter signature rides IN the fence: a changed counter set is a
    # different measurement and must not resume a checkpoint banked by the old
    # one. See BANKED_COUNTERS for the run this silently corrupted.
    cfg = {"statuses": sorted(statuses), "limit": limit, "chunk_size": chunk_size,
           "counters": hashlib.sha256(
               "|".join(sorted(BANKED_COUNTERS) + sorted(BANKED_DICTS)).encode()
           ).hexdigest()[:12]}
    cp = Checkpoint("backtest", cfg, resume=resume, path=checkpoint, flush_every_s=0.0)
    lineage = _lineage_by_key()
    if _LINEAGE_STATUS["state"] == "failed":
        raise RuntimeError(
            "the lineage map FAILED to load (%s). The sibling cut would be absent "
            "rather than zero, and a reader cannot tell those apart from the "
            "numbers. Refusing to measure." % _LINEAGE_STATUS["error"])
    print(f"[backtest] lineage map: {len(lineage)} posts"
          + ("" if lineage else " — A.I.R. Postgres unreachable, sibling cut disabled"), flush=True)

    conn = db.get_connection()
    try:
        pairs = _confirmed_pairs(conn, statuses, limit)
    finally:
        conn.close()
    gates = _assert_measurable(pairs, statuses)
    ids = [p["content_id"] for p in pairs]
    todo = cp.todo(ids)
    print(f"[backtest] {len(todo)} to measure of {len(ids)} confirmed pairs, "
          f"chunk_size={chunk_size}, resumed_from={len(cp.done)}"
          + (f" | {cp.note}" if cp.note else ""), flush=True)

    n = [0]
    t0 = time.time()
    # A ticket costs ~2s; 300s of silence means stuck, not slow. A stuck job that
    # holds IO took the REVIEW QUEUE down for the operator on 2026-10-04.
    dog = StallWatchdog(float(os.environ.get("BACKTEST_STALL_S") or 300), "backtest")

    # PER-CASE DETAIL, appended as it lands so a dropped run keeps what it saw.
    # The aggregates told us the 0.9-1.0 bucket is 52% accurate while 0.8-0.9 is
    # 75% (z=3.72, p=0.0002, non-overlapping CIs) — a REAL inversion. Aggregates
    # cannot say WHY, and guessing at a cause is what cost a day already.
    _cases = open(cases_path, "a") if cases_path else None

    def _record_case(case):
        if _cases is not None:
            _cases.write(_json_mod.dumps(case, default=str) + "\n")
            _cases.flush()

    def _bank(cid, deltas, dict_deltas, tau):
        for k, v in deltas.items():
            cp.add(k, v)
        cp.add("tickets", 1)
        for k, dd in dict_deltas.items():
            acc = cp.totals.setdefault(k, {})
            for kk, vv in dd.items():
                if isinstance(vv, dict):
                    cur = acc.setdefault(kk, {})
                    for m, mv in vv.items():
                        cur[m] = cur.get(m, 0) + mv
                else:
                    acc[kk] = acc.get(kk, 0) + vv
        if tau is not None:
            cp.totals["tau"] = tau
        dog.beat()
        cp.mark(cid)
        n[0] += 1
        print(f"[backtest] {len(cp.done)}/{len(ids)} measured "
              f"(top1={cp.totals.get('top1', 0)} above_tau={cp.totals.get('above_tau', 0)}) "
              f"{(time.time() - t0) / max(n[0], 1):.1f}s/ticket", flush=True)

    for i in range(0, len(todo), chunk_size):
        batch = set(todo[i:i + chunk_size])
        print(f"[backtest] chunk {i // chunk_size + 1} starting ({len(batch)})...", flush=True)
        run(limit=None, statuses=statuses, only_ids=batch, on_ticket=_bank,
            lineage=lineage, on_case=_record_case)
        cp.save()

    cp.save()
    totals = dict(cp.totals)
    scored = totals.get("scored") or 0
    if scored:
        totals["top1_rate"] = round((totals.get("top1") or 0) / scored, 4)
        # The rate on the population a reviewer works. Report this BESIDE
        # top1_rate, never instead of it — the pair is the honest answer.
        wc = totals.get("scored_with_claim") or 0
        if wc:
            totals["top1_rate_on_claims"] = round(
                (totals.get("top1_on_claims") or 0) / wc, 4)
        totals["topk_rate"] = round((totals.get("topk") or 0) / scored, 4)
    at = totals.get("above_tau") or 0
    if at:
        totals["precision_at_tau"] = round((totals.get("above_tau_and_top1") or 0) / at, 4)
    totals.update(lineage_rates(totals))
    # THE REJECT HALF OF THE LOOP. Negative observations from human rejects of a
    # ticket's top candidate, merged into the curve and COUNTED so a reader can
    # see how much of the curve is backtest and how much is live human verdict.
    # Its OWN connection: run_chunked's `conn` is opened for _confirmed_pairs and
    # closed in a finally hundreds of lines above. Reusing it here raised
    # "Cannot operate on a closed database" — caught by
    # tests/matcher/test_backtest_per_item_banking.
    _rc = db.get_connection()
    try:
        _rej = human_reject_observations(
            _rc, known_tickets={p["content_id"] for p in pairs})
    finally:
        _rc.close()
    totals["human_rejects_used"] = sum(v["n"] for v in _rej.values())
    totals["human_rejects_source"] = _REJECT_STATUS["state"]
    totals["calibration_backtest_n"] = sum(
        v["n"] for v in (totals.get("calibration") or {}).values())
    totals["calibration"] = merge_calibration(totals.get("calibration"), _rej)
    totals["measured_total"] = len(cp.done)
    totals["checkpoint_write_failures"] = cp.write_failures
    # Provenance travels WITH the numbers, so a reader never has to ask whether
    # the run actually exercised what it claims to have measured.
    totals.update(gates)
    totals["lineage_source"] = _LINEAGE_STATUS["state"]
    totals["eff_platform_missing"] = __import__(
        "matcher.suggest_links", fromlist=["x"])._EFF_PLATFORM_MISSING
    if totals["measured_total"] != len(ids):
        raise RuntimeError(
            f"measured {totals['measured_total']} of {len(ids)} pairs — an "
            "incomplete pass must not be reported as a complete one.")
    return totals


def calibration_report(cal: dict) -> list:
    """Predicted vs empirical, per decile — the evidence a confidence display
    should rest on. `gap` is predicted minus empirical: positive means the score
    OVERSTATES how often it is right, which is the direction that misleads a
    reviewer into trusting a number the model has not earned."""
    out = []
    for k in sorted(cal, key=int):
        v = cal[k]
        if not v["n"]:
            continue
        pred = v["sum_p"] / v["n"]
        emp = v["correct"] / v["n"]
        out.append({"bucket": f"{int(k) / 10:.1f}-{(int(k) + 1) / 10:.1f}",
                    "n": v["n"], "predicted": round(pred, 4),
                    "empirical": round(emp, 4), "gap": round(pred - emp, 4)})
    return out


def cells_report(cells: dict) -> list:
    """The (score, margin) cells, in the shape data/calibration_curve.json wants."""
    out = []
    for key, v in sorted(cells.items()):
        if not v.get("n"):
            continue
        b, _, band = str(key).partition("|")
        pred = v["sum_p"] / v["n"]
        emp = v["correct"] / v["n"]
        out.append({"bucket": f"{int(b) / 10:.1f}-{(int(b) + 1) / 10:.1f}",
                    "margin": band, "n": v["n"],
                    "predicted": round(pred, 4), "empirical": round(emp, 4),
                    "gap": round(pred - emp, 4)})
    return out


def rank_cells_report(cells: dict) -> list:
    """The (rank, score decile) cells — the rank-aware calibration.

    Two questions this answers that nothing could before:

      * WHAT A STEPPED-TO CARD IS WORTH. Every (score, margin) cell was measured
        on rank-0 candidates only, so web/calibration.measured must return None
        for rank > 0 rather than hand back a top-candidate number. These rows are
        the honest replacement.
      * WHETHER THE LOW TAIL IS LOAD-BEARING. `correct` at rank > 0 in bucket 0
        is literally the number of times the human's post sat in the sub-0.10
        tail. A retention floor cannot be chosen without it — recall rose 6.5
        points from K=8 to K=25 (matcher/suggest_links TOP_K), so truth DOES sit
        deep, and the only open question was what it scored when it did.
    """
    out = []
    for key, v in sorted(cells.items(), key=lambda kv: (int(str(kv[0]).split("|")[0]),
                                                        int(str(kv[0]).split("|")[1]))):
        if not v.get("n"):
            continue
        rk, _, b = str(key).partition("|")
        out.append({"rank": int(rk),
                    "bucket": f"{int(b) / 10:.1f}-{(int(b) + 1) / 10:.1f}",
                    "n": v["n"], "truths": v["correct"],
                    "rate": round(v["correct"] / v["n"], 4)})
    return out


def rank_cells_summary(cells: dict) -> dict:
    """The one-line verdict on a retention floor, from the same cells."""
    tail_truths = {}
    for key, v in cells.items():
        rk, _, b = str(key).partition("|")
        if int(rk) == 0 or not v.get("n"):
            # n==0 is skipped for the same reason rank_cells_report skips it:
            # "0 truths in 0.8-0.9" reads as "we saw tail candidates there and
            # none were the truth", when in fact we saw none at all. Absence and
            # a measured zero are different claims.
            continue
        tail_truths[int(b)] = tail_truths.get(int(b), 0) + v["correct"]
    total_tail = sum(tail_truths.values())
    return {"tail_truths_by_decile": dict(sorted(tail_truths.items())),
            "tail_truths_total": total_tail,
            "tail_truths_under_0_1": tail_truths.get(0, 0),
            # The decision this is for: if ~0, a 0.10 floor sheds nothing real.
            "share_of_tail_truths_under_0_1": (round(tail_truths.get(0, 0) / total_tail, 4)
                                               if total_tail else None)}


def main() -> int:
    import argparse
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--limit", type=int, default=None)
    ap.add_argument("--cases", default=None,
                    help="Append one JSON line per scored ticket (top pick vs truth) for "
                         "diagnosing WHERE the matcher goes wrong. Aggregates cannot.")
    ap.add_argument("--no-resume", action="store_true",
                    help="Ignore an existing checkpoint. The fence keys on PARAMETERS, "
                         "so an unchanged config replays a stale 'done' set even when "
                         "the DATA has moved under it — which is exactly what a rescore "
                         "or an asset backfill does.")
    ap.add_argument("--chunk-size", type=int, default=None,
                    help="Measure in committed chunks, banking partial results and a "
                         "resumable checkpoint. Use for the full set.")
    a = ap.parse_args()
    if a.chunk_size:
        res = run_chunked(chunk_size=a.chunk_size, limit=a.limit,
                          resume=not a.no_resume, cases_path=a.cases)
        res["calibration_curve"] = calibration_report(res.get("calibration") or {})
        res["calibration_cells_report"] = cells_report(res.get("calibration_cells") or {})
        res["rank_cells_report"] = rank_cells_report(res.get("rank_cells") or {})
        res["rank_cells_summary"] = rank_cells_summary(res.get("rank_cells") or {})
        print(json.dumps(res, indent=2, default=str))
        return 0
    print(json.dumps(run(limit=a.limit), indent=2, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main())

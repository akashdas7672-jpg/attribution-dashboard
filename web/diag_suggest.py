"""Read the matcher's proposals WITHOUT writing any — and A/B the window.

WHY THIS EXISTS
---------------
`matcher/suggest_links` can fill a table, but nobody has ever LOOKED at what it
proposes. Ten PRs of plumbing have shipped on the strength of unit tests written
against fixtures I also wrote; not one real ticket has been scored against a real
post where a human could see the pair. That is the outstanding risk in this
project, and this endpoint closes it: a dry run, no writes, the pairs rendered
side by side with the evidence that produced them.

It deliberately shows the NEAR MISSES too. A batch of only ≥0.95 rows would show
you where the matcher is confident, which is the easy half. The rows just under
the line are where the threshold is actually decided — if they look correct, 0.95
is too strict; if they look wrong, it is about right or too loose.

THE WINDOW A/B
--------------
`compare_window=1,14` scores every ticket a SECOND time at a different candidate
window and reports how many tickets change their TOP match.

That number is the whole argument about window width, settled without labels:
extra candidates that score below the band cost nothing at all, so a wider window
is only dangerous if it changes a winner. Zero changes means the wider window is
free recall. Changes mean the narrower window was doing precision work, and the
flipped tickets are listed so the collision can be inspected by hand rather than
argued about in the abstract.

WHY NOTHING WAS PROPOSED
------------------------
The first real batch (40 tickets, 2026-08-24) returned ZERO pairs. A preview that
can only say "zero" is not a diagnosis, so every non-proposal is now bucketed into
the three unrelated failures that produce one, each with capped samples:

    unusable_ticket ............ the ticket's own text could not be scored at all
                                 (`why_unusable` names which: no text, or how many
                                 handle-specific tokens short of A.I.R.'s line —
                                 A.I.R. answers that from the ticket's probe)
    no_candidates_in_window .... the ticket was scorable and the window returned
                                 nothing to score it against — a candidate-query
                                 problem (platform gate, source gate, dates), not
                                 a matcher problem
    none_admitted .............. candidates WERE scored and A.I.R.'s candidate net
                                 admitted none — the ticket shares no CONTENT with
                                 any post in its window (the best p_approve reached
                                 rides on each sample)

ONE PASS. This endpoint used to call SL.run() for counts and then re-score the
whole population to render, and a third time to A/B — 31-39s per request in
production. It now reads every scan out of the single scoring pass via
`SL.run(on_scan=...)`. Only the window A/B costs a second pass, because it asks a
genuinely second question.

READ-ONLY. `dry_run=True` is not a parameter — it is hardcoded. This endpoint
cannot write a suggestion, cannot touch ClickUp, and cannot move an aggregate.
"""
from __future__ import annotations

from ingest import predicates as _P
from fastapi import FastAPI, Query

MAX_ROWS = 200

# Per failure bucket. Enough to see the pattern, few enough that the response
# stays readable in a browser tab — the /api/diag/air-coverage lesson.
SAMPLES = 10


def _excerpt(text, n: int = 140) -> str:
    t = " ".join((text or "").split())
    return t if len(t) <= n else t[: n - 1] + "…"


def attach(app: FastAPI) -> None:

    @app.get("/api/diag/suggest-preview")
    def suggest_preview(
        limit: int = Query(25, ge=1, le=MAX_ROWS, description="Pairs to render."),
        min_score: float = Query(
            0.0, ge=0.0, le=1.0,
            description="Floor for the rendered pairs. 0 shows the near-misses too, "
                        "which is where the threshold is actually decided."),
        tickets: int = Query(
            0, ge=0, description="Cap tickets scored. 0 = the whole pilot population."),
        compare_window: str = Query(
            "", description="'back,fwd' — score again at this window and report how "
                            "many tickets change their TOP match. e.g. '1,14'"),
    ) -> dict:
        """The pilot's proposals, rendered, plus the reasons for every non-proposal."""
        from ingest import title_candidates as TC  # noqa: PLC0415
        from matcher import suggest_links as SL  # noqa: PLC0415
        from matcher import ticket_adapter as TA  # noqa: PLC0415

        # ONE PASS. The previous version called SL.run() for the counts and then
        # re-scored the whole population once to render and again to A/B — three
        # full passes, measured at 31-39s in production. run(on_scan=...) hands
        # back every scan as it happens, so rendering is free.
        def collector():
            seen: dict = {}
            order: list = []

            def collect(o, scan):
                seen[o["content_id"]] = (o, scan)
                order.append(o["content_id"])

            return seen, order, collect

        seen, order, collect = collector()
        stats = SL.run(dry_run=True, limit=(tickets or None), on_scan=collect)

        rows: list = []
        unusable_samples: list = []
        empty_window_samples: list = []
        none_admitted_samples: list = []
        base: dict = {}

        for cid in order:
            o, scan = seen[cid]
            hook = _excerpt(o["title_hook"] or o["title"])

            # WHY NOTHING WAS PROPOSED, in the three flavours that need three
            # different fixes. Samples are capped: this is a diagnosis, not a dump.
            if not scan["usable"]:
                if len(unusable_samples) < SAMPLES:
                    unusable_samples.append({
                        "content_id": cid,
                        "reason": scan["reason"],
                        "text_source": scan["text_source"],
                        "content_tokens": scan["ticket_tokens"],
                        "title": _excerpt(o["title"]),
                        "title_hook": _excerpt(o["title_hook"]),
                        "clickup_url": o["clickup_url"],
                    })
                continue

            if not scan["candidates"]:
                if len(empty_window_samples) < SAMPLES:
                    empty_window_samples.append({
                        "content_id": cid,
                        "ticket_text": hook,
                        "platform": o["eff_platform"],
                        "title_format": o["title_format"],
                        "asset_type": o["asset_type"],
                        "date_done": o["date_done"],
                        "went_live_at": o["went_live_at"],
                        "clickup_url": o["clickup_url"],
                    })
                continue

            # NONE ADMITTED: A.I.R. scored posts and its OWN net (tau /
            # is_candidate) admitted none of them. This read `not scan["scored"]`,
            # which stopped being the same question on 2026-10-04 when scan_ticket
            # began RETAINING the sub-bar tail as `considered` instead of deleting
            # it — `scored` is no longer empty, so the fact must be read off the
            # BANDS. Same redefinition as matcher/suggest_links; the rule has one
            # meaning and now two readers agree on it.
            if not any(b in _P.BANDS_DEFAULT_QUEUE for _, b, _, _ in (scan["scored"] or [])):
                # The BEST p_approve is the number that says whether the scorer
                # was close or nowhere.
                if len(none_admitted_samples) < SAMPLES and scan["best"]:
                    s, bd, cand = scan["best"]
                    none_admitted_samples.append({
                        "content_id": cid,
                        "ticket_text": hook,
                        "content_tokens": scan["ticket_tokens"],
                        "candidates_scored": scan["candidates"],
                        "best_p_approve": round(s, 4),
                        "best_permalink": cand.permalink,
                        "best_post_caption": _excerpt(cand.caption),
                        "best_breakdown": bd,
                        "clickup_url": o["clickup_url"],
                    })
                continue

            base[cid] = scan["scored"]
            s, band, cand, bd = scan["scored"][0]
            if s < min_score:
                continue
            t = TA.from_ticket(o)
            rows.append({
                "score": round(s, 4),
                "band": band,
                "content_id": cid,
                "clickup_url": o["clickup_url"],
                "ticket_text": hook,
                "text_source": t["text_source"],
                "ticket_duration_secs": ((t["side"] or {}).get("fields") or {}).get("duration_seconds"),
                "post_id": cand.post_id,
                "post_source": cand.source,
                "permalink": cand.permalink,
                "post_caption": _excerpt(cand.caption),
                "post_published_at": cand.published_at,
                "post_duration_secs": cand.duration_secs,
                "breakdown": bd,
            })
            rest = scan["scored"]
            if len(rest) > 1:
                rows[-1]["runner_up"] = {
                    "post_id": rest[1][2].post_id,
                    "score": round(rest[1][0], 4),
                    "margin": round(s - rest[1][0], 4),
                    "permalink": rest[1][2].permalink,
                    "post_caption": _excerpt(rest[1][2].caption),
                }
                rows[-1]["ambiguous"] = (s - rest[1][0]) < SL.AMBIGUOUS_MARGIN

        rows.sort(key=lambda r: -r["score"])

        out: dict = {
            "READ_ONLY": "this endpoint cannot write a suggestion or touch ClickUp",
            "scope": stats["scope"],
            "window": {"back_days": TC.WINDOW_BACK_DAYS,
                       "fwd_days": TC.WINDOW_FWD_DAYS},
            # A.I.R.'s bands as served on this run; nothing here is pinned locally.
            "bands": {"suggested": "p_approve >= tau", "tau": stats["tau"],
                      "review": "A.I.R. is_candidate (content evidence)",
                      "air_model_version": stats["air_model_version"],
                      "air_build": stats["air_build"]},
            "evidence": {
                "tickets_with_asset_image": stats["tickets_with_asset_image"],
                "asset_image_reasons": stats["asset_image_reasons"],
                "candidates_scored": stats["candidates_scored"],
                "candidates_resolved_by_air": stats["candidates_resolved_by_air"],
                "unresolved_refs": stats["unresolved_refs"],
                "tickets_truncated": stats["tickets_truncated"],
            },
            "population": {
                "tickets_in_scope": stats["tickets"],
                "scored": stats["tickets_scored"],
                "unusable_ticket": stats["tickets_abstained"],
                "no_candidates_in_window": stats["tickets_no_candidates_in_window"],
                "candidates_scored_none_admitted": stats["tickets_none_admitted"],
            },
            "why_unusable": stats["unusable_reasons"],
            "none_admitted": {"samples": none_admitted_samples},
            "no_candidates_samples": empty_window_samples,
            "unusable_samples": unusable_samples,
            "counts": {"suggested": stats["suggested"],
                       "review": stats["review"],
                       "contested_posts": stats["contested_posts"],
                       "ambiguous_tickets": stats["ambiguous_tickets"]},
            "ambiguous_margin": SL.AMBIGUOUS_MARGIN,
            "rendered": len(rows[:limit]),
            "pairs": rows[:limit],
        }

        if not compare_window:
            return out

        try:
            b2, f2 = (int(x) for x in compare_window.split(","))
        except (ValueError, TypeError):
            out["window_ab"] = {"error": "compare_window must be 'back,fwd'"}
            return out

        # The A/B is the ONLY thing that legitimately costs a second pass: it is a
        # second question ("what would a different window have chosen"), not a
        # second rendering of the first answer.
        seen2, order2, collect2 = collector()
        SL.run(dry_run=True, limit=(tickets or None), back_days=b2, fwd_days=f2,
               on_scan=collect2)
        alt = {cid: seen2[cid][1]["scored"] for cid in order2
               if seen2[cid][1]["scored"]}

        flips, gained, lost = [], 0, 0
        for cid in set(base) | set(alt):
            a = base.get(cid, [])
            b = alt.get(cid, [])
            if a and not b:
                lost += 1
                continue
            if b and not a:
                gained += 1
                continue
            if a[0][2].post_id != b[0][2].post_id:
                row = seen.get(cid) or seen2.get(cid)
                o = row[0] if row else None
                flips.append({
                    "content_id": cid,
                    "ticket_text": _excerpt(
                        (o["title_hook"] or o["title"]) if o is not None else ""),
                    "at_default": {"post_id": a[0][2].post_id,
                                   "score": round(a[0][0], 4),
                                   "permalink": a[0][2].permalink},
                    "at_compare": {"post_id": b[0][2].post_id,
                                   "score": round(b[0][0], 4),
                                   "permalink": b[0][2].permalink},
                })
        out["window_ab"] = {
            "default": {"back_days": TC.WINDOW_BACK_DAYS,
                        "fwd_days": TC.WINDOW_FWD_DAYS,
                        "tickets_with_a_match": len(base)},
            "compare": {"back_days": b2, "fwd_days": f2,
                        "tickets_with_a_match": len(alt)},
            "top_match_changed": len(flips),
            "only_matched_at_compare": gained,
            "only_matched_at_default": lost,
            "verdict": (
                "0 changed winners — the wider window is free recall"
                if not flips else
                f"{len(flips)} ticket(s) change their top match; inspect them "
                "before widening"),
            "flips": flips[:25],
        }
        return out

"""What a confidence score has ACTUALLY been worth, measured.

THE PROBLEM. The review card showed `SUGGESTED 99%` — A.I.R.'s raw p_approve,
rendered as a percentage, which a reader reasonably takes as "99% likely right".
Measured over 893 complete-and-unlinked tickets (517 scored), 2026-10-04, single
code vintage, all gates verified:

    score shown     n     A.I.R. claims    actually right
    0.3-0.4        34        35%              59%
    0.6-0.7        39        65%              56%
    0.7-0.8        81        76%              68%
    0.8-0.9       219        85%              76%
    0.9-1.0        75        93%              53%   <- the number on the card

It is not merely miscalibrated, it is INVERTED at the top: the
highest-confidence bucket is the least accurate of the five measurable ones.
Reproduced twice independently — the 2026-10-03 run put the same buckets at 52%
and 75% and every bucket moved by less than 0.05 between runs.

WHY THE TOP BUCKET IS WORST — diagnosed per case, 2026-10-04. The 22.9-point gap
to 0.8-0.9 splits almost evenly between two different failures:

  * RECALL, 47% of the gap. The human's post is not in the candidate pool at all
    in 29.3% of 0.9-1.0 cases vs 15.1% of 0.8-0.9 (z=2.73, p=0.0063). Of 131
    such cases across all buckets, 125 (95.4%) had the true post in the replica,
    on the ticket's own platform, inside the window — the pool simply did not
    contain it. We ask A.I.R. for top_k=25 and it returns a median of 1 and a
    maximum of 8, so this ceiling is in A.I.R.'s retrieval, not in our request,
    and not something this repo can raise.
  * RANKING, 44% of the gap. Even when the truth IS in the pool, top1 is 75.5%
    here against 89.8% at 0.8-0.9 (z=-2.70, p=0.0069). These are the
    multi-candidate tickets — 74% of the bucket vs 46% — with a SMALLER
    top-to-runner-up margin (0.207 vs 0.302). A high p_approve is produced by a
    ticket whose creative was cross-posted with near-identical captions: the
    text matches strongly, but it matches several posts strongly. 54% of the
    in-pool errors here are a same-lineage sibling — the right creative, the
    wrong row.

So a 0.9+ score is best read as "the right CREATIVE is almost certainly in
view", not "this row is the one". That is why the compare pane shows both
creatives side by side and why the reviewer, not the score, picks the row.

WHAT THIS MODULE DOES AND DOES NOT DO. It does NOT introduce a second threshold
or re-rank anything — p_approve remains the single ranking key and the bands
remain A.I.R.'s own cuts (the ONE CONFIDENCE NUMBER rule). It changes only what
the UI CLAIMS, replacing an unearned probability with the measured hit-rate for
that score's bucket, carrying its sample size so a reviewer can weigh it.

TWO HONESTY RULES, both load-bearing:
  * MIN_N. Five of the ten buckets have n < 30. A rate from n=2 is noise dressed
    as a measurement, which is the same crime as the 99%. Below MIN_N this
    returns None and the UI says "not yet measured" rather than a number.
  * WHAT "RIGHT" MEANS. Correct = the top candidate is the EXACT post row the
    human linked. A cross-posted sibling (same creative, different platform)
    counts as wrong, and on the lineage-known subset that distinction is worth
    6.8 points (69.2% exact vs 76.0% right-creative) — so these rates are a
    FLOOR on "picked the right creative". The UI must say so; a number whose
    definition is hidden is how we got here.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Optional

# Below this the bucket is noise, not evidence. 30 is the smallest sample where
# a proportion carries a usable confidence interval; the four buckets under it
# (n = 4, 8, 13, 27) are reported as unmeasured rather than as a number.
MIN_N = 30

_CACHE: dict = {"loaded": False, "curve": None, "meta": None}


def curve_path() -> Path:
    override = os.environ.get("CALIBRATION_CURVE_PATH")
    if override:
        return Path(override)
    return Path(__file__).resolve().parent.parent / "data" / "calibration_curve.json"


def _load() -> None:
    if _CACHE["loaded"]:
        return
    _CACHE["loaded"] = True
    try:
        d = json.loads(curve_path().read_text())
        _CACHE["curve"] = d.get("curve") or []
        _CACHE["meta"] = {k: d.get(k) for k in
                          ("generated_at", "n_scored", "tau", "top1_rate",
                           "precision_at_tau", "cells", "cells_basis",
                           # (rank x score decile), measured on EVERY ranked
                           # candidate. The only table that describes a card a
                           # reviewer STEPPED to.
                           "rank_cells", "rank_cells_basis")}
    except Exception:  # noqa: BLE001 — no curve is a reason to say nothing, not to 500
        _CACHE["curve"] = None
        _CACHE["meta"] = None


def reset_cache() -> None:
    _CACHE.update(loaded=False, curve=None, meta=None)


# MARGIN BANDS — the second dimension, and the one that carries more signal than
# the score does.
#
# 🔴 WHY A SECOND DIMENSION AT ALL. The curve bucketed on the top candidate's
# score alone, and that average hid a factor-of-two difference. Measured over
# 831 scored tickets, INSIDE the single 0.8-0.9 bucket:
#
#     margin >= 0.40   n=149   88.6%   [82-93]
#     margin <  0.05   n= 24   41.7%   [24-61]
#
# Both halves were shown the SAME "76%". A 0.5-scoring card that separated from
# its field (92.3%) was being told it was less reliable than a 0.85 card that did
# not (41.7%). The margin is `score - runner_up_score` — how far the winner stood
# clear of the next candidate for the SAME ticket — and `alone` means the ticket
# had exactly one candidate, so there was nothing to stand clear of.
#
# This is the same defect as every other one this file was built for: a rate
# averaged over two populations is not a rate for either.
MARGIN_BANDS = (
    ("alone", None, None),          # one candidate: no runner-up exists
    ("wide", 0.40, None),
    ("clear", 0.20, 0.40),
    ("near", 0.05, 0.20),
    ("tight", None, 0.05),
)


def margin_band(score: Optional[float], runner_up: Optional[float]) -> Optional[str]:
    """Which margin band this pair sits in, or None when the score itself is absent.

    A NULL runner_up_score reads as "alone", and that is a statement about the
    WRITER, not a guess: matcher/suggest_links sets the column on every row it
    writes and leaves it NULL exactly when the ticket had no second candidate.
    Every row in the table was rewritten by the 2026-10-05 passes, so NULL means
    alone today.

    ⚠️ If a legacy row ever reappears with the column simply unset, it would be
    banded "alone" rather than refused — and `alone` is the most accurate band,
    so that is the one direction where this could flatter a card. The guard is
    that the cell must still reach MIN_N on its own before measured() uses it,
    and `alone` cells are built from rows that genuinely had one candidate.
    """
    if score is None:
        return None
    if runner_up is None:
        return "alone"
    try:
        m = float(score) - float(runner_up)
    except (TypeError, ValueError):
        return None
    for name, lo, hi in MARGIN_BANDS:
        if name == "alone":
            continue
        if (lo is None or m >= lo) and (hi is None or m < hi):
            return name
    return None


def _score_bucket(score) -> Optional[str]:
    try:
        s = float(score)
    except (TypeError, ValueError):
        return None
    lo = min(int(s * 10), 9) / 10.0
    return f"{lo:.1f}-{lo + 0.1:.1f}"


def measured(score: Optional[float],
             runner_up: Optional[float] = None,
             rank: Optional[int] = 0) -> Optional[dict]:
    """The measured hit-rate for this card, or None when unknown.

    Prefers the (score, margin) CELL and falls back to the score bucket when that
    cell is too thin to speak for itself. The fallback is deliberate and ordered:
    a specific-but-noisy cell is worse than a broader well-populated one, and
    both are better than a number we cannot support.

    None means "we have not measured this well enough to say", and the caller
    must render that as absence — never as a fallback to the raw score, which is
    the claim this whole module exists to stop making.

    🔴 `rank` IS NOT OPTIONAL INFORMATION — IT DECIDES WHETHER THERE IS AN
    ANSWER AT ALL. Every observation behind this curve was collected as:

        best_p   = the ticket's BEST candidate's score
        correct += 1 when the human's post was ranked FIRST

    (matcher/backtest.py). So a cell answers exactly one question — "given a
    ticket whose TOP candidate scored X, how often was that top candidate
    right?" — and it was never measured on second-best candidates. Applying it
    to a rank>0 row is a category error, and a SYSTEMATICALLY OPTIMISTIC one:
    a runner-up competes with its own rank-0 sibling for the same single truth,
    so its hit-rate must be strictly lower than the same score at rank 0, yet
    the curve would hand back the higher number. Until the runner-up population
    is measured on its own terms, the honest answer for rank > 0 is None.

    This also disambiguates a NULL `runner_up`, which means two different things
    depending on rank and MUST NOT be conflated:
        rank 0  + None  ->  genuinely the only candidate; `alone` is real
        rank >0 + None  ->  runner_up_score simply is not recorded for non-top
                            rows (matcher/suggest_links.py:694), so there is no
                            margin information — and emphatically not "alone",
                            since a BETTER sibling exists by definition.
    Measured 2026-10-05: zero `alone` cells have ever been fitted, because every
    backtest ticket had >= 2 ranked candidates. So `alone` arises ONLY at serve
    time, and before this guard it sent rank>0 rows to the score bucket while
    labelling them `alone` — one bad backtest away from an `alone` cell being
    fitted and applied to exactly the rows it does not describe.
    """
    _load()
    if rank:
        # 🔴 A NON-TOP CANDIDATE READS ITS OWN TABLE, NOT THE TOP-CANDIDATE ONE.
        # `curve` and `cells` were both measured as "given a ticket whose BEST
        # candidate scored X, how often was that best candidate right?" — so on a
        # stepped-to card they overstate badly. Measured 2026-10-06 over 907
        # tickets: at score 0.8-0.9 a rank-0 card is right ~76-88%, and a RANK-1
        # card at the same score is right 18.0% (n=39). Seventy points.
        #
        # `rank_cells` is the honest table: (rank, score decile) -> how often a
        # candidate at that position was the human's actual post. Still None when
        # the cell is too thin, because absence beats a number we cannot support.
        return _rank_measured(score, rank)
    if score is None or not _CACHE["curve"]:
        return None
    want = _score_bucket(score)
    if want is None:
        return None
    gen = (_CACHE["meta"] or {}).get("generated_at")

    # 1. the (score, margin) cell, when the curve carries cells and this one is
    #    populated enough to stand alone.
    band = margin_band(score, runner_up)
    cells = (_CACHE["meta"] or {}).get("cells") or []
    if band and cells:
        for row in cells:
            if row.get("bucket") == want and row.get("margin") == band:
                n = int(row.get("n") or 0)
                if n >= MIN_N:
                    return {"rate": row.get("empirical"), "n": n, "bucket": want,
                            "margin": band, "claimed": row.get("predicted"),
                            "basis": "score+margin", "generated_at": gen}
                break

    # 2. the score bucket alone.
    for row in _CACHE["curve"]:
        if row.get("bucket") == want:
            n = int(row.get("n") or 0)
            if n < MIN_N:
                return None
            return {"rate": row.get("empirical"), "n": n, "bucket": want,
                    "margin": band, "claimed": row.get("predicted"),
                    "basis": "score", "generated_at": gen}
    return None


def _rank_measured(score: Optional[float], rank: int) -> Optional[dict]:
    """The (rank, score decile) cell for a non-top candidate, or None.

    Ranks beyond the fitted table return None rather than borrowing the deepest
    fitted rank: a rank-30 card is not described by rank-24's observations, and
    inventing that would be the same overstatement this function exists to stop.
    """
    if score is None:
        return None
    want = _score_bucket(score)
    if want is None:
        return None
    gen = (_CACHE["meta"] or {}).get("generated_at")
    for row in ((_CACHE["meta"] or {}).get("rank_cells") or []):
        if int(row.get("rank", -1)) != int(rank) or row.get("bucket") != want:
            continue
        n = int(row.get("n") or 0)
        if n < MIN_N:
            return None
        return {"rate": row.get("rate"), "n": n, "bucket": want,
                "margin": None, "claimed": None, "rank": int(rank),
                "basis": "rank+score", "generated_at": gen}
    return None


def status() -> dict:
    """Provenance for the UI footnote.

    A FOOTNOTE, so it carries numbers and not tables. `cells` is 32 rows and
    rides in _CACHE["meta"] for measured() to read; shipping it here would put
    the whole calibration table into every queue, counts and detail response —
    caught by tests/web/test_queue_payload_split, which requires the counts
    endpoint to stay a fraction of the queue.
    """
    _load()
    m = {k: v for k, v in (_CACHE["meta"] or {}).items()
         if k not in ("cells", "cells_basis", "rank_cells", "rank_cells_basis")}
    m["cells_available"] = len([c for c in ((_CACHE["meta"] or {}).get("cells") or [])
                                if int(c.get("n") or 0) >= MIN_N])
    # rank_cells is 207 rows — six times `cells`, which was already too big to
    # ship. Same rule, counted not carried.
    m["rank_cells_available"] = len(
        [c for c in ((_CACHE["meta"] or {}).get("rank_cells") or [])
         if int(c.get("n") or 0) >= MIN_N])
    m["available"] = bool(_CACHE["curve"])
    m["min_n"] = MIN_N
    m["basis"] = ("exact post match against human-confirmed pairs; a cross-posted "
                  "sibling counts as a miss, so these are a floor")
    return m

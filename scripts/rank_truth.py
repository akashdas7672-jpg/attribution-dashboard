"""Where does the human's ACTUAL post rank among our candidates? Live data only.

    python scripts/rank_truth.py

NO BACKTEST, NO REPLAY, NO PROXY METRIC. Operator, 2026-10-05: "do not introduce
any additional proxy metrics or extrapolation layers, in fact aim to do the
inverse ... refine down to the critical actual live sync post rank actuals tied
to completed unlinked tickets where 'truth' validation is the system ranking
compared against human affirmed post actuals linkages tied to tickets".

So the ground truth here is the thing itself: a completed ticket that a human
LINKED to a real post. For each one we already hold the matcher's ranked
candidates, so the rank of the human's actual post among them is a direct
observation — no scoring is re-run and nothing is inferred.

🔴 THE POPULATION EXCLUDES OUR OWN AFFIRMS, OR THE MEASUREMENT IS CIRCULAR.
77 tickets were linked by a human clicking a card in this very UI, and the card
they clicked was almost always the one we ranked first. Counting those would
measure our own presentation order, not our accuracy. The population is
therefore tickets linked by OTHER routes (ClickUp ingest, the legacy accept
path) — roughly 900 — where the human's choice was made independently of our
ranking and is a genuine held-out label.

IDENTITY IS BY post_key, NOT post_id. link_suggestions.post_id is an A.I.R. id
(`air:IG:x`) and the human's link is a URL; the two id spaces are disjoint by
construction. web.api.post_key normalises both sides to one canonical key,
which is the same function every accept path already compares on.

ALL STATUSES COUNT. A linked ticket's rows were moved to superseded/held by
exclusivity.resolve_ticket, so filtering to `pending` would discard exactly the
tickets that have ground truth.

WHAT IT ANSWERS:
  1. top-1 accuracy on real human links — the north-star number;
  2. the rank distribution of truth, which decides whether retaining
     lower-ranked candidates is load-bearing or dead weight;
  3. a RANK-AWARE hit rate conditioned on a candidate's OWN score — the
     measurement the UI currently has to render as absence.
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from db import db  # noqa: E402
from web.api import post_key  # noqa: E402


def _biased_and_pool(conn, ours):
    """The two things the live table CAN answer about rank.

    The first is PRESENTATION-BIASED and is labelled as such: a reviewer is shown
    the rank-0 card first, so affirms concentrate there for reasons that have
    nothing to do with accuracy. It is still informative in one direction — an
    affirm at rank > 0 is positive proof that a reviewer rejected the top pick
    and the retained tail earned its keep on that ticket. A tail that never
    produces one is dead weight, and that is the question being asked.
    """
    from web.api import post_key as _pk  # noqa: PLC0415,F401

    print("\nRANKS A HUMAN ACTUALLY DECIDED, through this UI (presentation-biased:")
    print("the rank-0 card is shown first, so affirms concentrate there by design;")
    print("an affirm at rank>0 is nonetheless PROOF the tail was load-bearing):")
    rows = list(conn.execute(
        "SELECT status, rank, score, COUNT(*) AS n FROM link_suggestions "
        "WHERE decided_by LIKE '%@%' GROUP BY status, rank ORDER BY status, rank"))
    if not rows:
        print("   no human decisions recorded.")
    for r in rows:
        print("   %-10s rank %-3d  %d decision(s)" % (r["status"], r["rank"] or 0, r["n"]))
    tail_aff = sum(r["n"] for r in rows if r["status"] == "affirmed" and (r["rank"] or 0) > 0)
    all_aff = sum(r["n"] for r in rows if r["status"] == "affirmed")
    if all_aff:
        print("   -> %d of %d affirms (%.1f%%) were NOT the top candidate"
              % (tail_aff, all_aff, 100 * tail_aff / all_aff))

    print("\nRANK COMPOSITION OF THE LIVE PENDING POOL — the tail's actual size:")
    tot = conn.execute("SELECT COUNT(*) FROM link_suggestions WHERE status='pending'"
                       ).fetchone()[0]
    top = conn.execute("SELECT COUNT(*) FROM link_suggestions WHERE status='pending' "
                       "AND rank = 0").fetchone()[0]
    print("   rank 0 : %6d  (%.1f%%)" % (top, 100 * top / tot if tot else 0))
    print("   rank >0: %6d  (%.1f%%)  <- retained only to feed the stepper"
          % (tot - top, 100 * (tot - top) / tot if tot else 0))
    print("\n   score distribution of the rank>0 tail (its own p_approve):")
    buckets = {}
    for r in conn.execute("SELECT score FROM link_suggestions WHERE status='pending' "
                          "AND rank > 0 AND score IS NOT NULL"):
        b = min(int(float(r["score"]) * 10), 9)
        buckets[b] = buckets.get(b, 0) + 1
    n = sum(buckets.values()) or 1
    for b in sorted(buckets, reverse=True):
        print("     %.1f-%.1f  %6d  (%4.1f%%)" % (b / 10, (b + 1) / 10, buckets[b],
                                                  100 * buckets[b] / n))
    hi = sum(v for k, v in buckets.items() if k >= 7)
    print("   -> %d of %d (%.1f%%) of the tail scores >= 0.70" % (hi, n, 100 * hi / n))


def main(argv) -> int:
    with db.get_connection() as conn:
        # Tickets a human linked, by route. `ours` is the circular subset.
        ours = {r[0] for r in conn.execute(
            "SELECT DISTINCT content_id FROM link_suggestions "
            "WHERE status = 'affirmed' AND decided_by LIKE '%@%'")}
        truth = {}
        for r in conn.execute(
                "SELECT content_id, permalink FROM posts "
                "WHERE source = 'clickup' AND permalink IS NOT NULL "
                "AND content_id IS NOT NULL"):
            k = post_key(r["permalink"]) or r["permalink"]
            truth.setdefault(r["content_id"], set()).add(k)
        independent = {cid: keys for cid, keys in truth.items() if cid not in ours}
        print("tickets a human linked          : %d" % len(truth))
        print("  linked by a card in this UI   : %d  (EXCLUDED — circular)" % len(ours & set(truth)))
        print("  linked by other routes        : %d  <- the held-out population"
              % len(independent))

        # Every candidate we ever offered those tickets, in rank order.
        cands = {}
        for r in conn.execute(
                "SELECT content_id, rank, score, permalink, band, status "
                "FROM link_suggestions WHERE permalink IS NOT NULL "
                "ORDER BY content_id, rank"):
            if r["content_id"] in independent:
                cands.setdefault(r["content_id"], []).append(r)
        print("  ...of which we offered candidates for: %d" % len(cands))

        hist, found, scored = {}, 0, 0
        # rank -> list of (own score, was_it_the_truth) for the rank-aware rate
        by_rank = {}
        miss_examples = []
        for cid, rows in cands.items():
            keys = independent[cid]
            scored += 1
            hit_rank = None
            for row in rows:
                k = post_key(row["permalink"]) or row["permalink"]
                is_truth = k in keys
                rk = row["rank"] or 0
                by_rank.setdefault(rk, []).append((row["score"], is_truth))
                if is_truth and hit_rank is None:
                    hit_rank = rk
            if hit_rank is None:
                hist["miss"] = hist.get("miss", 0) + 1
                if len(miss_examples) < 3:
                    miss_examples.append((cid, len(rows)))
            else:
                found += 1
                hist[hit_rank] = hist.get(hit_rank, 0) + 1

        print("\nTICKETS WITH A HELD-OUT LABEL AND CANDIDATES: %d" % scored)
        if not scored:
            print("""
🔴 ZERO, AND IT IS STRUCTURAL — NOT A BUG IN THE DATA.

The matcher's own scope is `... AND unlinked_sql(content)`
(ingest/title_candidates.matchable_orphan_where), so a ticket that is ALREADY
LINKED is never scored and never receives candidates. Predictions and labels are
therefore mutually exclusive populations by construction:

    we PREDICT for unlinked tickets   (no label to check against)
    we have LABELS for linked tickets (no prediction was ever made)

So "compare the live ranking against human affirmed actuals" cannot be answered
from this table at all. The only way to obtain a prediction for a ticket whose
answer is already known is to SCORE it — which is exactly what
matcher/backtest.py does, and why it exists. That is not a proxy metric or an
extrapolation layer: it runs the same A.I.R. scorer on the same ticket and asks
where the known-true post landed. It is the necessary step, not an added one.

WHAT IS MEASURABLE RIGHT NOW is below: the ranks a human actually accepted
through this UI, and the rank composition of the live pool.""")
            _biased_and_pool(conn, ours)
            return 0

        print("\nWHERE THE HUMAN'S ACTUAL POST RANKED:")
        print("  %-12s %8s %8s" % ("rank", "tickets", "share"))
        for k in sorted((x for x in hist if x != "miss"), key=lambda v: v):
            print("  %-12s %8d %7.1f%%" % ("rank %d" % k, hist[k], 100 * hist[k] / scored))
        if "miss" in hist:
            print("  %-12s %8d %7.1f%%  (truth not among our candidates at all)"
                  % ("not found", hist["miss"], 100 * hist["miss"] / scored))

        top1 = hist.get(0, 0)
        print("\n  TOP-1 ACCURACY on real human links: %d/%d = %.1f%%"
              % (top1, scored, 100 * top1 / scored))
        if found:
            print("  of the %d where truth WAS present, %.1f%% were rank 0"
                  % (found, 100 * top1 / found))
            tail = found - top1
            print("  TAIL (truth present but NOT rank 0): %d tickets = %.1f%% of all scored"
                  % (tail, 100 * tail / scored))

        print("\nIS THE TAIL LOAD-BEARING? What the truth's own score looked like when")
        print("it was NOT the top candidate — if these are uniformly low, a confidence")
        print("floor would shed the tail without losing real matches:")
        tail_scores = [s for rk, obs in by_rank.items() if rk > 0
                       for s, t in obs if t and s is not None]
        top_scores = [s for s, t in by_rank.get(0, []) if t and s is not None]
        for label, xs in (("truth at rank 0", top_scores), ("truth at rank >0", tail_scores)):
            if xs:
                xs = sorted(xs)
                print("  %-18s n=%-5d min=%.3f  median=%.3f  max=%.3f"
                      % (label, len(xs), xs[0], xs[len(xs) // 2], xs[-1]))
            else:
                print("  %-18s n=0" % label)

        print("\nRANK-AWARE HIT RATE, measured — not extrapolated. For each rank, how")
        print("often a candidate AT that rank was the human's actual post:")
        print("  %-8s %9s %9s %9s" % ("rank", "cands", "were truth", "rate"))
        for rk in sorted(by_rank):
            obs = by_rank[rk]
            hits = sum(1 for _s, t in obs if t)
            label = "rank %d" % rk if rk < 10 else "rank %d+" % rk
            print("  %-8s %9d %9d %8.1f%%" % (label, len(obs), hits, 100 * hits / len(obs)))
            if rk >= 9:
                break

        print("\nAND BY (rank, score decile) — the cell a rank-aware card would read:")
        cells = {}
        for rk, obs in by_rank.items():
            for s, t in obs:
                if s is None:
                    continue
                b = min(int(float(s) * 10), 9)
                key = (0 if rk == 0 else 1, b)
                d = cells.setdefault(key, [0, 0])
                d[0] += 1
                d[1] += 1 if t else 0
        print("  %-10s %-10s %7s %7s %8s" % ("rank", "score", "n", "truth", "rate"))
        for (rgrp, b) in sorted(cells):
            n, h = cells[(rgrp, b)]
            if n < 10:
                continue
            print("  %-10s %-10s %7d %7d %7.1f%%"
                  % ("0" if rgrp == 0 else ">0", "%.1f-%.1f" % (b / 10, (b + 1) / 10),
                     n, h, 100 * h / n))
        print("\n(cells with n<10 omitted; nothing here is smoothed or imputed)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))

"""The queue's ORDER must agree with the number on the card.

THE CONTRADICTION (operator, 2026-10-04): "please optimize the order to be self
consistent and without contradiction".

The queue sorted on A.I.R.'s raw p_approve while the card displayed the MEASURED
rate for that score's bucket — and the measured rate is NOT monotonic in the
score. Over 509 confirmed pairs:

    0.8-0.9   75.2%  (n=202)
    0.9-1.0   52.0%  (n=75)     z=3.72, p=0.0002, CIs do not overlap

So the reviewer met the LEAST reliable cards first, each announcing "52%
confidence" while sitting at the top of the queue. Ranked-first and 52%-likely
cannot both be true, and resolving that is not the reviewer's job.

NO NEW NUMBER IS INTRODUCED. measured_rate is already computed and already
displayed; the order now follows it, with p_approve as the tiebreak INSIDE a
bucket — where every card shows the same percentage and the raw score is the
only thing that separates them.

🔴 AND THE SECOND DEFECT, WHICH THIS TEST ORIGINALLY ASSERTED AS A REQUIREMENT.
There are TWO orders and they are not the same key:

    WITHIN a ticket   (rank, -measured, -score)   rank 0 is THIS ticket's best
    ACROSS tickets    (-measured, -score)         rank is NOT comparable here

The first version used one key for both, so `rank` led the cross-ticket
comparison. Reject a ticket's rank-0 candidate and its best REMAINING option has
rank 1 — which sorts after every ticket still holding a rank-0 candidate, at any
confidence. Measured live after two real rejections:

    clickup:86e2dj3jq   best remaining 0.88, suggested, shows 75%
                        -> position 832 of 859

A 75% card — the same confidence as the cards at the top — buried at 832 because
one candidate above it had been decided. The operator reported tickets dropping
out of their ranked position after a reject and was right.

The old test missed it twice over: it compared cards in a FLAT LIST (never two
tickets), and its last section asserted a single shared key was used for both levels,
pinning the bug in place. It now builds real groups and checks their order.

    ./.venv/bin/python tests/web/test_queue_order_matches_display.py
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

TMP = Path(tempfile.mkdtemp(prefix="qorder_"))
os.environ["ATTRIBUTION_DB_PATH"] = str(TMP / "t.db")
os.environ["USAGE_DB_PATH"] = str(TMP / "usage.db")

import inspect  # noqa: E402

from web.suggestions import (  # noqa: E402
    _confidence_key,
    _within_ticket_key,
)

FAILED = 0


def check(name, got, want):
    global FAILED
    ok = got == want
    if not ok:
        FAILED += 1
    print(f"  {'ok' if ok else 'FAIL'}: {name}" + ("" if ok else f" — got {got!r}, want {want!r}"))


def card(score, measured, rank=0, cid="x"):
    return {"rank": rank, "score": score, "measured_rate": measured, "content_id": cid}


print("the MEASURED rate leads — the real production inversion")
hi_score_low_conf = card(0.95, 0.52)      # 0.9-1.0 band
lo_score_hi_conf = card(0.85, 0.752)      # 0.8-0.9 band
order = sorted([hi_score_low_conf, lo_score_hi_conf], key=_confidence_key)
check("the 75% card comes before the 52% card", order[0]["measured_rate"], 0.752)
check("...even though its raw score is LOWER", order[0]["score"], 0.85)

print("the raw score is the tiebreak INSIDE a bucket")
a, b = card(0.88, 0.752), card(0.81, 0.752)
check("same displayed %, higher raw score first",
      sorted([b, a], key=_confidence_key)[0]["score"], 0.88)

print("an UNMEASURED card sorts last — an unknown is not a recommendation")
known, unknown = card(0.45, 0.60), card(0.99, None)
check("measured beats unmeasured", sorted([unknown, known], key=_confidence_key)[0]["measured_rate"], 0.60)

print("WITHIN one ticket, rank still leads — rank 0 is that ticket's best")
r0, r1 = card(0.10, 0.10, rank=0), card(0.99, 0.99, rank=1)
check("rank 0 first inside a ticket", sorted([r1, r0], key=_within_ticket_key)[0]["rank"], 0)

print("ACROSS tickets, rank is NOT a term — the live 832-of-859 regression")
# A ticket whose rank-0 was rejected; its best REMAINING candidate is rank 1 @ 75%.
rejected_top = card(0.88, 0.752, rank=1, cid="clickup:86e2dj3jq")
fresh_75 = card(0.90, 0.752, rank=0, cid="fresh")
fresh_52 = card(0.97, 0.520, rank=0, cid="low")
order = sorted([fresh_52, rejected_top, fresh_75], key=_confidence_key)
check("the 75% rank-1 card beats the 52% rank-0 card",
      order.index(rejected_top) < order.index(fresh_52), True)
check("...and sits WITH the other 75%, not below every rank-0",
      [c["measured_rate"] for c in order], [0.752, 0.752, 0.520])

print("the two keys are genuinely different functions")


def _subscripts(fn):
    """String keys the function's CODE subscripts — docstring excluded.

    Deliberately AST, not a substring search. _confidence_key's docstring
    narrates the rank regression, so `"rank" in getsource(...)` is True for
    the comment that explains the fix — a test that reads prose grades the
    prose. This reads the body.
    """
    import ast
    import textwrap
    tree = ast.parse(textwrap.dedent(inspect.getsource(fn)))
    body = tree.body[0].body
    if (body and isinstance(body[0], ast.Expr)
            and isinstance(body[0].value, ast.Constant)
            and isinstance(body[0].value.value, str)):
        body = body[1:]          # drop the docstring
    return {n.slice.value for stmt in body for n in ast.walk(stmt)
            if isinstance(n, ast.Subscript) and isinstance(n.slice, ast.Constant)
            and isinstance(n.slice.value, str)}


check("cross-ticket key does not READ rank", "rank" in _subscripts(_confidence_key), False)
check("within-ticket key does READ rank", "rank" in _subscripts(_within_ticket_key), True)
check("positive control: the cross-ticket key reads the score",
      "score" in _subscripts(_confidence_key), True)
# The within-ticket key adds rank and DELEGATES the rest, so there is exactly one
# definition of "which candidate is better" — the control above caught an earlier
# version of this assertion that expected it to read `score` itself.
check("within-ticket key delegates confidence, never redefines it",
      "_confidence_key" in inspect.getsource(_within_ticket_key)
      and "measured_rate" not in _subscripts(_within_ticket_key), True)

print("NO new number: the keys read only fields the card already shows")
csrc = inspect.getsource(_confidence_key)
check("uses measured_rate", "measured_rate" in csrc, True)
check("uses score only as tiebreak", csrc.count("c[\"score\"]"), 1)
check("invents nothing else", "tau" in csrc or "band" in csrc, False)

print("and the queue applies the RIGHT key at each level")
qsrc = (ROOT / "web/suggestions.py").read_text()
check("candidates within a ticket use the rank-led key",
      'g["candidates"].sort(key=_within_ticket_key)' in qsrc, True)
check("tickets against each other use the confidence-only key",
      '_confidence_key(g["candidates"][0])' in qsrc, True)
check("🔴 the group sort must NOT carry rank",
      '_within_ticket_key(g["candidates"][0])' in qsrc,
      False)
check("no raw-score sort survives", '-(g["best_score"] or 0)' in qsrc, False)

print("FAIL" if FAILED else "PASS")
sys.exit(1 if FAILED else 0)

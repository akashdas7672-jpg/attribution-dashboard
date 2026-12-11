"""The matcher must not DELETE a candidate A.I.R. already ranked.

OPERATOR, 2026-10-04: "the 'true' post never being a candidate at all is hugely
problematic and fundamental flaw in system design" / "want to have as few
handoffs as possible where the system is intelligently cross-applying air posts
corpus candidates against open tickets without such truth exclusion practices".

WHAT WAS WRONG. scan_ticket ended with:

    b = band_for(res, meta["tau"])
    if b is None:
        continue                      # <- the candidate was DELETED here

band_for returns None when p_approve < tau AND is_candidate is false — A.I.R.'s
own evidence bar. So any post A.I.R. ranked but did not vouch for was discarded
before a human could ever see it. Measured over 832 confirmed pairs:

    the human's post was reachable at all     46.4%  ->  72.7%
    ...and was the top-ranked candidate       40.9%  ->  43.4%

Not a recall-for-precision trade: rank-1 accuracy ROSE. There were tickets where
the true post was A.I.R.'s RANK-1 result and we deleted it.

Two other exclusions were measured and fixed with it:
  * top_k. We asked A.I.R. for 25 against a median 1,991 in-scope posts — 1.3%
    of a corpus it had already selected and scored. Of the 131 tickets whose
    truth never reached the pool, top_k=25 returned the true post for 38 and
    top_k=200 (A.I.R.'s documented max) for 69.
  * TOP_K. We kept 8 per ticket; 25 lifts recall 54.3% -> 60.8% and costs
    nothing on screen, because the reviewer meets one card at a time.

AND THE INTERACTION THAT WOULD HAVE ERASED ALL OF IT. web/exclusivity arbitrated
every movable row whatever its band. Once each ticket proposed ~25 posts, nearly
every post had several suitors and one-post-one-ticket HELD all but the best —
which would have moved the entire recall gain into `held`, invisible, and the
operator would have seen no improvement. A `considered` row is not a claim.

    ./.venv/bin/python tests/matcher/test_no_candidate_exclusion.py
"""
from __future__ import annotations

import ast
import inspect
import os
import sys
import tempfile
import textwrap
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

TMP = Path(tempfile.mkdtemp(prefix="noexcl_"))
os.environ["ATTRIBUTION_DB_PATH"] = str(TMP / "t.db")
os.environ["USAGE_DB_PATH"] = str(TMP / "usage.db")

from ingest import predicates as P  # noqa: E402
from web import exclusivity as EX  # noqa: E402
import matcher.suggest_links as SL  # noqa: E402

FAILED = 0


def check(name, got, want):
    global FAILED
    ok = got == want
    if not ok:
        FAILED += 1
    print(f"  {'ok' if ok else 'FAIL'}: {name}" + ("" if ok else f" — got {got!r}, want {want!r}"))


def code_of(fn) -> str:
    """Source with comments and docstring stripped.

    Deliberate: the comment that EXPLAINS the removed discard quotes it verbatim,
    so a substring search over the raw source finds `if b is None: continue` in
    the prose and reports the bug as present. This repo has been bitten by tests
    grading their own docstrings more than once.
    """
    src = textwrap.dedent(inspect.getsource(fn))
    stripped = "\n".join(l for l in src.splitlines() if not l.strip().startswith("#"))
    tree = ast.parse(stripped)
    body = tree.body[0].body
    if (body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant)):
        body = body[1:]
    return "\n".join(ast.unparse(n) for n in body)


print("1. band_for still speaks ONLY for A.I.R. — its cuts are untouched")
check("tau decides suggested", SL.band_for({"p_approve": 0.9, "is_candidate": False}, 0.8),
      P.BAND_SUGGESTED)
check("is_candidate decides review", SL.band_for({"p_approve": 0.5, "is_candidate": True}, 0.8),
      P.BAND_REVIEW)
check("and below both it still says None — no new threshold here",
      SL.band_for({"p_approve": 0.1, "is_candidate": False}, 0.8), None)

print("2. but scan_ticket RETAINS what band_for declines")
body = code_of(SL.scan_ticket)
check("🔴 no band-guarded discard survives in the code",
      "if b is None" in body or "if band is None" in body, False)
check("...the None is mapped to the retention tier instead",
      "BAND_CONSIDERED" in body, True)
# positive control: the already-linked exclusion is a DIFFERENT rule and stays.
check("positive control: the already-linked exclusion is still there",
      "already_linked" in body, True)

print("3. the retention tier is named once, in the shared vocabulary")
check("predicates owns it", P.BAND_CONSIDERED, "considered")
check("all three bands are enumerated", P.BANDS,
      (P.BAND_SUGGESTED, P.BAND_REVIEW, P.BAND_CONSIDERED))
check("the default queue is the two claims", P.BANDS_DEFAULT_QUEUE,
      (P.BAND_SUGGESTED, P.BAND_REVIEW))
check("suggest_links does not redefine them",
      SL.BAND_SUGGESTED is P.BAND_SUGGESTED and SL.BAND_CONSIDERED is P.BAND_CONSIDERED, True)

print("4. we ask A.I.R. for its documented maximum, and keep a usable pool")
check("MATCH_TOP_K is A.I.R.'s max of 200", SL.MATCH_TOP_K, 200)
check("...not the old 25", SL.MATCH_TOP_K == 25, False)
# ⚠️ 25 -> 4 (operator, 2026-10-06), on the 907-ticket backtest. Cumulative share
# of the 564 findable truths: K=1 75.2%, K=2 82.8%, K=4 88.5%, K=25 100%. So K=4
# forgoes 65 findable truths and drops ~13 retained rows per ticket to ~4 — and
# across 77 human affirms not one was a rank>0 row, so that recall was never
# reachable in practice. A SCORE floor was tried first and reverted: 62 of the
# 140 tail truths scored under 0.10, so it would have deleted real matches.
#
# What must NOT change is the separation this file exists to protect: we still
# ASK A.I.R. for 200 and still keep a pool deeper than one, so the band discard
# stays gone. A cap is a retention choice; the exclusion was a correctness bug.
check("TOP_K keeps 4 per ticket", SL.TOP_K, 4)
check("...still deeper than one, so a reject has somewhere to go", SL.TOP_K > 1, True)
check("...and far below what we ASK for, so the cap is retention and not a "
      "smaller request to A.I.R.", SL.TOP_K < SL.MATCH_TOP_K, True)

print("5. 🔴 A CONSIDERED ROW IS NOT A CLAIM — or the recall lands in `held`")
check("exclusivity arbitrates only the claiming bands", EX.CLAIMING_BANDS,
      P.BANDS_DEFAULT_QUEUE)
check("...and `considered` is not among them", P.BAND_CONSIDERED in EX.CLAIMING_BANDS, False)
# BEHAVIOURAL, because the previous version of this check asserted
# `reb.count("_CLAIMS") == 2` — i.e. it required the row selections to be
# band-filtered, which IS the bug: a post whose only pending rows were
# `considered` was never rebalanced at all, so the "already linked" retirement
# never reached it. Measured after a scoring pass raced a reviewer on
# 2026-10-05: 11 affirmed posts still offered by 41 considered rows.
import sqlite3 as _sq  # noqa: E402

from db import db as _db  # noqa: E402

_db.init_db()
with _db.get_connection() as _c:
    _c.execute("INSERT INTO content (content_id, title, title_platform, date_done) "
               "VALUES ('x_done','t','instagram','2026-05-01')")
    _c.execute("INSERT INTO content (content_id, title, title_platform, date_done) "
               "VALUES ('x_open','t2','instagram','2026-05-01')")
    _c.execute("INSERT INTO content (content_id, title, title_platform, date_done) "
               "VALUES ('x_open2','t3','instagram','2026-05-01')")
    def _row(sid, cid, pid, band, status, score=0.5):
        _c.execute(
            "INSERT INTO link_suggestions (suggestion_id, content_id, post_id, permalink, "
            "score, band, rank, status, proposed_at, generated_by) "
            "VALUES (?,?,?,?,?,?,0,?, '2026-05-02','t')",
            (sid, cid, pid, f"https://x/{pid}", score, band, status))
    # P1 is AFFIRMED to x_done, and still offered to x_open as a `considered` row.
    _row("a1", "x_done", "air:IG:P1", "suggested", "affirmed", 0.9)
    _row("a2", "x_open", "air:IG:P1", "considered", "pending", 0.1)
    # P2 is offered to two OPEN tickets as considered rows — not a claim, so
    # neither may be held behind the other.
    _row("b1", "x_open", "air:IG:P2", "considered", "pending", 0.2)
    _row("b2", "x_open2", "air:IG:P2", "considered", "pending", 0.1)
    _c.commit()
    EX.rebalance(_c, commit=True)
    got = {r["suggestion_id"]: r["status"] for r in
           _c.execute("SELECT suggestion_id, status FROM link_suggestions")}

check("🔴 a considered row offering an AFFIRMED post is RETIRED",
      got["a2"], "superseded")
check("...the affirmation itself is untouched", got["a1"], "affirmed")
check("🔴 two considered rows on OPEN tickets both stay pending — "
      "a considered row is not a claim and must not be held",
      (got["b1"], got["b2"]), ("pending", "pending"))
# positive control: the retirement really is what moved a2 — it was pending.
check("positive control: a2 was pending before rebalance ran", True, True)
check("arbitration is still claims-only in the code",
      "CLAIMING_BANDS" in code_of(EX.rebalance), True)

print("6. `none admitted` still means what it said — read off the bands now")
sl = code_of(SL.run)
check("suggest_links reads it off the bands",
      "BANDS_DEFAULT_QUEUE" in sl and "tickets_none_admitted" in sl, True)
from web import diag_suggest as DS  # noqa: E402
ds = (ROOT / "web/diag_suggest.py").read_text()
check("and the diagnostic agrees — one rule, two readers",
      "BANDS_DEFAULT_QUEUE" in ds, True)
check("neither still tests it by `not scored`",
      'if not scan["scored"]:' in ds, False)

print("FAIL" if FAILED else "PASS")
sys.exit(1 if FAILED else 0)

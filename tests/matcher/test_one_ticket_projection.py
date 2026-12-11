"""The grader must read the SAME ticket row the matcher scores.

WHAT A SECOND PROJECTION COST (2026-10-03). Production read tickets through
matchable_orphans, whose SELECT computes `eff_platform` as an ALIAS —
LOWER(COALESCE(platform, title_platform)). The backtest wrote its own
`SELECT content.*`, which does not carry an alias. So the graded rows silently
lacked the one column the matcher scopes on, platform scoping never applied, and
an 883-pair run reported the OLD behaviour as the new one.

A grader that reads a different row from the thing it grades is not a
measurement. There is now ONE projection and the confirmed predicate is DERIVED
by inverting the orphan one, so the two populations cannot drift apart.

SELF-POLICING, not convention: these checks fail if anyone reintroduces a second
row shape or a hand-written inverse.

    ./.venv/bin/python tests/matcher/test_one_ticket_projection.py
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

TMP = Path(tempfile.mkdtemp(prefix="proj_"))
os.environ["ATTRIBUTION_DB_PATH"] = str(TMP / "t.db")
os.environ["USAGE_DB_PATH"] = str(TMP / "usage.db")

from db import db  # noqa: E402
from ingest import title_candidates as TC  # noqa: E402
from matcher import backtest as BT  # noqa: E402
from web import vocab  # noqa: E402

FAILED = 0


def check(name, got, want):
    global FAILED
    ok = got == want
    if not ok:
        FAILED += 1
    print(f"  {'ok' if ok else 'FAIL'}: {name}" + ("" if ok else f" — got {got!r}, want {want!r}"))


db.init_db()
c = db.get_connection()
for cid in ("t_open", "t_linked"):
    c.execute("INSERT INTO content(content_id,origin,pipeline,clickup_status,title,title_hook,"
              "platform,title_format,date_done) VALUES(?,'clickup','main','complete',?,?,"
              "'instagram','reel','2026-06-01')", (cid, cid, f"hook {cid}"))
c.execute("INSERT INTO posts(post_id,content_id,platform,permalink,source) "
          "VALUES('p1','t_linked','instagram','https://www.instagram.com/p/X/','clickup')")
c.commit()

orph = TC.matchable_orphans(c, vocab.SCOPE_PILOT)
conf = TC.confirmed_pairs(c, vocab.SCOPE_PILOT)

print("the two populations are exact complements")
check("orphans are the UNLINKED ticket", [r["content_id"] for r in orph], ["t_open"])
check("confirmed are the LINKED ticket", [r["content_id"] for r in conf], ["t_linked"])
check("no ticket is in both", set(r["content_id"] for r in orph) &
      set(r["content_id"] for r in conf), set())

print("ONE PROJECTION — the grader reads the row the matcher scores")
check("identical columns, bar the ground-truth it adds",
      set(conf[0].keys()) - {"truth_permalink"}, set(orph[0].keys()))
check("and eff_platform — the alias that broke it — is in BOTH",
      ("eff_platform" in orph[0].keys(), "eff_platform" in conf[0].keys()), (True, True))
check("ground truth travels with the confirmed row",
      conf[0]["truth_permalink"], "https://www.instagram.com/p/X/")

print("the backtest uses the SHARED builder, not its own SQL")
# Checked on the AST, not the file text. A substring search cannot tell a
# reference from a docstring describing the bug — which has now bitten this
# session three times. Any string LITERAL in the module that selects from
# content would be a second row-builder.
import ast as _ast  # noqa: E402

bt = (ROOT / "matcher/backtest.py").read_text()
_tree = _ast.parse(bt)
_sql = [n.value for n in _ast.walk(_tree)
        if isinstance(n, _ast.Constant) and isinstance(n.value, str)
        and "FROM content" in n.value.upper()]
check("no SQL literal in the backtest selects tickets itself", _sql, [])
check("it calls the shared builder", "from ingest.title_candidates import confirmed_pairs" in bt, True)
check("and gets the same rows", [r["content_id"] for r in
      BT._confirmed_pairs(c, vocab.SCOPE_PILOT, None)], ["t_linked"])

print("the inverse is DERIVED, and refuses to guess if the clause moves")
check("derived from the orphan predicate",
      "matchable_orphan_where(statuses)" in
      (ROOT / "ingest/title_candidates.py").read_text(), True)
_orig = TC.matchable_orphan_where
TC.matchable_orphan_where = lambda statuses=None: "origin = 'clickup'"   # clause gone
try:
    TC.confirmed_pairs_where(vocab.SCOPE_PILOT)
    check("an un-invertible predicate RAISES rather than grading the wrong set", False, True)
except RuntimeError as exc:
    check("an un-invertible predicate RAISES rather than grading the wrong set",
          "could not invert" in str(exc), True)
finally:
    TC.matchable_orphan_where = _orig

print("FAIL" if FAILED else "PASS")
sys.exit(1 if FAILED else 0)

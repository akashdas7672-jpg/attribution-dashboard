"""A scoring pass must not propose work a human finished while it was running.

WHAT HAPPENED, 2026-10-05. A suggest_links pass I started overlapped the
operator's review session. `orphans` and `linked` are read at the START of a run
and a full pass takes ~15 minutes, so every ticket they affirmed in that window
was still in the orphan list. The pass then:

    * handed 14 already-affirmed tickets 32 fresh `pending` rows, and
    * re-offered 11 already-affirmed posts through 41 more.

Nothing in the DEFAULT queue was hit — exclusivity arbitrates claims at the end
of the pass — but the "below the bar" view could have double-linked a post,
because a `considered` row is deliberately not arbitrated.

TWO FIXES, and this file pins both:
  1. the pass RE-READS the linked set immediately before writing and drops rows
     for tickets or posts that finished mid-run (matcher/suggest_links);
  2. exclusivity's "this post is already linked" RETIREMENT applies to every
     band, not just the claiming ones — it had been behind the same band filter
     as the arbitration, so a post offered only by `considered` rows was never
     rebalanced at all (web/exclusivity, pinned in
     tests/matcher/test_no_candidate_exclusion).

    ./.venv/bin/python tests/matcher/test_pass_does_not_race_reviewer.py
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

TMP = Path(tempfile.mkdtemp(prefix="race_"))
os.environ["ATTRIBUTION_DB_PATH"] = str(TMP / "t.db")
os.environ["USAGE_DB_PATH"] = str(TMP / "usage.db")

import matcher.suggest_links as SL  # noqa: E402

FAILED = 0


def check(name, got, want):
    global FAILED
    ok = got == want
    if not ok:
        FAILED += 1
    print(f"  {'ok' if ok else 'FAIL'}: {name}" + ("" if ok else f" — got {got!r}, want {want!r}"))


def code_of(fn) -> str:
    src = textwrap.dedent(inspect.getsource(fn))
    stripped = "\n".join(l for l in src.splitlines() if not l.strip().startswith("#"))
    tree = ast.parse(stripped)
    body = tree.body[0].body
    if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant):
        body = body[1:]
    return "\n".join(ast.unparse(n) for n in body)


RUN = code_of(SL.run)

print("1. the linked set is re-read BEFORE the write, not just at the start")
check("a second read of linked_permalinks exists", RUN.count("linked_permalinks"), 2)
check("...and a fresh read of the clickup-linked tickets",
      "source = 'clickup'" in RUN and "DISTINCT content_id" in RUN, True)
check("the drop is counted, not silent", "dropped_raced_reviewer" in RUN, True)
check("...and announced when it fires",
      "a human resolved WHILE this pass ran" in inspect.getsource(SL.run), True)

print("2. it happens AFTER scoring and BEFORE the insert")
i_read = RUN.index("linked_now")
i_insert = RUN.index("INSERT INTO link_suggestions")
check("🔴 the re-read precedes the write", i_read < i_insert, True)
# and it must be after the dry_run early return, or a dry run would do DB work
# it has no business doing.
check("the dry run still returns before any of this",
      RUN.index("return stats") < i_read, True)

print("3. the counter is initialised, so a clean run reports 0 not KeyError")
src = (ROOT / "matcher/suggest_links.py").read_text()
check("declared in the stats dict", '"dropped_raced_reviewer": 0' in src, True)

print("4. it drops on BOTH axes — the ticket and the post")
check("a finished TICKET's rows are dropped", 'not in done_now' in RUN, True)
check("an already-linked POST's rows are dropped too",
      'not in linked_now' in RUN, True)
check("...matching on the canonical key, not just the raw permalink",
      "_pk(" in RUN, True)

print("5. and exclusivity retires a claimed post from EVERY tier")
from web import exclusivity as EX  # noqa: E402
reb = code_of(EX.rebalance)
check("the id scan is no longer band-filtered",
      "band IN {_CLAIMS}" in reb or "_CLAIMS" in reb.split("for pid")[0], False)
check("arbitration still is", "CLAIMING_BANDS" in reb, True)
check("the claimed retirement is still there", "retired_claimed" in reb, True)

print("FAIL" if FAILED else "PASS")
sys.exit(1 if FAILED else 0)

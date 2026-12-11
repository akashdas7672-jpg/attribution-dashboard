"""The suggestion lifecycle is ONE vocabulary, shared by every consumer.

FIVE MODULES SPELLED IT OUT INDEPENDENTLY: web/exclusivity kept its own
HELD/PENDING/SUPERSEDED/MOVABLE, and web/funnel, web/canary, web/suggestions and
matcher/suggest_links each hand-wrote `status = 'pending'` / `band = 'suggested'`.

That is not five copies of a string; it is five copies of a STATE MACHINE. When
`held` was added on 2026-10-03 the consequence was immediate and asymmetric:
anything asking "is this VISIBLE?" with `status = 'pending'` stayed correct,
while anything asking "is this still AWAITING A HUMAN?" silently stopped
counting held rows — which is exactly what turned a passing invariant into a
false one in test_suggest_links ("no row was superseded" was expressed as
pending > 0, and pending had quietly become a subset).

So the distinction is now explicit and named: VISIBLE_STATUSES vs
AWAITING_STATUSES. Reaching for the wrong one is now a readable mistake rather
than an invisible one.

    ./.venv/bin/python tests/ingest/test_one_suggestion_vocabulary.py
"""
from __future__ import annotations

import ast
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

TMP = Path(tempfile.mkdtemp(prefix="vocab1_"))
os.environ["ATTRIBUTION_DB_PATH"] = str(TMP / "t.db")
os.environ["USAGE_DB_PATH"] = str(TMP / "usage.db")

from ingest import predicates as P  # noqa: E402
from web import canary, exclusivity, funnel  # noqa: E402

FAILED = 0


def check(name, got, want):
    global FAILED
    ok = got == want
    if not ok:
        FAILED += 1
    print(f"  {'ok' if ok else 'FAIL'}: {name}" + ("" if ok else f" — got {got!r}, want {want!r}"))


print("VISIBLE and AWAITING are different questions, and both are named")
check("visible is pending only", P.VISIBLE_STATUSES, ("pending",))
check("awaiting includes held — the asymmetry that broke an invariant",
      P.AWAITING_STATUSES, ("pending", "held"))
check("they are NOT the same set", P.VISIBLE_STATUSES == P.AWAITING_STATUSES, False)
check("human verdicts are their own set", P.HUMAN_STATUSES, ("affirmed", "rejected"))

print("every consumer reads THAT vocabulary, not its own copy")
check("exclusivity.HELD", exclusivity.HELD, P.HELD)
check("exclusivity.PENDING", exclusivity.PENDING, P.PENDING)
check("exclusivity.SUPERSEDED", exclusivity.SUPERSEDED, P.SUPERSEDED)
check("exclusivity.MOVABLE is AWAITING (pending + held)",
      exclusivity.MOVABLE, P.AWAITING_STATUSES)
check("funnel uses the shared visible predicate", funnel._VISIBLE, P.visible_sql("s"))

print("A HUMAN VERDICT IS NEVER IN THE MOVABLE SET")
for st in P.HUMAN_STATUSES:
    check(f"{st} is not movable", st in exclusivity.MOVABLE, False)

print("no module keeps a private copy of the state names")
copies = []
for f in sorted(ROOT.rglob("*.py")):
    s = str(f)
    if any(x in s for x in (".venv", "node_modules", "/tests/", "test_", "/docs/")):
        continue
    if f.name == "predicates.py":
        continue
    tree = ast.parse(f.read_text())
    for node in ast.walk(tree):
        # a module-level assignment of a bare lifecycle literal
        if isinstance(node, ast.Assign) and isinstance(node.value, ast.Constant) \
                and node.value.value in ("pending", "held", "affirmed", "rejected", "superseded"):
            for t in node.targets:
                if isinstance(t, ast.Name) and t.id.isupper():
                    copies.append(f"{s.replace(str(ROOT) + '/', '')}:{t.id}")
check("zero private status constants", copies, [])

print("A.I.R.'s band names are carried, never invented here")
check("suggested", P.BAND_SUGGESTED, "suggested")
check("review", P.BAND_REVIEW, "review")

print("FAIL" if FAILED else "PASS")
sys.exit(1 if FAILED else 0)

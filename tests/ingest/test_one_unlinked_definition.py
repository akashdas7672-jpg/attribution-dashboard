""""Unlinked ticket" is defined once, and every consumer reads that definition.

IT EXISTED FOUR TIMES: ingest/title_candidates, ingest/backfill_content,
ingest/crosspost_backfill and web/funnel, in two alias forms. An audit on
2026-10-03 confirmed they had not yet diverged semantically — only
clickup-sourced posts attach to clickup/main tickets (899 rows, 892 tickets),
ZERO tickets wrongly excluded. But four copies means a future change lands in
three places and is silently missed in the fourth, and the fourth is web/funnel,
which renders the population the OPERATOR SEES. The UI disagreeing with the
matcher about what "unlinked" means is the drift that matters most here.

The first attempt put the definition in title_candidates and failed instantly
with a circular import (title_candidates -> candidates -> backfill_content ->
title_candidates) — the clearest possible signal that a shared primitive cannot
live in a module that already sits mid-graph. It lives in a LEAF module now.

    ./.venv/bin/python tests/ingest/test_one_unlinked_definition.py
"""
from __future__ import annotations

import ast
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

TMP = Path(tempfile.mkdtemp(prefix="unlinked_"))
os.environ["ATTRIBUTION_DB_PATH"] = str(TMP / "t.db")
os.environ["USAGE_DB_PATH"] = str(TMP / "usage.db")

from ingest import backfill_content as BC  # noqa: E402
from ingest import predicates as P  # noqa: E402
from ingest.title_candidates import confirmed_pairs_where, matchable_orphan_where  # noqa: E402
from web import funnel, vocab  # noqa: E402

FAILED = 0


def check(name, got, want):
    global FAILED
    ok = got == want
    if not ok:
        FAILED += 1
    print(f"  {'ok' if ok else 'FAIL'}: {name}" + ("" if ok else f" — got {got!r}, want {want!r}"))


print("the definition lives in a LEAF module — nothing can shut a consumer out")
tree = ast.parse((ROOT / "ingest/predicates.py").read_text())
imports = [n for n in ast.walk(tree) if isinstance(n, (ast.Import, ast.ImportFrom))
           and not (isinstance(n, ast.ImportFrom) and n.module == "__future__")]
check("predicates.py imports nothing", imports, [])

print("every consumer reads THAT definition")
check("the orphan predicate", P.unlinked_sql("content") in matchable_orphan_where(vocab.SCOPE_PILOT), True)
check("web/funnel (what the operator sees)", funnel._UNLINKED, P.unlinked_sql("ct"))
check("backfill IG", P.unlinked_sql("content") in BC.IG_ORPHAN_WHERE, True)
check("backfill FB", P.unlinked_sql("content") in BC.FB_ORPHAN_WHERE, True)

print("no hand-written copy survives outside the leaf")
copies = []
for f in sorted(ROOT.rglob("*.py")):
    s = str(f)
    if any(x in s for x in (".venv", "node_modules", "/tests/", "test_", "/docs/")):
        continue
    if f.name == "predicates.py":
        continue
    txt = f.read_text()
    if "NOT EXISTS (SELECT 1 FROM posts p WHERE p.content_id = content.content_id" in txt \
            or "NOT EXISTS (SELECT 1 FROM posts p WHERE p.content_id = ct.content_id" in txt:
        copies.append(s.replace(str(ROOT) + "/", ""))
check("zero literal copies", copies, [])

print("the INVERSE is derived from it, so the pair cannot drift apart")
inv = confirmed_pairs_where(vocab.SCOPE_PILOT)
check("the orphan clause is gone", P.unlinked_sql("content") in inv, False)
check("and `source = 'clickup'` is what defines a link",
      "p.source = 'clickup'" in inv, True)
check("mere presence in `posts` is NOT a link — that emptied the queue once",
      P.linked_sql("content").count("source = 'clickup'"), 1)

print("FAIL" if FAILED else "PASS")
sys.exit(1 if FAILED else 0)

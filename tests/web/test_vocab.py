"""web/vocab.py — one definition of "is this ticket done", and the drift it ends.

Before this module there were three answers in the codebase and they disagreed:

    ingest/title_candidates   LOWER(...) IN ('complete','ready to post')   case-insensitive
    web/api.py:902/912/923    clickup_status = 'complete'                  case-SENSITIVE
    web/diag_unlinked.py:62   ("complete","completed")                     alias-tolerant

and ingest/clickup.py stored ClickUp's raw string with no normalisation at all.
A ticket stored as `Complete` was therefore inside the matcher's scope, outside
the dashboard's count, and inside the unlinked diagnostic's.

The tests below pin the two halves that make that impossible to recur —
normalise on WRITE, tolerate on READ — and the named scopes that stop a status
population being an unexplained literal.

No network, no pytest.

    python3 tests/web/test_vocab.py
"""
from __future__ import annotations

import os
import sqlite3
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

_TMP = tempfile.mkdtemp(prefix="vocab_test_")
os.environ["ATTRIBUTION_DB_PATH"] = str(Path(_TMP) / "test.db")

from web import vocab as V  # noqa: E402

FAILED = 0


def check(name, got, want):
    global FAILED
    ok = got == want
    if not ok:
        FAILED += 1
    print(f"  {'ok' if ok else 'FAIL'}: {name}" + ("" if ok else f" — got {got!r}, want {want!r}"))


print("normalise on WRITE — what ClickUp hands us is not canonical:")
check("casing is flattened", V.normalize_status("Complete"), "complete")
check("SHOUTING too", V.normalize_status("COMPLETE"), "complete")
check("surrounding whitespace goes", V.normalize_status("  complete  "), "complete")
check("internal whitespace collapses", V.normalize_status("ready   to  post"), "ready to post")
check("aliases resolve", V.normalize_status("Completed"), "complete")
check("...including punctuation variants", V.normalize_status("Ready-To-Post"), "ready to post")
check("None stays None — absent is not 'standby'", V.normalize_status(None), None)
check("empty is None, not the empty string", V.normalize_status("   "), None)
check("an UNKNOWN status is normalised but NOT invented into a canonical one —\n"
      "        a workflow status we have never seen is a fact to surface",
      V.normalize_status("Awaiting Legal"), "awaiting legal")
check("normalisation is idempotent",
      V.normalize_status(V.normalize_status("Completed")), "complete")


print()
print("tolerate on READ — history predates the normaliser:")
sql = V.status_sql("c.clickup_status", V.SCOPE_PILOT)
check("the column is normalised IN THE QUERY, not trusted",
      "LOWER(TRIM(COALESCE(c.clickup_status, '')))" in sql, True)
check("...and every alias of the wanted status is covered",
      "'complete'" in sql and "'completed'" in sql, True)
check("a status NOT asked for is absent", "'ready to post'" in sql, False)
check("an empty status set is an explicitly false predicate, never a match-all",
      V.status_sql("x", ()), "0")


print()
print("the SQL and the Python twin agree — that is the whole point:")
db = sqlite3.connect(":memory:")
db.execute("CREATE TABLE c (id TEXT, clickup_status TEXT)")
ROWS = [("t1", "complete"), ("t2", "Complete"), ("t3", "COMPLETED"),
        ("t4", "ready to post"), ("t5", "in progress"), ("t6", None),
        ("t7", "  complete "), ("t8", "Awaiting Legal")]
db.executemany("INSERT INTO c VALUES (?,?)", ROWS)

for scope, label in ((V.SCOPE_PILOT, "SCOPE_PILOT"),
                     (V.SCOPE_ASSET_EXPECTED, "SCOPE_ASSET_EXPECTED")):
    got = {r[0] for r in db.execute(
        f"SELECT id FROM c WHERE {V.status_sql('clickup_status', scope)}")}
    want = {rid for rid, st in ROWS if V.matches_status(st, scope)}
    check(f"{label}: status_sql and matches_status select the SAME rows", got, want)

pilot = {r[0] for r in db.execute(
    f"SELECT id FROM c WHERE {V.status_sql('clickup_status', V.SCOPE_PILOT)}")}
check("the four spellings of 'complete' all match — this is the ticket that used\n"
      "        to be inside the matcher's scope and outside the dashboard's count",
      pilot, {"t1", "t2", "t3", "t7"})
check("a bare case-sensitive comparison would have found only ONE of them —\n"
      "        the defect this module removes",
      {r[0] for r in db.execute("SELECT id FROM c WHERE clickup_status = 'complete'")},
      {"t1"})
check("NULL never matches anything", V.matches_status(None, V.SCOPE_PILOT), False)
check("an unknown status never matches a scope it is not in",
      V.matches_status("Awaiting Legal", V.SCOPE_ASSET_EXPECTED), False)


print()
print("scopes are NAMED, so inheriting one is a visible decision:")
check("the pilot is complete-only", V.SCOPE_PILOT, ("complete",))
check("phase 2 adds ready-to-post", V.SCOPE_ASSET_EXPECTED,
      ("ready to post", "complete"))
check("the pilot scope is a strict SUBSET of phase 2 — narrowing, never a\n"
      "        different population",
      set(V.SCOPE_PILOT) < set(V.SCOPE_ASSET_EXPECTED), True)
check("'ready to post' is NOT in the pilot. Affirming an RTP ticket flips its\n"
      "        status and moves an editor's throughput numbers, so a false positive\n"
      "        there corrupts the very figures the pilot exists to make trustworthy",
      "ready to post" in V.SCOPE_PILOT, False)
check("published == the pilot scope: `complete` is the only status carrying a\n"
      "        Live Link (measured 2026-08-20, all 60 of them)",
      V.PUBLISHED_STATUSES, V.SCOPE_PILOT)
check("every canonical status is a normalisation fixed point",
      [V.normalize_status(s) for s in V.CANONICAL_STATUSES],
      list(V.CANONICAL_STATUSES))
check("every alias resolves to a CANONICAL status, never to another alias",
      sorted({v for v in V.STATUS_ALIASES.values()} - set(V.CANONICAL_STATUSES)), [])


print()
print("the consumers actually import it — no module restates the vocabulary:")
from ingest import title_candidates as tc  # noqa: E402
from web import api as webapi  # noqa: E402
from web import diag_unlinked as du  # noqa: E402
from ingest import clickup as cu  # noqa: E402

check("web.api re-exports rather than redefining",
      webapi.ASSET_EXPECTED_STATUSES, V.ASSET_EXPECTED_STATUSES)
check("web.diag_unlinked too — it held the ONLY alias-tolerant tuple, and its\n"
      "        disagreement with api.py was the drift",
      (du.PUBLISHED_STATUSES, du.ASSET_EXPECTED_STATUSES),
      (V.PUBLISHED_STATUSES, V.ASSET_EXPECTED_STATUSES))
check("ingest.clickup normalises on the way IN",
      cu._clickup_status({"status": {"status": "Completed"}}), "complete")
check("...and passes None through", cu._clickup_status({}), None)

check("the cascade's DEFAULT orphan scope is UNCHANGED — the nightly job that\n"
      "        produced the existing 545 accepts keeps its population",
      "ready to post" in tc.MATCHABLE_ORPHAN_WHERE, True)
check("...and the pilot scope excludes it",
      "ready to post" in tc.matchable_orphan_where(V.SCOPE_PILOT), False)
check("both predicates still normalise the column",
      all("LOWER(TRIM(COALESCE(clickup_status, '')))" in w
          for w in (tc.MATCHABLE_ORPHAN_WHERE,
                    tc.matchable_orphan_where(V.SCOPE_PILOT))), True)
check("the orphan predicate still requires NO linked post — needs_link is the\n"
      "        population, in every scope",
      all("NOT EXISTS (SELECT 1 FROM posts p" in w
          for w in (tc.MATCHABLE_ORPHAN_WHERE,
                    tc.matchable_orphan_where(V.SCOPE_PILOT))), True)

print()
print("FAILED" if FAILED else "PASS", f"({FAILED} failure(s))" if FAILED else "")
sys.exit(1 if FAILED else 0)

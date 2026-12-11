"""The ticket-scope predicate must not SCAN 188,932 content rows.

MEASURED 2026-10-05. /api/suggestions/counts took 17.8 SECONDS cold and 231ms
warm — the entire difference was reading `content` off disk. Every ticket-scope
predicate (matchable_orphan_where, confirmed_pairs_where, the review subheader's
six counts) filters on origin + pipeline + clickup_status first, and `content`
had no index on any of them, so SQLite answered with SCAN content: a full read of
188,932 rows from a 2.9 GB database to find the 2,218 that matter.

I fixed two WRONG things before this one. First a correlated subquery inside
_headline (20.2s -> that was real, but not the cold cost). Then the group build
in the counts path (14.4s remained). Only the plan showed where the time was.

⚠️ THE INDEX LIVES IN db.py's _POST_MIGRATION_INDEXES, NOT schema.sql.
clickup_status is added by an ALTER, so a CREATE INDEX on it inside schema.sql
fails on any database whose content table predates the column — the hazard that
list's own header comment describes. Putting it in schema.sql broke
tests/ingest/test_clickup_events with "no such column: clickup_status".

    ./.venv/bin/python tests/web/test_content_scope_index.py
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

TMP = Path(tempfile.mkdtemp(prefix="scopeidx_"))
os.environ["ATTRIBUTION_DB_PATH"] = str(TMP / "t.db")
os.environ["USAGE_DB_PATH"] = str(TMP / "usage.db")

from db import db  # noqa: E402
from ingest.title_candidates import matchable_orphan_where  # noqa: E402
from web import vocab  # noqa: E402

FAILED = 0


def check(name, got, want):
    global FAILED
    ok = got == want
    if not ok:
        FAILED += 1
    print(f"  {'ok' if ok else 'FAIL'}: {name}" + ("" if ok else f" — got {got!r}, want {want!r}"))


db.init_db()

print("1. a fresh database gets the index")
with db.get_connection() as conn:
    idx = {r["name"] for r in conn.execute("PRAGMA index_list('content')")}
    check("idx_content_scope exists", "idx_content_scope" in idx, True)
    cols = [x["name"] for x in conn.execute("PRAGMA index_info('idx_content_scope')")]
    check("...on the three scope columns, in predicate order",
          cols, ["origin", "pipeline", "clickup_status"])

print("2. it is declared in the MIGRATION list, not schema.sql")
dbsrc = (ROOT / "db/db.py").read_text()
schema = (ROOT / "db/schema.sql").read_text()
check("db.py declares it", "idx_content_scope" in dbsrc, True)
check("🔴 schema.sql does NOT — clickup_status arrives by ALTER",
      "idx_content_scope" in schema, False)
# positive control: an index on a column that IS in the CREATE TABLE does live
# in schema.sql, so this is a real distinction and not a blanket rule.
check("positive control: a CREATE-TABLE-column index is in schema.sql",
      "idx_content_clickup_task" in schema, True)

print("3. the ticket-scope predicate now SEARCHES instead of SCANNING")
with db.get_connection() as conn:
    where = matchable_orphan_where(vocab.SCOPE_PILOT)
    plan = [r["detail"] for r in
            conn.execute(f"EXPLAIN QUERY PLAN SELECT COUNT(*) FROM content WHERE {where}")]
    joined = " | ".join(plan)
    check("the plan uses the index", "idx_content_scope" in joined, True)
    check("🔴 ...and no longer scans content",
          any(p.strip() == "SCAN content" for p in plan), False)
    print(f"     plan: {joined[:120]}")

print("4. the predicate really is selective — that is why it matters")
with db.get_connection() as conn:
    for i in range(60):
        conn.execute(
            "INSERT INTO content (content_id, origin, pipeline, clickup_status, title) "
            "VALUES (?,?,?,?,?)",
            (f"c{i}", "clickup" if i % 3 == 0 else "other",
             "main" if i % 2 == 0 else "side",
             "complete" if i % 5 == 0 else "in progress", "t"))
    conn.commit()
    tot = conn.execute("SELECT COUNT(*) FROM content").fetchone()[0]
    kept = conn.execute(f"SELECT COUNT(*) FROM content WHERE {where}").fetchone()[0]
print(f"     {kept} of {tot} rows match the scope")
check("the scope keeps a small minority", kept < tot / 3, True)

print("FAIL" if FAILED else "PASS")
sys.exit(1 if FAILED else 0)

"""_ROW_SQL must not join `posts`, and ticket_platform is the canonical rule.

TWO FINDINGS, 2026-10-04, both measured on production.

1. THE `posts` JOIN COULD NOT MATCH, EVER. _ROW_SQL carried
   `LEFT JOIN posts sp ON sp.post_id = s.post_id` plus a dependent
   `LEFT JOIN content pc ON pc.content_id = sp.content_id`, and _candidate read
   six columns through them as `ap.get(k) or r["post_<k>"]` fallbacks. The id
   spaces are disjoint by construction:

       link_suggestions.post_id   air:YT:eH58CqMeLDI        A.I.R. corpus id
       posts.post_id              clickup:86e182ge5:ig:...  Pulse local id

   5,114 suggestion rows across the whole history, every status: 0 join hits.
   `duration_secs` had no other source, so it was always None, was shipped to
   the browser on all 2,116 pending rows, and nothing read it.

2. ticket_platform WAS THE RAW COLUMN, NOT THE RULE. `c.platform` is populated
   on 16.1% of pending rows while the post side is at 100%, so the compare pane
   showed the post's platform beside a blank on 1,775 of 2,116 rows. The matcher
   already scopes on ingest.predicates.eff_platform_sql (first VALID label of
   platform/title_platform); only the UI still read the raw column. Repointing
   it: 100% populated, 0 rows disagree with what was shown before.

    ./.venv/bin/python tests/web/test_row_sql_has_no_dead_joins.py
"""
from __future__ import annotations

import os
import re
import sqlite3
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

TMP = Path(tempfile.mkdtemp(prefix="rowsql_"))
os.environ["ATTRIBUTION_DB_PATH"] = str(TMP / "t.db")
os.environ["USAGE_DB_PATH"] = str(TMP / "usage.db")

from ingest.predicates import eff_platform_sql  # noqa: E402
from web.suggestions import _ROW_SQL  # noqa: E402

FAILED = 0


def check(name, got, want):
    global FAILED
    ok = got == want
    if not ok:
        FAILED += 1
    print(f"  {'ok' if ok else 'FAIL'}: {name}" + ("" if ok else f" — got {got!r}, want {want!r}"))


print("1. no join that cannot match")
check("🔴 does not join posts", "join posts" in _ROW_SQL.lower(), False)
check("🔴 no second content join via sp", bool(re.search(r"sp\.content_id", _ROW_SQL)), False)
check("exactly one join remains (content, on content_id)",
      len(re.findall(r"\bJOIN\b", _ROW_SQL, re.I)), 1)
for col in ("post_platform", "post_published_at", "post_format",
            "post_source", "post_duration_secs", "post_caption"):
    check(f"dead column {col} is gone", col in _ROW_SQL, False)

print("2. the SQL is fully substituted and actually runs")
check("no unsubstituted f-string brace", "{" in _ROW_SQL or "}" in _ROW_SQL, False)
# Build the real tables and EXECUTE it — an f-string SQL edit has broken this
# module before (OperationalError: near "s"), and parse-only checks miss that.
conn = sqlite3.connect(":memory:")
conn.row_factory = sqlite3.Row
conn.executescript("""
    CREATE TABLE link_suggestions (suggestion_id TEXT, content_id TEXT, post_id TEXT,
        permalink TEXT, score REAL, band TEXT, breakdown TEXT, contested INT,
        ambiguous INT, runner_up_score REAL, runner_up_post_id TEXT, rank INT,
        status TEXT, proposed_at TEXT, generated_by TEXT, decided_by TEXT,
        decided_at TEXT, decided_note TEXT);
    CREATE TABLE content (content_id TEXT, title TEXT, title_hook TEXT, clickup_url TEXT,
        clickup_task_id TEXT, date_done TEXT, platform TEXT, title_platform TEXT,
        title_format TEXT, source_drive_url TEXT, clickup_status TEXT);
    -- platform NULL, title_platform set: the shape of 712 of 859 live tickets.
    -- title_platform holds a NORMALISED label (live values: facebook 815,
    -- podcast 30, instagram 14), parsed upstream by ingest/title_parse — it is
    -- not the raw '[IG REEL]' text from the title.
    INSERT INTO content VALUES ('c1','t','h','u','task','2026-01-01',
        NULL,'instagram','reel','http://d','complete');
    INSERT INTO link_suggestions VALUES ('s1','c1','air:YT:x','http://p',0.9,'suggested',
        '{}',0,0,0.1,'air:YT:y',0,'pending','2026-01-01','g',NULL,NULL,NULL);
""")
rows = conn.execute(_ROW_SQL + " WHERE s.status = ?", ("pending",)).fetchall()
check("executes against the real column set", len(rows), 1)

print("3. ticket_platform is the canonical rule, not the raw column")
check("🔴 does not select the raw c.platform as ticket_platform",
      bool(re.search(r"c\.platform\s+AS\s+ticket_platform", _ROW_SQL, re.I)), False)
check("uses eff_platform_sql's definition",
      eff_platform_sql("c") in _ROW_SQL, True)
# BEHAVIOURAL: the fixture row has platform=NULL and title_platform='[IG REEL]'.
# The raw column would give nothing; the rule must resolve instagram.
check("resolves a platform the raw column does not have", rows[0]["ticket_platform"], "instagram")
# positive control: the raw column really is empty on that row, so the check above
# is testing the rule and not a coincidence.
check("positive control: raw column is NULL there",
      conn.execute("SELECT platform FROM content WHERE content_id='c1'").fetchone()[0], None)
# and an unmatched label must arrive as absence, not an empty chip
conn.execute("UPDATE content SET platform='international fv', title_platform=NULL")
r2 = conn.execute(_ROW_SQL + " WHERE s.status = ?", ("pending",)).fetchone()
check("a non-platform label arrives as NULL, not ''", r2["ticket_platform"], None)

print("FAIL" if FAILED else "PASS")
sys.exit(1 if FAILED else 0)

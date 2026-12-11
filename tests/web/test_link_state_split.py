"""`needs_link` is THREE states, not two (web/api.py editor_posts).

No network, no pytest. Run directly:
    ./.venv/bin/python tests/web/test_link_state_split.py

THE BUG THIS FIXES
------------------
`web/api.py:1078` defined the worklist as:

    needs_link — no Live Link, OR a Live Link that matches no post at all

Those are not the same job. Measured on production 2026-08-21: of the 511
`complete` tickets sitting in `needs_link`, **62 already carried a Live Link the
editor pasted** — 28 opaque Facebook URLs (`/share/`, `fb.watch`, `pfbid`) that
`post_key` deliberately abstains on, and 34 posts published before Pulse's
Sprout floor of 2026-03-10. In every one of those cases the editor DID the work
and Pulse could not read it, so the screen told them to go do it again. It
inflated the visible worklist by 12%.

So the queue splits:
    linked          — a Live Link that resolves to a metric-bearing post
    link_unresolved — a Live Link EXISTS, we cannot resolve it. OURS to fix.
    needs_link      — no Live Link at all. Genuinely the editor's.

COVERAGE MATH IS DELIBERATELY UNCHANGED. `completed_linked` still requires a
resolved, metric-bearing post, so the coverage bar means exactly what it meant
before. Only the WORKLIST moves — because "can we attribute metrics to this?"
and "does this person still owe us work?" are different questions that were
sharing one field.

Proves:
  1. All three states are distinguished on the row.
  2. `needs_link` counts ONLY truly-absent links; the unresolvable ones move to
     their own total.
  3. The two totals still partition the unlinked set — nothing is lost or
     double-counted.
  4. Coverage (`completed_linked`) is untouched by the split.
  5. `status` keeps its old two-value meaning so existing callers do not change
     behaviour mid-flight.
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))
_TMP = tempfile.mkdtemp(prefix="link_state_test_")
os.environ["ATTRIBUTION_DB_PATH"] = str(Path(_TMP) / "test.db")
os.environ.setdefault("SESSION_SECRET", "test-secret-never-real")
os.environ.setdefault("KLIPER_DISABLE_AUTH", "1")

from db import db  # noqa: E402
from web import api  # noqa: E402

FAILED = 0


def check(name, got, want):
    global FAILED
    ok = got == want
    if not ok:
        FAILED += 1
    print(f"  {'ok' if ok else 'FAIL'}: {name}" + ("" if ok else f" — got {got!r}, want {want!r}"))


RESOLVES = "https://www.instagram.com/p/RESOLVESAAA/"
# The real shape: an editor pasted a Facebook /share/ link. post_key abstains on
# it by design, so it resolves to nothing — through no fault of theirs.
OPAQUE = "https://www.facebook.com/share/p/15EmU0CRDl/"
# Well-formed, keyable, but the post predates the Sprout floor so we hold no row.
PREFLOOR = "https://www.instagram.com/p/PREFLOORXX/"

db.init_db()
c = db.get_connection()
c.execute("INSERT INTO people(person_id, display_name, drive_email, active)"
          " VALUES('ed','Ed Itor','ed@agency.com',1)")

# One metric-bearing Sprout post — only the FIRST ticket's link will resolve.
c.execute("INSERT INTO content(content_id, origin) VALUES('sprout:p1','sprout')")
c.execute("INSERT INTO posts(post_id, content_id, platform, handle, post_format,"
          " permalink, source, published_at) VALUES('p1','sprout:p1','instagram',"
          " 'founderhq','INSTAGRAM_REEL', ?, 'sprout','2026-05-01')", (RESOLVES,))
c.execute("INSERT INTO post_metrics(post_id, captured_at, source_system, impressions, views)"
          " VALUES('p1','2026-05-02','sprout', 100, 200)")


def ticket(task_id, live=None):
    cid = "clickup:" + task_id
    c.execute("INSERT INTO content(content_id, origin, pipeline, clickup_task_id,"
              " clickup_url, title, clickup_status) VALUES(?, 'clickup','main', ?, ?, ?,"
              " 'complete')", (cid, task_id, f"https://app.clickup.com/t/{task_id}",
                               f"Title {task_id}"))
    c.execute("INSERT INTO credits(content_id, person_id, role, source, attribution_method)"
              " VALUES(?, 'ed','editor','clickup','assignee')", (cid,))
    if live:
        c.execute("INSERT INTO posts(post_id, content_id, platform, permalink, source)"
                  " VALUES(?,?, 'instagram', ?, 'clickup')", ("cp_" + task_id, cid, live))
    return cid


ticket("LINKED", RESOLVES)     # link resolves -> linked
ticket("OPAQUE", OPAQUE)       # link exists, key abstains -> OURS
ticket("PREFLOOR", PREFLOOR)   # link keys, no post held -> OURS
ticket("NOLINK")               # no link at all -> the editor's
ticket("NOLINK2")
c.commit()
c.close()

res = api.editor_posts("ed", platform=None, format=None, start=None, end=None,
                       include_replies=False)
rows = {r["content_id"]: r for r in res["rows"]}
tot = res["totals"]

print("three states, distinguished on the row:")
check("a resolving Live Link is linked", rows["clickup:LINKED"]["link_state"], "linked")
check("an OPAQUE Facebook link is link_unresolved — the editor pasted it, we\n"
      "        cannot key it, and that is OUR bug",
      rows["clickup:OPAQUE"]["link_state"], "link_unresolved")
check("a keyable link with no post held is ALSO ours",
      rows["clickup:PREFLOOR"]["link_state"], "link_unresolved")
check("no link at all is genuinely the editor's",
      rows["clickup:NOLINK"]["link_state"], "needs_link")

print()
print("the worklist no longer counts work the editor already did:")
check("needs_link counts ONLY truly-absent links", tot["needs_link"], 2)
check("the two unresolvable ones moved to their own total", tot["link_unresolved"], 2)
check("together they still partition the unlinked set — nothing lost, nothing\n"
      "        double-counted",
      tot["needs_link"] + tot["link_unresolved"] + tot["linked"], tot["content_all_time"])

print()
print("coverage math is UNTOUCHED — only the worklist moved:")
check("completed_linked still requires a resolved, metric-bearing post",
      tot["completed_linked"], 1)
check("...and an unresolvable link does NOT count as coverage",
      tot["completed_linked"] < 3, True)

print()
print("the old field keeps its old meaning, so no caller changes mid-flight:")
check("status is still two-valued", sorted({r["status"] for r in res["rows"]}),
      ["linked", "needs_link"])
check("an unresolved row still reads status='needs_link' for legacy callers",
      rows["clickup:OPAQUE"]["status"], "needs_link")
check("but has_live_link already told the truth — the data was there, the\n"
      "        classification just ignored it",
      rows["clickup:OPAQUE"]["has_live_link"], True)

print()
print("FAILED" if FAILED else "PASS", f"({FAILED} failure(s))" if FAILED else "")
sys.exit(1 if FAILED else 0)

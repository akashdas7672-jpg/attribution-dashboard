"""A linked ticket leaves the pool. The queue must not keep asking.

WHAT THE OPERATOR SAW (2026-10-03, first real affirm in the review queue):
"it seemed to maybe or maybe not store/log the link but is still rendering the
same pairing and seeming to ask if i want to add MORE posts to it".

The link HAD stored — posts row, ClickUp Live Link, audit stamp, all correct.
But the ticket's other candidates stayed `pending`, so the queue re-presented
the same ticket. A reviewer cannot distinguish "your decision did not register"
from "your decision registered and I am asking a different question", and the
UI gave them no way to tell.

It was deliberate once (a cross-posted creative collecting one post per
platform) but the matcher NEVER agreed: matchable_orphan_where treats a ticket
with any linked post as finished and will not score it again. The scoring half
called it done while the review half kept asking. This makes them agree.

    ./.venv/bin/python tests/web/test_affirm_resolves_ticket.py
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

TMP = Path(tempfile.mkdtemp(prefix="resolve_"))
os.environ["ATTRIBUTION_DB_PATH"] = str(TMP / "t.db")
os.environ["USAGE_DB_PATH"] = str(TMP / "usage.db")

from db import db  # noqa: E402
from web import exclusivity as EX  # noqa: E402

FAILED = 0


def check(name, got, want):
    global FAILED
    ok = got == want
    if not ok:
        FAILED += 1
    print(f"  {'ok' if ok else 'FAIL'}: {name}" + ("" if ok else f" — got {got!r}, want {want!r}"))


db.init_db()
c = db.get_connection()


def ticket(cid):
    c.execute("INSERT INTO content(content_id, origin, pipeline, clickup_status, title, "
              "title_hook, platform, date_done) VALUES(?,'clickup','main','complete',?,?,"
              "'instagram','2026-06-01')", (cid, cid, f"hook {cid}"))


def sugg(cid, pid, score, status="pending"):
    c.execute("INSERT INTO link_suggestions(suggestion_id, content_id, post_id, permalink, "
              "score, band, rank, status, proposed_at) VALUES(?,?,?,?,?,'suggested',0,?,"
              "'2026-10-01T00:00:00Z')",
              (f"{cid}::{pid}", cid, pid, f"https://www.instagram.com/p/{pid}/", score, status))


ticket("t1")
for pid, sc in (("P_win", 0.95), ("P_b", 0.80), ("P_c", 0.70)):
    sugg("t1", pid, sc)
# a SECOND ticket also wants P_b — it should inherit it once t1 resolves
ticket("t2")
sugg("t2", "P_b", 0.60, status=EX.HELD)
c.commit()

print("before: the ticket is offering three posts")
check("three pending", c.execute(
    "SELECT COUNT(*) FROM link_suggestions WHERE content_id='t1' AND status='pending'"
).fetchone()[0], 3)

print("the human affirms one, and the link lands")
c.execute("UPDATE link_suggestions SET status='affirmed', decided_by='a@b.com' "
          "WHERE suggestion_id='t1::P_win'")
c.execute("INSERT INTO posts(post_id, content_id, platform, permalink, source) "
          "VALUES('p1','t1','instagram','https://www.instagram.com/p/P_win/','clickup')")
c.commit()
out = EX.resolve_ticket(c, "t1")

print("the ticket LEAVES THE POOL")
check("nothing pending remains on it", c.execute(
    "SELECT COUNT(*) FROM link_suggestions WHERE content_id='t1' AND status='pending'"
).fetchone()[0], 0)
check("...nor held", c.execute(
    "SELECT COUNT(*) FROM link_suggestions WHERE content_id='t1' AND status='held'"
).fetchone()[0], 0)
check("two candidates retired", out["retired"], 2)

print("THE HUMAN'S DECISION IS UNTOUCHED")
check("the affirmed row stands", c.execute(
    "SELECT status FROM link_suggestions WHERE suggestion_id='t1::P_win'").fetchone()[0], "affirmed")
check("and the link is still there", c.execute(
    "SELECT COUNT(*) FROM posts WHERE content_id='t1' AND source='clickup'").fetchone()[0], 1)

print("the posts it was holding are FREED to their next-best ticket")
check("t2 now sees P_b", c.execute(
    "SELECT status FROM link_suggestions WHERE suggestion_id='t2::P_b'").fetchone()[0], "pending")

print("the retired rows say WHY, so the audit trail reads honestly")
note = c.execute("SELECT decided_note FROM link_suggestions "
                 "WHERE suggestion_id='t1::P_c'").fetchone()[0]
check("note recorded", note, "ticket resolved — a post is linked")

print("and the queue agrees with the MATCHER's own definition of done")
from ingest.title_candidates import matchable_orphan_where  # noqa: E402
from web import vocab  # noqa: E402
w = matchable_orphan_where(vocab.SCOPE_PILOT)
still = c.execute(f"SELECT COUNT(*) FROM content WHERE content_id='t1' AND {w}").fetchone()[0]
check("the matcher will not score t1 again either", still, 0)

print("FAIL" if FAILED else "PASS")
sys.exit(1 if FAILED else 0)

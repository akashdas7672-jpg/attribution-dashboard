"""One post is offered to ONE ticket, and the offer MOVES when a human says no.

THE STATE THIS REPLACES. suggest_links wrote a row per (ticket, post) pair, so a
post that ranked for six tickets appeared in six queues — 484 pending rows were
contested on 2026-10-01. Five of six reviewers were being asked a question whose
answer was already someone else's, and affirming on one ticket left the post
VISIBLE on the other five: clicking it there raised 409 AFTER the ClickUp Live
Link had been written. A trap dressed as a guard.

THE RULE (operator, 2026-10-02):
  * visible on its HIGHEST-scoring open ticket, held everywhere else;
  * a REJECT re-routes the post to its next-best open, unlinked ticket —
    rejecting a pairing is not rejecting the post;
  * an AFFIRM retires every other pairing: the post is spoken for;
  * a post already carried by ANY ticket is never eligible again. That is the
    one-way door, and it is checked at decision time too, because a ticket can
    be linked between a scoring pass and a click.

    ./.venv/bin/python tests/web/test_one_post_one_ticket.py
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

TMP = Path(tempfile.mkdtemp(prefix="excl_"))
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
POST = "air:IG:999"
URL = "https://www.instagram.com/p/SHARED/"


def ticket(cid):
    c.execute("INSERT INTO content(content_id, origin, pipeline, clickup_status, title, "
              "title_hook, platform, date_done) VALUES(?,'clickup','main','complete',?,?,"
              "'instagram','2026-06-01')", (cid, cid, f"hook {cid}"))


def pair(cid, score, status="pending"):
    sid = f"{cid}::{POST}"
    c.execute("INSERT INTO link_suggestions(suggestion_id, content_id, post_id, permalink, "
              "score, band, rank, status, proposed_at) VALUES(?,?,?,?,?,'suggested',0,?, "
              "'2026-10-01T00:00:00Z')", (sid, cid, POST, URL, score, status))
    return sid


def status_of(cid):
    r = c.execute("SELECT status FROM link_suggestions WHERE suggestion_id = ?",
                  (f"{cid}::{POST}",)).fetchone()
    return r[0] if r else None


for t, sc in (("t_best", 0.95), ("t_mid", 0.80), ("t_low", 0.55)):
    ticket(t)
    pair(t, sc)
c.commit()

print("one post is visible on its BEST ticket only")
EX.rebalance(c, post_ids=[POST])
check("best ticket is pending", status_of("t_best"), "pending")
check("second is held, not shown", status_of("t_mid"), EX.HELD)
check("third is held", status_of("t_low"), EX.HELD)
check("exactly one visible",
      c.execute("SELECT COUNT(*) FROM link_suggestions WHERE post_id=? AND status='pending'",
                (POST,)).fetchone()[0], 1)

print("a REJECT re-routes the post to the next-best open ticket")
c.execute("UPDATE link_suggestions SET status='rejected' WHERE suggestion_id=?",
          (f"t_best::{POST}",))
c.commit()
moved = EX.on_decision(c, f"t_best::{POST}")
check("the human's rejection stands", status_of("t_best"), "rejected")
check("the next-best ticket now sees it", status_of("t_mid"), "pending")
check("and the third still waits", status_of("t_low"), EX.HELD)
check("the move is reported", moved["promoted"], 1)

print("rejecting again walks it down the line")
c.execute("UPDATE link_suggestions SET status='rejected' WHERE suggestion_id=?",
          (f"t_mid::{POST}",))
c.commit()
EX.on_decision(c, f"t_mid::{POST}")
check("third ticket now sees it", status_of("t_low"), "pending")

print("an AFFIRM retires every other pairing — no 409 trap left behind")
c.execute("UPDATE link_suggestions SET status='pending' WHERE suggestion_id IN (?,?)",
          (f"t_best::{POST}", f"t_mid::{POST}"))
c.execute("UPDATE link_suggestions SET status='affirmed' WHERE suggestion_id=?",
          (f"t_low::{POST}",))
c.commit()
EX.rebalance(c, post_ids=[POST])
check("the affirmed pairing is untouched", status_of("t_low"), "affirmed")
check("the others are retired, not left visible", status_of("t_best"), "superseded")
check("...both of them", status_of("t_mid"), "superseded")
check("nothing pending remains for this post",
      c.execute("SELECT COUNT(*) FROM link_suggestions WHERE post_id=? AND status='pending'",
                (POST,)).fetchone()[0], 0)

print("A POST ALREADY CARRIED BY A TICKET IS NEVER ELIGIBLE AGAIN")
P2 = "air:IG:777"
U2 = "https://www.instagram.com/p/TAKEN/"
ticket("t_x")
ticket("t_done")          # the ticket that already carries the post
c.execute("INSERT INTO posts(post_id, content_id, platform, permalink, source) "
          "VALUES('p_taken','t_done','instagram',?, 'clickup')", (U2,))
c.execute("INSERT INTO link_suggestions(suggestion_id, content_id, post_id, permalink, score, "
          "band, rank, status, proposed_at) VALUES('t_x::p2','t_x',?,?,0.99,'suggested',0,"
          "'pending','2026-10-01T00:00:00Z')", (P2, U2))
c.commit()
EX.rebalance(c, post_ids=[P2])
got = c.execute("SELECT status, decided_note FROM link_suggestions WHERE suggestion_id='t_x::p2'").fetchone()
check("retired, never offered", got[0], "superseded")
check("and it says why", got[1], "post is already linked to a ticket")

print("a ticket that got linked mid-flight stops receiving offers")
P3, U3 = "air:IG:555", "https://www.instagram.com/p/MID/"
ticket("t_open")
ticket("t_closed")
for cid, sc in (("t_closed", 0.9), ("t_open", 0.7)):
    c.execute("INSERT INTO link_suggestions(suggestion_id, content_id, post_id, permalink, score,"
              " band, rank, status, proposed_at) VALUES(?,?,?,?,?,'suggested',0,'pending',"
              "'2026-10-01T00:00:00Z')", (f"{cid}::p3", cid, P3, U3, sc))
c.execute("INSERT INTO posts(post_id, content_id, platform, permalink, source) "
          "VALUES('p_other','t_closed','instagram','https://www.instagram.com/p/OTHER/','clickup')")
c.commit()
EX.rebalance(c, post_ids=[P3])
a = c.execute("SELECT status FROM link_suggestions WHERE suggestion_id='t_closed::p3'").fetchone()[0]
b = c.execute("SELECT status FROM link_suggestions WHERE suggestion_id='t_open::p3'").fetchone()[0]
check("the higher-scoring but LINKED ticket is retired", a, "superseded")
check("so the open ticket gets it despite scoring lower", b, "pending")

print("human decisions are never moved by a rebalance")
before = c.execute("SELECT COUNT(*) FROM link_suggestions WHERE status IN ('affirmed','rejected')").fetchone()[0]
EX.rebalance(c)
after = c.execute("SELECT COUNT(*) FROM link_suggestions WHERE status IN ('affirmed','rejected')").fetchone()[0]
check("affirmed/rejected count unchanged", after, before)

print("A CORPUS POST IS NOT A CLAIMED POST — the bug that emptied the queue")
# `posts` holds the candidate corpus: 101,292 A.I.R. rows and 36,205 Sprout rows
# sit beside 895 real ClickUp links, and ALL of them have a content_id. The first
# version of _claimed_keys read every permalink in the table, so every candidate
# looked "already linked" — it retired all 4,145 pending rows in production.
# A ticket link is source='clickup', and nothing else.
P4, U4 = "air:IG:444", "https://www.instagram.com/p/CORPUS/"
ticket("t_corpus")
ticket("t_air_home")
c.execute("INSERT INTO posts(post_id, content_id, platform, permalink, source) "
          "VALUES('p_air','t_air_home','instagram',?, 'air')", (U4,))
c.execute("INSERT INTO link_suggestions(suggestion_id, content_id, post_id, permalink, score, "
          "band, rank, status, proposed_at) VALUES('t_corpus::p4','t_corpus',?,?,0.9,"
          "'suggested',0,'pending','2026-10-01T00:00:00Z')", (P4, U4))
c.commit()
EX.rebalance(c, post_ids=[P4])
check("a post held only as an A.I.R. CANDIDATE is still offerable",
      c.execute("SELECT status FROM link_suggestions WHERE suggestion_id='t_corpus::p4'"
                ).fetchone()[0], "pending")

# ...and the sprout corpus likewise.
P5, U5 = "sprout:IG:555", "https://www.instagram.com/p/SPROUTC/"
ticket("t_sp")
ticket("t_sp_home")
c.execute("INSERT INTO posts(post_id, content_id, platform, permalink, source) "
          "VALUES('p_sp','t_sp_home','instagram',?, 'sprout')", (U5,))
c.execute("INSERT INTO link_suggestions(suggestion_id, content_id, post_id, permalink, score, "
          "band, rank, status, proposed_at) VALUES('t_sp::p5','t_sp',?,?,0.9,'suggested',0,"
          "'pending','2026-10-01T00:00:00Z')", (P5, U5))
c.commit()
EX.rebalance(c, post_ids=[P5])
check("a Sprout corpus row does not claim the post either",
      c.execute("SELECT status FROM link_suggestions WHERE suggestion_id='t_sp::p5'"
                ).fetchone()[0], "pending")

print("FAIL" if FAILED else "PASS")
sys.exit(1 if FAILED else 0)

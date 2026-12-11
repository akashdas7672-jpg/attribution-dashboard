"""A.I.R.'s structured signals, carried the WHOLE way to the scorer.

WHAT WAS BROKEN
---------------
matcher/air_scoring.structured_tags is a faithful transcription of A.I.R.'s
four-argument superset function:

    structured_tags(match_text, hashtags_col, mentions_col, tags_col)

A.I.R. calls it with all four (crosspost_portfolio_sweep.py:86). Pulse called
it with one, because ingest/air_posts.py never requested the other three columns
and db/schema.sql had nowhere to put them. Three PRs of "faithful transcription"
sat on top of a pipe that was disconnected at the source.

Three separate facts were being dropped, and they are NOT interchangeable:

  hashtags / tags       feed hashtag_bonus. A BONUS — it corroborates a match,
                        and air_scoring pins that it can never create one.
  caption_description   feeds normalize_caption. A BODY-TOKEN signal — the only
                        one here that can move a BASE score.
  url_dead              A.I.R. observed the permalink dead. Our accept path
                        WRITES a permalink into a ClickUp field, so this is the
                        one whose absence could produce a wrong external write.

And the ticket half was empty by construction: structured_tags scores the
OVERLAP of two tag sets, so an arbitrarily rich post side scored zero bonus
while ClickUp's own task tags were being received and discarded.

    .venv/bin/python tests/matcher/test_air_signal_pipe.py
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

os.environ["ATTRIBUTION_DB_PATH"] = str(Path(tempfile.mkdtemp(prefix="pipe_")) / "t.db")
for _v in ("SUGGEST_LINKS_ENABLED", "RAILWAY_ENVIRONMENT"):
    os.environ.pop(_v, None)

from db import db  # noqa: E402
from ingest import clickup as CU  # noqa: E402
from ingest import title_candidates as TC  # noqa: E402
from ingest.candidates import MAIN_HANDLES  # noqa: E402
from matcher import ticket_adapter as TA  # noqa: E402
from tests.matcher import fake_air  # noqa: E402

fake_air.install()

FAILED = 0


def check(name, got, want):
    global FAILED
    ok = got == want
    if not ok:
        FAILED += 1
    print(f"  {'ok' if ok else 'FAIL'}: {name}" + ("" if ok else f" — got {got!r}, want {want!r}"))


# ---------------------------------------------------------------------------
print("THE TICKET HALF — ClickUp hands us tags on every task we already fetch:")

check("tag objects reduce to their NAMES — colours and creator ids are"
      " presentation,\n        and have no business inside a matching signal",
      CU.clickup_tags({"tags": [{"name": "hustle", "tag_bg": "#fff", "creator": 7},
                                {"name": "mindset", "tag_bg": "#000"}]}),
      json.dumps(["hustle", "mindset"]))
check("plain strings work too — ClickUp is not consistent about the shape",
      CU.clickup_tags({"tags": ["mindset", "hustle"]}), json.dumps(["hustle", "mindset"]))
check("sorted + de-duplicated, so a re-sync with reordered tags is not a write",
      CU.clickup_tags({"tags": ["b", "a", "b"]}), json.dumps(["a", "b"]))
check("blank and non-string entries are dropped, never stored as empty tags",
      CU.clickup_tags({"tags": [{"name": "  "}, {"nope": 1}, 42, "real"]}),
      json.dumps(["real"]))

print()
print("ABSENT and EMPTY are different facts, and the return type says so —\n"
      "this is what lets a REMOVED tag propagate without a hand-built row\n"
      "blanking a real one:")
check("a task with no tags key at all -> None ('this payload shape lacks tags')",
      CU.clickup_tags({}), None)
check("a task with an EMPTY tags list -> '[]' ('this ticket has no tags')",
      CU.clickup_tags({"tags": []}), "[]")
check("...and those two are not equal, which is the entire point",
      CU.clickup_tags({}) == CU.clickup_tags({"tags": []}), False)

print()
print("the ticket's tags reach A.I.R. as its curated `tags` column:")
t = TA.from_ticket({"title_hook": "the one thing nobody tells you about patience",
                    "clickup_tags": json.dumps(["hustle", "mindset"])})["side"]["fields"]
check("stored ClickUp tags travel verbatim — A.I.R.'s structured_tags unions the\n"
      "        column into the hashtag namespace exactly as it does a YT creator tag",
      t["tags"], json.dumps(["hustle", "mindset"]))
check("...and a ticket with none sends no key — absent evidence is absent",
      "tags" in TA.from_ticket({"title_hook": "the one thing nobody tells you about patience"}
                               )["side"]["fields"], False)
check("a malformed column travels as-is; degrading it to empty is A.I.R.'s parser's\n"
      "        rule (parse_stored_tag_column never raises), and that rule is not copied here",
      TA.from_ticket({"title_hook": "the one thing nobody tells you about patience",
                      "clickup_tags": "{not json"})["side"]["fields"]["tags"], "{not json")

# ---------------------------------------------------------------------------
print()
print("THE POST HALF — every stored column travels, none is interpreted here:")

post = {"caption": "patience compounds #hustle",
        "hashtags": json.dumps(["mindset"]),
        "mentions": json.dumps(["founderhq"]),
        "tags": json.dumps(["entrepreneurship"]),
        "platform": "youtube"}
p = TA.from_post(post)["fields"]
check("A.I.R.'s STORED hashtags column travels — previously dropped at ingest",
      p["hashtags"], json.dumps(["mindset"]))
check("...the mentions column (A.I.R. decides whether it counts; its default is no)",
      p["mentions"], json.dumps(["founderhq"]))
check("...and the YouTube CREATOR-tag column, the YT<->everything bridge",
      p["tags"], json.dumps(["entrepreneurship"]))
check("a post carrying none of the columns sends none — this change can only\n"
      "        add evidence, never invent it",
      sorted(TA.from_post({"caption": "patience compounds #hustle"})["fields"]), ["caption"])

print()
print("THE DESCRIPTION — carried, not lifted. Where it counts is A.I.R.'s call:")
yt = TA.from_post({"caption": "Ep 42", "caption_description":
                   "we talk about patience and compounding and building slowly",
                   "platform": "youtube"})["fields"]
check("the description travels as its own column. PR #99 concatenated it into the\n"
      "        caption 'as link_posts.py:1454 does' — by 2026-09-23 A.I.R.'s linker had\n"
      "        moved it OUT of the caption base and into handle-specific tokens. That\n"
      "        is the drift a transcription cannot see; a served scorer cannot have it",
      yt["caption_description"], "we talk about patience and compounding and building slowly")
check("...and 'caption' still reports the TITLE — the reviewer sees what the post says",
      yt["caption"], "Ep 42")
check("the platform goes over in A.I.R.'s own code", yt["platform"], "YT")

# ---------------------------------------------------------------------------
print()
print("A DEAD POST IS NEVER OFFERED — the one failure here that would produce")
print("a wrong EXTERNAL write, since accepting writes the permalink to ClickUp:")

db.init_db()
c = db.get_connection()
DONE = "2026-05-20"
IG = MAIN_HANDLES[0]
c.execute(
    "INSERT INTO content(content_id, origin, pipeline, clickup_status, title, "
    "title_hook, platform, title_format, date_done, went_live_at, clickup_url, "
    "clickup_tags) VALUES('t1','clickup','main','complete',?,?, "
    "'instagram','reel',?,?, 'https://app.clickup.com/t/T1', ?)",
    # Enough content tokens to clear A.I.R.'s line (served as min_caption_tokens; the
    # stub answers has_signal from the same rule), so the ticket is scored rather than
    # abstained and the breakdown carries the keys read below.
    ("the one thing nobody tells you about patience compounding",
     "the one thing nobody tells you about patience compounding",
     DONE, DONE + "T14:00:00+00:00", json.dumps(["mindset"])))


def live(pid, dead, days=2, descr=None, tags=None):
    when = (datetime(2026, 5, 20, 14, tzinfo=timezone.utc) + timedelta(days=days)).isoformat()
    ccid = "post:" + pid
    c.execute("INSERT INTO content(content_id, origin, title, pipeline) "
              "VALUES(?,'sprout',?,'alt')", (ccid, "the one thing nobody tells you about patience compounding"))
    c.execute(
        "INSERT INTO posts(post_id, content_id, platform, handle, post_format, permalink,"
        " source, published_at, url_dead, caption_description, tags, hashtags)"
        " VALUES(?,?,'instagram',?,'INSTAGRAM_REEL',?,'sprout',?,?,?,?,?)",
        (pid, ccid, IG, f"https://www.instagram.com/p/{pid}xxxxxxx/", when, dead,
         descr, tags, json.dumps(["mindset"])))


live("pAlive", None)                 # never checked
live("pChecked", 0)                  # checked, alive
live("pDead", 1, descr="d", tags=json.dumps(["t"]))   # A.I.R. saw it die
c.commit()

orphan = dict(TC.matchable_orphans(c, ("complete",))[0])
cands = {x.post_id for x in TC.candidates_for(c, orphan, set())}
check("a post A.I.R. marked DEAD is not a candidate", "pDead" in cands, False)
check("an explicitly-alive post is", "pChecked" in cands, True)
check("an UNCHECKED post is too — NULL means 'never looked', and that is not\n"
      "        a reason to withhold a candidate; only an observed death is",
      "pAlive" in cands, True)
check("exactly the two survivors, nothing else", cands, {"pAlive", "pChecked"})

print()
print("...and the structured columns ride the candidate row, or nothing above")
print("this line can ever fire in production:")
c.execute("UPDATE posts SET url_dead = 0, tags = ?, caption_description = ? "
          "WHERE post_id = 'pAlive'", (json.dumps(["entrepreneurship"]), "extra body"))
c.commit()
one = [x for x in TC.candidates_for(c, orphan, set()) if x.post_id == "pAlive"][0]
check("hashtags carried", one.hashtags, json.dumps(["mindset"]))
check("creator tags carried", one.tags, json.dumps(["entrepreneurship"]))
check("description carried", one.caption_description, "extra body")
check("platform carried — the description lift is gated on it", one.platform, "instagram")

_, [scored], _ = TA.score_ticket(orphan, [one])
sent = fake_air.CALLS[-1][1]
check("the candidate row's columns reach the wire, end to end through real rows —\n"
      "        this is the pipe that was disconnected at the source before",
      (sent["b"]["fields"]["hashtags"], sent["b"]["fields"]["tags"],
       sent["b"]["fields"]["caption_description"], sent["b"]["fields"]["platform"]),
      (json.dumps(["mindset"]), json.dumps(["entrepreneurship"]), "extra body", "IG"))
check("...and the ticket's ClickUp tag rides the other side",
      sent["a"]["fields"]["tags"], json.dumps(["mindset"]))
check("the pair shares a tag and a caption: a bonus on a real base",
      (scored["breakdown"]["hashtag_bonus"] > 0, scored["breakdown"]["base_containment"] > 0),
      (True, True))
check("caption evidence is reported as AVAILABLE on both sides",
      scored["signals_available"]["caption"], True)

_, [zero], _ = TA.score_ticket(
    {"title_hook": "warehouse inventory reconciliation quarterly variance",
     "clickup_tags": json.dumps(["mindset"])},
    [{"caption": "completely unrelated words about other subjects entirely",
      "hashtags": json.dumps(["mindset"])}])
check("A ZERO BASE IS STILL ZERO with a PERFECT tag overlap, and the pair is NOT a\n"
      "        candidate however the corroborators add up — A.I.R.'s net, observed\n"
      "        here, not re-implemented here",
      (zero["breakdown"]["base_containment"], zero["is_candidate"]), (0.0, False))

c.close()
print()
print("FAILED" if FAILED else "PASS", f"({FAILED} failure(s))" if FAILED else "")
sys.exit(1 if FAILED else 0)

"""Content-type tickets reach the matcher (ingest/title_candidates.py).

No network, no pytest. Run directly:
    ./.venv/bin/python tests/ingest/test_podcast_destinations.py

WHY
---
`[POD]` tickets carry `platform='podcast'`. That is a CONTENT TYPE — a podcast
clip posted to the same core social handles as everything else — not a
destination. The old predicate treated every label as a destination:

    AND LOWER(COALESCE(platform, title_platform, '')) IN ('instagram','facebook')

so a podcast ticket was never selected as an orphan. It never abstained; it was
never CONSIDERED. Measured 2026-08-21 against the 938 addressable tickets, 208
were dropped this way — 162 of them podcast, 22% of the backlog.

Worse, had one been admitted, `candidates_for` would have MIS-GATED it: the old
`if platform == 'instagram' ... else <facebook page id>` shape sends every
non-Instagram label down the Facebook branch, so a podcast clip published to
Instagram would have been searched against the Facebook main page id and found
nothing.

Proves:
  1. podcast / article / substack / NULL tickets are selected as orphans.
  2. A real destination label still searches ONLY itself — widening must not
     make an Instagram ticket start matching Facebook posts.
  3. A content-type ticket searches BOTH destinations and finds a post on
     either, gated correctly per platform (IG handle vs FB page id).
  4. The format bucket is computed PER DESTINATION — `bsu` is INSTAGRAM_MEDIA on
     Instagram and FACEBOOK_POST on Facebook, so one bucket cannot serve both.
  5. Candidates are de-duplicated across destinations.
  6. THE SAFETY PIN: a ticket that is already LINKED is still excluded. Joe's
     constraint — completed, linked, final tickets must not be touched — is
     enforced by the NOT EXISTS clause, and widening the platform predicate must
     not weaken it.
  7. Posts already carried by another ticket's Live Link stay excluded, so
     widening cannot cross wires.
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))
_TMP = tempfile.mkdtemp(prefix="pod_dest_test_")
os.environ["ATTRIBUTION_DB_PATH"] = str(Path(_TMP) / "test.db")
os.environ.setdefault("SESSION_SECRET", "test-secret-never-real")
os.environ.setdefault("KLIPER_DISABLE_AUTH", "1")

from db import db  # noqa: E402
from ingest import title_candidates as tc  # noqa: E402

FAILED = 0


def check(name, got, want):
    global FAILED
    ok = got == want
    if not ok:
        FAILED += 1
    print(f"  {'ok' if ok else 'FAIL'}: {name}" + ("" if ok else f" — got {got!r}, want {want!r}"))


IG_URL = "https://www.instagram.com/p/PODPODPODA/"
FB_URL = "https://www.facebook.com/founderhq/posts/9099999026"
IG_TAKEN = "https://www.instagram.com/p/ALREADYTAKE/"

db.init_db()
conn = db.get_connection()

# --- the post corpus: one IG post on the flagship handle, one FB post on the
# main page, both inside the ticket's window.
conn.execute("INSERT INTO content (content_id, title, pipeline, origin)"
             " VALUES ('sprout:ig1','a podcast clip about compounding','alt','sprout')")
conn.execute(
    "INSERT INTO posts (post_id, content_id, platform, handle, post_format, permalink,"
    " source, published_at) VALUES ('instagram:ig1','sprout:ig1','instagram',"
    " 'Founder Pr-I-Me','INSTAGRAM_MEDIA', ?, 'sprout','2026-05-12T10:00:00Z')", (IG_URL,))
conn.execute("INSERT INTO content (content_id, title, pipeline, origin)"
             " VALUES ('sprout:fb1','a podcast clip about compounding','alt','sprout')")
conn.execute(
    "INSERT INTO posts (post_id, content_id, platform, handle, post_format, permalink,"
    " native_post_id, source, published_at) VALUES ('facebook:fb1','sprout:fb1','facebook',"
    " 'Founder Prime','FACEBOOK_POST', ?, '55999999003_9099999026','sprout',"
    " '2026-05-12T11:00:00Z')", (FB_URL,))

def add_ticket(cid, platform, status="complete", fmt="bsu"):
    conn.execute(
        "INSERT INTO content (content_id, title, title_hook, pipeline, origin,"
        " clickup_status, platform, title_format, date_done)"
        " VALUES (?,?,?, 'main','clickup', ?, ?, ?, '2026-05-11')",
        (cid, f"[X] clip {cid}", "a podcast clip about compounding", status, platform, fmt))

add_ticket("clickup:pod1", "podcast")
add_ticket("clickup:art1", "article")
add_ticket("clickup:none1", None)
add_ticket("clickup:ig1", "instagram")
add_ticket("clickup:fb1", "facebook")
# LINKED + final — must stay out no matter how wide the platform predicate gets.
add_ticket("clickup:done1", "podcast")
conn.execute(
    "INSERT INTO posts (post_id, content_id, platform, permalink, source)"
    " VALUES ('clickup:done1:post','clickup:done1','instagram',"
    " 'https://www.instagram.com/p/FINALFINAL/', 'clickup')")
conn.commit()

print("content-type tickets are now SELECTED as orphans:")
ids = {r["content_id"] for r in tc.matchable_orphans(conn)}
check("podcast ticket is an orphan", "clickup:pod1" in ids, True)
check("article ticket is an orphan", "clickup:art1" in ids, True)
check("no-platform ticket is an orphan", "clickup:none1" in ids, True)
check("instagram still selected", "clickup:ig1" in ids, True)
check("facebook still selected", "clickup:fb1" in ids, True)

print()
print("THE SAFETY PIN — a completed, LINKED ticket is still excluded:")
check("an already-linked ticket is NOT re-opened by the wider predicate",
      "clickup:done1" in ids, False)
check("NOT EXISTS is still in the predicate",
      "NOT EXISTS (SELECT 1 FROM posts p WHERE p.content_id = content.content_id)"
      in tc.MATCHABLE_ORPHAN_WHERE, True)

print()
print("destination resolution:")
check("a destination label searches only itself", tc.destinations_for("instagram"), ("instagram",))
check("facebook likewise", tc.destinations_for("facebook"), ("facebook",))
check("podcast searches every destination", tc.destinations_for("podcast"),
      ("instagram", "facebook"))
check("so does an absent label", tc.destinations_for(None), ("instagram", "facebook"))
check("case/whitespace tolerant", tc.destinations_for("  Podcast "),
      ("instagram", "facebook"))

print()
print("a podcast ticket finds posts on BOTH platforms, each gated correctly:")
rows = {r["content_id"]: r for r in tc.matchable_orphans(conn)}
cands = tc.candidates_for(conn, rows["clickup:pod1"], linked=set())
got = sorted(c.post_id for c in cands)
check("both the IG and the FB post are candidates", got, ["facebook:fb1", "instagram:ig1"])
check("the IG one cleared the HANDLE gate",
      any(c.post_id == "instagram:ig1" for c in cands), True)
check("the FB one cleared the PAGE-ID gate",
      any(c.post_id == "facebook:fb1" for c in cands), True)
check("no duplicates across destinations", len(cands), len(set(c.post_id for c in cands)))

print()
print("format bucket is per-destination — one bucket cannot serve both:")
check("'bsu' on Instagram is INSTAGRAM_MEDIA",
      tc.format_bucket("instagram", "bsu", None), ("INSTAGRAM_MEDIA",))
check("'bsu' on Facebook is FACEBOOK_POST",
      tc.format_bucket("facebook", "bsu", None), ("FACEBOOK_POST",))
check("...and both candidates matched their own bucket",
      sorted(c.post_format for c in cands), ["FACEBOOK_POST", "INSTAGRAM_MEDIA"])

print()
print("widening does NOT make a real destination label promiscuous:")
ig_only = tc.candidates_for(conn, rows["clickup:ig1"], linked=set())
check("an Instagram ticket still sees only Instagram",
      sorted(c.post_id for c in ig_only), ["instagram:ig1"])
fb_only = tc.candidates_for(conn, rows["clickup:fb1"], linked=set())
check("a Facebook ticket still sees only Facebook",
      sorted(c.post_id for c in fb_only), ["facebook:fb1"])

print()
print("no crossed wires — a post already on another ticket stays excluded:")
taken = tc.candidates_for(conn, rows["clickup:pod1"], linked={IG_URL, "ig:PODPODPODA"})
check("the claimed IG post is dropped", sorted(c.post_id for c in taken), ["facebook:fb1"])
conn.close()

print()
print("FAILED" if FAILED else "PASS", f"({FAILED} failure(s))" if FAILED else "")
sys.exit(1 if FAILED else 0)

"""Opaque Facebook Live Link resolution (ingest/fb_link_resolve.py).

No network, no pytest. Run directly:
    ./.venv/bin/python tests/ingest/test_fb_link_resolve.py

`_follow` is stubbed, so this exercises everything except the HTTP hop: which
rows are selected, what counts as opaque, what counts as a wall, what gets
written, and — most importantly — what does NOT.

THE CLAIM UNDER TEST: this recovers links a HUMAN ALREADY CHOSE. 28 of the 512
completed tickets in `needs_link` carry a Facebook URL the editor pasted and
Pulse cannot read. So the bar is different from the matcher's: there is no
confidence threshold to tune, and there is no acceptable false positive. Either
the redirect lands on something `post_key` can key, or we write nothing.

Proves:
  1. Only ticket rows (`source='clickup'`) with an OPAQUE, unkeyed permalink are
     selected. A Sprout row is never touched — its id came from an API.
  2. A resolvable redirect writes `permalink_canonical` + `post_key`, and the
     editor's `permalink` is left EXACTLY as typed.
  3. A login/consent wall writes NOTHING — keying a wall would give every walled
     row the same key, silently linking unrelated tickets to one "post".
  4. A redirect that still abstains writes NOTHING and is counted, not guessed.
  5. An unreachable link is counted and does not stop the sweep.
  6. OFF BY DEFAULT for writes; a dry run still counts.
  7. Idempotent — a resolved row is not reconsidered.
  8. pfbid is NOT special-cased into a guess: it is attempted like anything else
     and lands in `still_opaque` when the final url does not key.
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))
_TMP = tempfile.mkdtemp(prefix="fbres_test_")
os.environ["ATTRIBUTION_DB_PATH"] = str(Path(_TMP) / "test.db")
os.environ.pop("FB_RESOLVE_ENABLED", None)

from db import db  # noqa: E402
from ingest import fb_link_resolve as fr  # noqa: E402
from web.post_key import post_key  # noqa: E402

FAILED = 0


def check(name, got, want):
    global FAILED
    ok = got == want
    if not ok:
        FAILED += 1
    print(f"  {'ok' if ok else 'FAIL'}: {name}" + ("" if ok else f" — got {got!r}, want {want!r}"))


SHARE = "https://www.facebook.com/share/p/15EmU0CRDl/"
WATCH = "https://fb.watch/GO5Tqt_Q3w/"
PFBID = "https://m.facebook.com/story.php?story_fbid=pfbid0FakeFakeFakeFakeFake055"
DEAD = "https://www.facebook.com/share/p/DEADDEADDE/"
WALLED = "https://www.facebook.com/share/p/WALLWALLWA/"
CLEAN = "https://www.facebook.com/founderhq/posts/1399999999999036"   # already keyable
SPROUT_OPAQUE = "https://www.facebook.com/share/p/SPROUTSPRO/"

RESOLVED = "https://www.facebook.com/founderhq/posts/9899999999025"
RESOLVED_2 = "https://www.facebook.com/founderhq/videos/1231231231231"

REDIRECTS = {
    SHARE: RESOLVED,
    WATCH: RESOLVED_2,
    # pfbid redirect that stays opaque — the honest common case.
    PFBID: "https://www.facebook.com/permalink.php?story_fbid=pfbid09mykxPe&id=55999999003",
    WALLED: "https://www.facebook.com/login/?next=%2Fshare%2Fp%2DLTACGTMEUI",
    DEAD: None,
}
fr._follow = lambda url, timeout=None: REDIRECTS.get(url)  # noqa: SLF001
fr.REQUEST_DELAY_S = 0  # the politeness delay is real; the test must not pay it

db.init_db()
conn = db.get_connection()
for pid, url, src in (("clickup:share", SHARE, "clickup"),
                      ("clickup:watch", WATCH, "clickup"),
                      ("clickup:pfbid", PFBID, "clickup"),
                      ("clickup:walled", WALLED, "clickup"),
                      ("clickup:dead", DEAD, "clickup"),
                      ("clickup:clean", CLEAN, "clickup"),
                      ("sprout:opaque", SPROUT_OPAQUE, "sprout")):
    conn.execute(
        "INSERT INTO posts (post_id, platform, permalink, post_key, source)"
        " VALUES (?, 'facebook', ?, ?, ?)", (pid, url, post_key(url), src))
conn.commit()

print("what counts as opaque:")
check("a /share/ link is opaque", fr.is_opaque(SHARE), True)
check("an fb.watch link is opaque", fr.is_opaque(WATCH), True)
check("a story_fbid=pfbid link is opaque", fr.is_opaque(PFBID), True)
check("a normal /posts/<id> link is NOT", fr.is_opaque(CLEAN), False)
check("a non-Facebook url is NOT",
      fr.is_opaque("https://www.instagram.com/share/p/abc/"), False)
check("None is NOT", fr.is_opaque(None), False)

print()
print("what counts as a wall:")
check("a login redirect is a wall", fr.is_wall(REDIRECTS[WALLED]), True)
check("a real post url is not", fr.is_wall(RESOLVED), False)

print()
print("selection — ticket rows only, opaque only:")
rows = {r["post_id"] for r in fr.pending(conn)}
check("the three opaque ticket links are selected",
      rows, {"clickup:share", "clickup:watch", "clickup:pfbid",
             "clickup:walled", "clickup:dead"})
check("the already-keyable ticket link is NOT selected", "clickup:clean" in rows, False)
check("a SPROUT row is never touched — its id came from an API",
      "sprout:opaque" in rows, False)
conn.close()

print()
print("off by default for WRITES, but a dry run still counts:")
dry = fr.run(dry_run=True)
check("dry run is not skipped", dry["skipped"], None)
check("it would resolve two", dry["resolved"], 2)
check("and wrote nothing", db.get_connection().execute(
    "SELECT COUNT(*) FROM posts WHERE permalink_canonical IS NOT NULL").fetchone()[0], 0)
check("disabled run is a no-op", fr.run()["skipped"], "FB_RESOLVE_ENABLED is not set")

print()
print("enabled — what gets written, and what does NOT:")
os.environ["FB_RESOLVE_ENABLED"] = "1"
st = fr.run()
check("two resolved", st["resolved"], 2)
check("the pfbid row stayed opaque and was COUNTED, not guessed",
      st["by_reason"].get("still_opaque"), 1)
check("the walled row was refused", st["by_reason"].get("login_wall"), 1)
check("the unreachable row was counted", st["by_reason"].get("unreachable"), 1)

c = db.get_connection()


def one(sql, *a):
    r = c.execute(sql, a).fetchone()
    return None if r is None else r[0]


check("the /share/ row now carries the canonical url",
      one("SELECT permalink_canonical FROM posts WHERE post_id='clickup:share'"), RESOLVED)
check("...and a real key",
      one("SELECT post_key FROM posts WHERE post_id='clickup:share'"), post_key(RESOLVED))
check("THE EDITOR'S OWN LINK IS UNTOUCHED — permalink still reads as typed",
      one("SELECT permalink FROM posts WHERE post_id='clickup:share'"), SHARE)
check("the fb.watch row resolved to its video url",
      one("SELECT post_key FROM posts WHERE post_id='clickup:watch'"), post_key(RESOLVED_2))
check("the WALLED row has no canonical url — keying a login page would give\n"
      "        every walled row the same key and link unrelated tickets to one 'post'",
      one("SELECT permalink_canonical FROM posts WHERE post_id='clickup:walled'"), None)
check("...and no key", one("SELECT post_key FROM posts WHERE post_id='clickup:walled'"), None)
check("the still-opaque pfbid row has no key",
      one("SELECT post_key FROM posts WHERE post_id='clickup:pfbid'"), None)
check("the unreachable row has no key",
      one("SELECT post_key FROM posts WHERE post_id='clickup:dead'"), None)
c.close()

print()
print("idempotent — a resolved row is not reconsidered:")
again = fr.run()
check("nothing left to resolve", again["resolved"], 0)
check("the two resolved rows dropped out of the queue", again["considered"], 3)
os.environ.pop("FB_RESOLVE_ENABLED", None)

print()
print("FAILED" if FAILED else "PASS", f"({FAILED} failure(s))" if FAILED else "")
sys.exit(1 if FAILED else 0)

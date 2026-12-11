"""ingest/rekey_to_air.py — Sprout-held keys become A.I.R. identities; references follow.

    ./.venv/bin/python tests/ingest/test_rekey_to_air.py
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))
os.environ["ATTRIBUTION_DB_PATH"] = str(Path(tempfile.mkdtemp(prefix="rekey_")) / "t.db")

from db import db  # noqa: E402
from ingest import rekey_to_air as RK  # noqa: E402
from web.post_key import post_key  # noqa: E402

FAILED = 0


def check(name, got, want):
    global FAILED
    ok = got == want
    if not ok:
        FAILED += 1
    print(f"  {'ok' if ok else 'FAIL'}: {name}" + ("" if ok else f" — got {got!r}, want {want!r}"))


U1 = "https://www.instagram.com/p/REKEY111111/"      # Sprout-held, A.I.R. holds it -> rekey
U2 = "https://www.facebook.com/reel/222222222/"      # Sprout-held, a local A.I.R. row exists -> merge
U2B = "https://www.facebook.com/249999999999010/posts/222222222"   # the same post under FB's other key space
U3 = "https://www.instagram.com/p/GAPLINK3333/"      # Sprout-only, a ticket links it -> gap_linked
U4 = "https://www.instagram.com/p/GAPNONE4444/"      # Sprout-only, nobody links it -> gap_unlinked
db.init_db()
c = db.get_connection()
for cid in ("post:1", "post:2", "post:3", "post:4", "air:facebook:222"):
    c.execute("INSERT INTO content(content_id, origin, title, pipeline) VALUES(?,'sprout','x','alt')", (cid,))
c.execute("INSERT INTO content(content_id, origin, pipeline, clickup_status, title, clickup_task_id, permalink_missing) "
          "VALUES('t3','clickup','main','complete','ticket 3','TASK3',0)")
for pid, cid, plat, url, src in (("instagram:s1", "post:1", "instagram", U1, "sprout"),
                                 ("facebook:s2", "post:2", "facebook", U2, "sprout"),
                                 ("instagram:s3", "post:3", "instagram", U3, "sprout"),
                                 ("instagram:s4", "post:4", "instagram", U4, "sprout"),
                                 ("facebook:air:222", "air:facebook:222", "facebook", U2B, "air")):
    c.execute("INSERT INTO posts(post_id, content_id, platform, handle, permalink, post_key, source, published_at) "
              "VALUES(?,?,?,'founderhq',?,?,?,'2026-06-01T00:00:00+00:00')", (pid, cid, plat, url, post_key(url), src))
# the ticket's Live Link rows: the IG link, plus the ingest's cross-platform duplicate (an FB row for an IG url)
c.execute("INSERT INTO posts(post_id, content_id, platform, permalink, post_key, source) VALUES('instagram:clk3','t3','instagram',?,?,'clickup')", (U3, post_key(U3)))
c.execute("INSERT INTO posts(post_id, content_id, platform, permalink, post_key, source) VALUES('facebook:clk3','t3','facebook',?,?,'clickup')", (U3, post_key(U3)))
# a ticket filed under Facebook whose ONLY link row carries an IG url: re-platformed, never deleted
U7 = "https://www.instagram.com/p/ONLYROW7777/"
c.execute("INSERT INTO content(content_id, origin, pipeline, clickup_status, title, clickup_task_id, permalink_missing) "
          "VALUES('t7','clickup','main','complete','ticket 7','TASK7',0)")
c.execute("INSERT INTO posts(post_id, content_id, platform, permalink, post_key, source) VALUES('facebook:clk7','t7','facebook',?,?,'clickup')", (U7, post_key(U7)))
# references on the Sprout rows: metrics (two sources), a suggestion, a publer link
c.execute("INSERT INTO post_metrics(post_id, captured_at, source_system, views) VALUES('instagram:s1','2026-06-10T00:00:00+00:00','sprout',100)")
c.execute("INSERT INTO post_metrics(post_id, captured_at, source_system, views) VALUES('instagram:s1','2026-06-10T00:00:00+00:00','air',170)")
c.execute("INSERT INTO post_metrics(post_id, captured_at, source_system, views) VALUES('facebook:s2','2026-06-10T00:00:00+00:00','air',50)")
c.execute("INSERT INTO post_metrics(post_id, captured_at, source_system, views) VALUES('facebook:air:222','2026-06-10T00:00:00+00:00','air',55)")  # the merge target already has this capture
c.execute("INSERT INTO publer_posts(publer_id) VALUES('pub1')") if [r[1] for r in c.execute("PRAGMA table_info(publer_posts)")] == ["publer_id"] else None
c.commit()

# a Facebook post A.I.R. holds under an OPAQUE pfbid url (post_key abstains): its key comes
# from the native id, and matches the numeric /posts/<id> permalink Sprout stored
U5 = "https://www.facebook.com/249999999999010/posts/1899999999999007"
c.execute("INSERT INTO content(content_id, origin, title, pipeline) VALUES('post:5','sprout','x','alt')")
c.execute("INSERT INTO posts(post_id, content_id, platform, handle, permalink, post_key, source, published_at) "
          "VALUES('facebook:s5','post:5','facebook','Founder Prime',?,?,'sprout','2026-04-30T00:00:00+00:00')", (U5, post_key(U5)))
c.commit()
# The target id ALREADY EXISTS under another source (a row keyed differently, or unkeyed):
# the Sprout row must MERGE into it, never collide — the first production apply collided here.
U6 = "https://www.facebook.com/reel/666666666/"
c.execute("INSERT INTO content(content_id, origin, title, pipeline) VALUES('post:s6','sprout','x','alt')")
c.execute("INSERT INTO posts(post_id, content_id, platform, handle, permalink, post_key, source, published_at) "
          "VALUES('facebook:s6','post:s6','facebook','founderhq',?,?,'sprout','2026-06-01T00:00:00+00:00')", (U6, post_key(U6)))
c.execute("INSERT INTO content(content_id, origin, title, pipeline) VALUES('air:facebook:666666666','air','x','alt')")
c.execute("INSERT INTO posts(post_id, content_id, platform, handle, permalink, post_key, source, published_at) "
          "VALUES('facebook:air:666666666','air:facebook:666666666','facebook','founderhq','https://www.facebook.com/founder/posts/pfbid0X',NULL,'air','2026-06-01T00:00:00+00:00')")
c.execute("INSERT INTO post_metrics(post_id, captured_at, source_system, views) VALUES('facebook:s6','2026-06-10T00:00:00+00:00','sprout',7)")
c.commit()
# a Sprout row whose PERMALINK shape keys differently from A.I.R.'s url but whose NATIVE id A.I.R.
# holds: the same post — second tier (the first production plan left 1,835 main-IG rows on this)
c.execute("INSERT INTO content(content_id, origin, title, pipeline) VALUES('post:s8','sprout','x','alt')")
c.execute("INSERT INTO posts(post_id, content_id, platform, handle, permalink, post_key, native_post_id, source, published_at, post_format) "
          "VALUES('instagram:s8','post:s8','instagram','Founder Pr-I-Me','https://www.instagram.com/stories/founderhq/18888/','ig:story:x','18888','sprout','2026-06-01T00:00:00+00:00','INSTAGRAM_STORY')")
c.commit()
AIR = [{"platform": "IG", "post_id": "111", "post_url": U1},
       {"platform": "IG", "post_id": "18888", "post_url": "https://www.instagram.com/p/OLEIEOHXDM7/"},
       {"platform": "FB", "post_id": "666666666", "post_url": U6},
       {"platform": "FB", "post_id": "1899999999999007", "post_url": "https://www.facebook.com/founder/posts/pfbid0FakeFakeFakeFakeFakeFakeFakeFakeFakeFakeFakeFakeFakeFakeFakeFak054"},
       {"platform": "FB", "post_id": "222", "post_url": U2},
       {"platform": "TH", "post_id": "999", "post_url": "https://www.threads.com/@founderhq/post/NOTHELD"}]
km = RK.air_key_map(AIR)
check("A.I.R.'s keys map to (platform, native id)", km[post_key(U1)], ("instagram", "111"))

p = RK.plan(c, km)
check("the plan sorts every Sprout row into exactly one bucket",
      p["summary"]["sprout_rows"], 7)
check("a row whose url keys differently but whose NATIVE id A.I.R. holds re-keys (second tier)",
      ([x["new"] for x in p["rekey"] if x["old"] == "instagram:s8"], p["summary"]["resolved_by_native_id"]),
      (["instagram:air:18888"], 1))
check("the residual gap carries per-handle examples (format, permalink, native id, date)",
      list(p["summary"]["gap_unlinked_examples"]["instagram · founderhq"][0]), ["format", "permalink", "native_post_id", "date"])
check("a target id that already exists (an unkeyed A.I.R. row here) -> MERGE, never a collision",
      ([x["old"] for x in p["rekey"] if x["new"] == "facebook:air:666666666"],
       [x["old"] for x in p["merge"] if x["new"] == "facebook:air:666666666"]), ([], ["facebook:s6"]))
check("rekey: the IG post A.I.R. holds, AND the FB post A.I.R. holds under a pfbid url (keyed\n"
      "        from its native id — the first production plan called it a gap)",
      [(x["old"], x["new"]) for x in p["rekey"] if "666" not in x["new"] and "18888" not in x["new"]],
      [("facebook:s5", "facebook:air:1899999999999007"), ("instagram:s1", "instagram:air:111")])
check("merge: the FB post whose A.I.R. row already exists locally",
      [(x["old"], x["new"]) for x in p["merge"] if "666" not in x["new"]], [("facebook:s2", "facebook:air:222")])
check("gap_linked: the Sprout-only post a ticket points at — the gap to close in A.I.R.",
      [x["post_id"] for x in p["gap_linked"]], ["instagram:s3"])
check("gap_unlinked: Sprout-only inventory nobody links", [x["post_id"] for x in p["gap_unlinked"]], ["instagram:s4"])
check("...counted by platform · handle over EVERY row, most first",
      p["summary"]["gap_unlinked_by_handle"], {"instagram · founderhq": 1})
check("clickup_dupes: the FB row the ingest minted for an IG url is DELETED when its IG twin\n"
      "        exists, and RE-PLATFORMED when it is the ticket's only link row",
      sorted((x["post_id"], x["url_platform"], x["action"]) for x in p["clickup_dupes"]),
      [("facebook:clk3", "instagram", "delete"), ("facebook:clk7", "instagram", "replatform")])
check("platform_of_key reads the key's prefix", (RK.platform_of_key("fb:p:1"), RK.platform_of_key("ig:abc"), RK.platform_of_key(None)), ("facebook", "instagram", None))

done = RK.apply(c, p)
check("applied", (done["rekeyed"], done["merged"], done["dupes_deleted"]), (3, 2, 1))
check("the merged row's metric followed onto the surviving A.I.R. row, which took the KEY",
      ([tuple(r) for r in c.execute("SELECT views FROM post_metrics WHERE post_id='facebook:air:666666666'")],
       c.execute("SELECT post_key FROM posts WHERE post_id='facebook:air:666666666'").fetchone()[0]), ([(7,)], post_key(U6)))
rows = {r[0]: dict(zip(("source", "native", "key"), r[1:])) for r in c.execute("SELECT post_id, source, native_post_id, post_key FROM posts")}
check("the Sprout row IS now the A.I.R. row (same key, A.I.R.'s id and native id)",
      (("instagram:s1" in rows), rows["instagram:air:111"]), (False, {"source": "air", "native": "111", "key": post_key(U1)}))
check("...and its metrics followed, both sources",
      sorted(tuple(r) for r in c.execute("SELECT source_system, views FROM post_metrics WHERE post_id='instagram:air:111'")), [("air", 170), ("sprout", 100)])
check("the merged Sprout row is gone; the A.I.R. row kept its own capture (UPDATE OR IGNORE)\n"
      "        and took the Sprout row's KEY, the one Live Links join on",
      ("facebook:s2" in rows, [tuple(r) for r in c.execute("SELECT views FROM post_metrics WHERE post_id='facebook:air:222'")],
       rows["facebook:air:222"]["key"]), (False, [(55,)], post_key(U2)))
check("the duplicate is deleted, the real one stays, and the only-row ticket keeps its link on\n"
      "        the url's platform",
      sorted(tuple(r) for r in c.execute("SELECT post_id, platform FROM posts WHERE source='clickup'")),
      [("facebook:clk7", "instagram"), ("instagram:clk3", "instagram")])
check("the gaps are untouched — nothing is deleted before the operator sees the list",
      ("instagram:s3" in rows, "instagram:s4" in rows), (True, True))
check("no dangling reference anywhere",
      c.execute("SELECT COUNT(*) FROM post_metrics m LEFT JOIN posts p ON p.post_id = m.post_id WHERE p.post_id IS NULL").fetchone()[0], 0)
p2 = RK.plan(c, km)
check("idempotent: a second plan has nothing to rekey, merge or delete",
      (p2["summary"]["rekey"], p2["summary"]["merge"], p2["summary"]["clickup_dupes"]), (0, 0, 0))
c.close()
print()
print("FAILED" if FAILED else "PASS", f"({FAILED} failure(s))" if FAILED else "")
sys.exit(1 if FAILED else 0)

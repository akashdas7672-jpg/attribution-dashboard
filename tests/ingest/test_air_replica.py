"""ingest/air_replica.py — the ONE A.I.R.-derived writer of posts + post_metrics.

Pinned here:
  * the key-holder rule: A.I.R.'s metrics attach to WHICHEVER metric-bearing row
    holds a post's key (a Sprout row today), and an A.I.R. row is inserted only for
    keys nobody holds — the unique index is never fought;
  * the row key is the one ingest/air_posts already used, so existing A.I.R. rows
    are updated in place, never duplicated;
  * daily lifetime_views from A.I.R.'s snapshots land as one metric row per day on
    the holder, current-state counts at today's capture;
  * off by default: no flag -> counted, nothing written; dry run never writes;
  * idempotent: a second run changes nothing.

No network (A.I.R. fetches are stubbed), no pytest.

    ./.venv/bin/python tests/ingest/test_air_replica.py
"""
from __future__ import annotations

import os
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

os.environ["ATTRIBUTION_DB_PATH"] = str(Path(tempfile.mkdtemp(prefix="airrep_")) / "t.db")
os.environ["AIR_DATABASE_URL"] = "postgresql://stub/air"
os.environ.pop("AIR_REPLICA_ENABLED", None)

from db import db  # noqa: E402
from ingest import air_replica as R  # noqa: E402
from web.post_key import post_key  # noqa: E402

FAILED = 0


def check(name, got, want):
    global FAILED
    ok = got == want
    if not ok:
        FAILED += 1
    print(f"  {'ok' if ok else 'FAIL'}: {name}" + ("" if ok else f" — got {got!r}, want {want!r}"))


T = datetime(2026, 9, 20, 12, 0, tzinfo=timezone.utc)
AIR_ROWS = [
    # held by a SPROUT row locally (same key): metrics go to the Sprout row, no new posts row
    {"id": 1, "platform": "IG", "post_id": "111", "post_url": "https://www.instagram.com/p/HELD1234567/",
     "post_type": "reel", "caption": "held by sprout", "published_at": T, "duration_seconds": 40,
     "views": 1000, "likes": 10, "comments": 2, "shares": 1, "saves": 3, "reach": 900, "impressions": 950,
     "engagement_rate": 0.05, "handle": "founderhq", "air_brand_id": 8170, "brand_name": "FounderHQ™",
     "hashtags": None, "mentions": None, "tags": None, "url_dead": None, "caption_description": None,
     "post_format": None, "thumbnail_url": None, "last_updated_at": T},
    # already an A.I.R. row locally (air_posts wrote it): updated in place
    {"id": 2, "platform": "FB", "post_id": "222", "post_url": "https://www.facebook.com/reel/222/",
     "post_type": "reel", "caption": "old air row", "published_at": T, "duration_seconds": 30,
     "views": 500, "likes": 5, "comments": 1, "shares": 0, "saves": 0, "reach": None, "impressions": None,
     "engagement_rate": None, "handle": "Founder Prime", "air_brand_id": 8170, "brand_name": "FounderHQ™",
     "hashtags": '["a"]', "mentions": None, "tags": None, "url_dead": 0, "caption_description": None,
     "post_format": None, "thumbnail_url": None, "last_updated_at": T},
    # nobody holds it: a new A.I.R. row (Threads — a platform the Sprout mirror never had)
    {"id": 3, "platform": "TH", "post_id": "333", "post_url": "https://www.threads.com/@founderhq/post/ABC333",
     "post_type": "text", "caption": "new threads post", "published_at": T, "duration_seconds": None,
     "views": 70, "likes": 7, "comments": 0, "shares": 0, "saves": 0, "reach": None, "impressions": None,
     "engagement_rate": None, "handle": "founderhq", "air_brand_id": 8167, "brand_name": "FV Video Experience",
     "hashtags": None, "mentions": None, "tags": None, "url_dead": None, "caption_description": None,
     "post_format": None, "thumbnail_url": None, "last_updated_at": T},
    # the SAME url as post 111 under a second native id: one key, one metric-bearing row
    {"id": 5, "platform": "IG", "post_id": "111b", "post_url": "https://www.instagram.com/p/HELD1234567/",
     "post_type": "reel", "caption": "dup", "published_at": T, "duration_seconds": 40,
     "views": 1001, "likes": 11, "comments": 2, "shares": 1, "saves": 3, "reach": 901, "impressions": 951,
     "engagement_rate": 0.05, "handle": "founderhq", "air_brand_id": 8170, "brand_name": "FounderHQ™",
     "hashtags": None, "mentions": None, "tags": None, "url_dead": None, "caption_description": None,
     "post_format": None, "thumbnail_url": None, "last_updated_at": T},
    # a key an EXISTING A.I.R. row holds under a DIFFERENT id (the first production failure):
    # the holder keeps it, this post's metrics go to the holder, no second row
    {"id": 6, "platform": "TT", "post_id": "666new", "post_url": "https://www.tiktok.com/@founderhq/video/666",
     "post_type": "video", "caption": "rekeyed", "published_at": T, "duration_seconds": 20,
     "views": 42, "likes": 4, "comments": 0, "shares": 0, "saves": 0, "reach": None, "impressions": None,
     "engagement_rate": None, "handle": "founderhq", "air_brand_id": 8170, "brand_name": "FounderHQ™",
     "hashtags": None, "mentions": None, "tags": None, "url_dead": None, "caption_description": None,
     "post_format": None, "thumbnail_url": None, "last_updated_at": T},
    # a reply-like row A.I.R. still returns with an unknown platform code: counted, skipped
    {"id": 4, "platform": "ZZ", "post_id": "444", "post_url": "https://example.com/x", "post_type": "text",
     "caption": "?", "published_at": T, "duration_seconds": None, "views": 0, "likes": 0, "comments": 0,
     "shares": 0, "saves": 0, "reach": None, "impressions": None, "engagement_rate": None, "handle": "x",
     "air_brand_id": None, "brand_name": None, "hashtags": None, "mentions": None, "tags": None,
     "url_dead": None, "caption_description": None, "post_format": None, "thumbnail_url": None,
     "last_updated_at": T},
]
SNAPS = [
    {"platform": "IG", "post_id": "111", "snapshot_date": "2026-09-21", "lifetime_views": 800},
    {"platform": "IG", "post_id": "111", "snapshot_date": "2026-09-22", "lifetime_views": 1000},
    {"platform": "TH", "post_id": "333", "snapshot_date": "2026-09-22", "lifetime_views": 70},
    {"platform": "IG", "post_id": "999", "snapshot_date": "2026-09-22", "lifetime_views": 1},   # not a post we read
]
R._fetch_posts = lambda dsn, since: [dict(r) for r in AIR_ROWS]        # noqa: SLF001
R._fetch_snapshots = lambda dsn, since_date: [dict(s) for s in SNAPS]  # noqa: SLF001

db.init_db()
c = db.get_connection()
c.execute("INSERT INTO content(content_id, origin, title, pipeline) VALUES('post:s1','sprout','held by sprout','alt')")
c.execute("INSERT INTO posts(post_id, content_id, platform, handle, post_format, permalink, post_key, source, published_at) "
          "VALUES('instagram:sproutguid1','post:s1','instagram','founderhq','INSTAGRAM_REEL',?,?,'sprout',?)",
          ("https://www.instagram.com/p/HELD1234567/?hl=en", post_key("https://www.instagram.com/p/HELD1234567/?hl=en"), T.isoformat()))
c.execute("INSERT INTO content(content_id, origin, title, pipeline) VALUES('air:tiktok:666old','air','rekeyed','alt')")
c.execute("INSERT INTO posts(post_id, content_id, platform, handle, post_format, permalink, post_key, source, published_at) "
          "VALUES('tiktok:air:666old','air:tiktok:666old','tiktok','founderhq','TIKTOK_VIDEO',?,?,'air',?)",
          ("https://www.tiktok.com/@founderhq/video/666", post_key("https://www.tiktok.com/@founderhq/video/666"), T.isoformat()))
c.execute("INSERT INTO content(content_id, origin, title, pipeline) VALUES('air:facebook:222','air','old air row','alt')")
c.execute("INSERT INTO posts(post_id, content_id, platform, handle, post_format, permalink, post_key, source, published_at) "
          "VALUES('facebook:air:222','air:facebook:222','facebook','Founder Prime','FACEBOOK_REEL',?,?,'air',?)",
          ("https://www.facebook.com/reel/222/", post_key("https://www.facebook.com/reel/222/"), T.isoformat()))
c.commit(); c.close()

print("OFF BY DEFAULT — counted, nothing written:")
st = R.run()
check("the flag gates the write and says so", st["skipped"], "AIR_REPLICA_ENABLED is not set")
check("...but everything was COUNTED: keys held by sprout / air / nobody, plus the duplicate",
      (st["holders"], st["duplicate_key"]), ({"sprout": 1, "air": 2, "none": 1}, 1))
check("the unknown platform code was counted, not guessed", st["unknown_platform"], 1)
check("what WOULD be written (the duplicate writes nothing)",
      (st["posts_upserted"], st["metrics_current"], st["snapshot_rows"]), (2, 4, 3))
check("the unmatched snapshot (a post outside the read) is counted", st["snapshot_rows_unmatched"], 1)
c = db.get_connection()
check("nothing was written", (c.execute("SELECT COUNT(*) FROM posts").fetchone()[0],
                              c.execute("SELECT COUNT(*) FROM post_metrics").fetchone()[0]), (3, 0))
c.close()

print()
print("THE WRITE:")
os.environ["AIR_REPLICA_ENABLED"] = "1"
st = R.run()
c = db.get_connection()
rows = {r["post_id"]: dict(r) for r in c.execute("SELECT * FROM posts")}
check("no A.I.R. row was inserted for the key the SPROUT row holds — the unique index is\n"
      "        never fought; the Sprout row stays the holder until the re-key",
      sorted(rows), ["facebook:air:222", "instagram:sproutguid1", "threads:air:333", "tiktok:air:666old"])
check("a key an EXISTING A.I.R. row holds under another id: no second row, metrics on the holder",
      [tuple(r) for r in c.execute("SELECT post_id, views FROM post_metrics WHERE views = 42")], [("tiktok:air:666old", 42)])
check("...and the write did not need the backstop", st["key_conflicts"], 0)
check("...its metrics landed on the SPROUT row",
      [tuple(r) for r in c.execute("SELECT views, likes, reach FROM post_metrics WHERE post_id='instagram:sproutguid1' "
                                   "AND source_system='air'")], [(1000, 10, 900)])
check("the existing A.I.R. row was UPDATED in place (same key as ingest/air_posts), hashtags refreshed",
      (rows["facebook:air:222"]["hashtags"], rows["facebook:air:222"]["native_post_id"]), ('["a"]', "222"))
th = rows["threads:air:333"]
check("the Threads post got a new A.I.R. row with the key the editor matcher joins on",
      (th["source"], th["post_key"], th["handle"], th["handle_type"], th["platform"]),
      ("air", post_key("https://www.threads.com/@founderhq/post/ABC333"), "founderhq", "main", "threads"))
snaps = [tuple(r) for r in c.execute("SELECT post_id, substr(captured_at,1,10), views FROM post_metrics "
                                     "WHERE source_system='air_daily' ORDER BY post_id, captured_at")]
check("daily lifetime views landed on the holder, one row per snapshot day, current state at today",
      [s for s in snaps if s[0] == "instagram:sproutguid1"][:2],
      [("instagram:sproutguid1", "2026-09-21", 800), ("instagram:sproutguid1", "2026-09-22", 1000)])
check("the current-state capture carries the full metric set",
      c.execute("SELECT COUNT(*) FROM post_metrics WHERE source_system='air' AND likes IS NOT NULL").fetchone()[0], 4)
before = c.execute("SELECT COUNT(*) FROM post_metrics").fetchone()[0]
c.close()

print()
print("FACEBOOK pfbid urls key from the native id (post_key abstains on them):")
check("bare story id", R.air_row_key("FB", "1899999999999007", "https://www.facebook.com/founder/posts/pfbid04Uj"), "fb:p:1899999999999007")
check("Graph {page}_{story} id -> the story suffix", R.air_row_key("FB", "249999999999010_1899999999999007", None), "fb:p:1899999999999007")
check("a keyable url still wins", R.air_row_key("FB", "999", "https://www.facebook.com/reel/222/"), post_key("https://www.facebook.com/reel/222/"))
check("other platforms never guess", R.air_row_key("IG", "123", None), None)

print()
print("IDEMPOTENT:")
st2 = R.run()
c = db.get_connection()
check("a second run adds no rows", c.execute("SELECT COUNT(*) FROM post_metrics").fetchone()[0], before)
check("...and resumes the daily views from the newest capture held, minus the overlap",
      st2["snapshots_since"] < "2026-09-22", True)
c.close()

print()
print("DRY RUN never writes even with the flag on:")
R._fetch_posts = lambda dsn, since: [dict(AIR_ROWS[0], views=5555)]  # noqa: SLF001
st3 = R.run(dry_run=True)
c = db.get_connection()
check("counted", st3["metrics_current"], 1)
check("not written", c.execute("SELECT COUNT(*) FROM post_metrics WHERE views=5555").fetchone()[0], 0)
c.close()

print()
print("FAILED" if FAILED else "PASS", f"({FAILED} failure(s))" if FAILED else "")
sys.exit(1 if FAILED else 0)

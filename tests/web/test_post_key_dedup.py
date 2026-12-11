"""posts.post_key — the persisted dedup key and the constraint it enforces.

No network, no pytest. Run directly:
    ./.venv/bin/python tests/web/test_post_key_dedup.py

WHY THIS EXISTS
---------------
`ingest/sprout.py:_upsert_post` conflicts on `post_id` only, and a Sprout post_id
is `f"{platform}:{guid}"` — built from SPROUT'S OWN guid. A.I.R. rows cannot know
that guid, so an A.I.R.-sourced insert of the same real post would land as a
SECOND row. `LATEST_METRICS_CTE` groups by `post_id`, so both rows survive the
collapse and every aggregate on the dashboard — leaderboard, channels, split,
every editor's impressions — silently double-counts.

So the dedup key is persisted on the row and enforced by the DATABASE, not by
each writer remembering to check.

SCOPE IS THE SUBTLE PART. A ClickUp link-row and a Sprout post for the same URL
share a key ON PURPOSE — that pairing IS the editor-coverage join
(`api._editor_match_cte`). Uniqueness therefore applies only to METRIC-BEARING
sources (`sprout`, `air`). Getting this wrong in either direction is a bug:
too broad and the coverage join dies, too narrow and the double-count returns.

Proves:
  1. The column exists and is backfilled from existing permalinks on migration.
  2. Two metric-bearing rows for one real post are REJECTED, even with different
     post_ids and different URL spellings of the same post.
  3. A ClickUp row and a Sprout row for the same key still coexist.
  4. Abstaining permalinks (NULL key) never collide — many may coexist.
  5. Sprout's writer sets post_key at write time, so the index actually fires on
     live inserts rather than only after the next boot-time backfill.
"""
from __future__ import annotations

import os
import sqlite3
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

_TMP = tempfile.mkdtemp(prefix="post_key_dedup_test_")
os.environ["ATTRIBUTION_DB_PATH"] = str(Path(_TMP) / "test.db")

from db import db  # noqa: E402
from web.post_key import post_key  # noqa: E402

FAILED = 0


def check(name, got, want):
    global FAILED
    ok = got == want
    if not ok:
        FAILED += 1
    print(f"  {'ok' if ok else 'FAIL'}: {name}" + ("" if ok else f" — got {got!r}, want {want!r}"))


def _post(conn, post_id, permalink, source, key=None, content_id=None):
    conn.execute(
        "INSERT INTO posts (post_id, content_id, platform, permalink, post_key, source)"
        " VALUES (?,?, 'instagram', ?, ?, ?)",
        (post_id, content_id, permalink, key if key is not None else post_key(permalink), source),
    )


IG_A = "https://www.instagram.com/p/AAAAAAAAAAA/"
# The SAME post, spelled differently — /reel/ vs /p/, plus a tracking param.
IG_A_ALT = "https://instagram.com/reel/AAAAAAAAAAA/?igsh=abc123"

db.init_db()
conn = db.get_connection()

print("column + backfill:")
cols = {r["name"] for r in conn.execute("PRAGMA table_info(posts)")}
check("posts.post_key exists", "post_key" in cols, True)

# A row written WITHOUT a key (as a pre-migration row would be), then backfilled.
conn.execute(
    "INSERT INTO posts (post_id, platform, permalink, source)"
    " VALUES ('instagram:legacy', 'instagram', ?, 'sprout')", (IG_A,)
)
conn.commit()
db._backfill_post_key(conn)
conn.commit()
got = conn.execute("SELECT post_key FROM posts WHERE post_id='instagram:legacy'").fetchone()[0]
check("existing permalink backfilled to its key", got, "ig:AAAAAAAAAAA")

print()
print("the constraint bites — one real post, one metric-bearing row:")
raised = None
try:
    # Different post_id, different URL spelling, same real post, same metric source.
    _post(conn, "instagram:air:18000", IG_A_ALT, "air")
    conn.commit()
except sqlite3.IntegrityError as exc:
    raised = str(exc)
    conn.rollback()
check("a second metric-bearing row for the same post is rejected", raised is not None, True)
check("both spellings reduce to one key", post_key(IG_A), post_key(IG_A_ALT))
n = conn.execute("SELECT COUNT(*) FROM posts WHERE post_key='ig:AAAAAAAAAAA'").fetchone()[0]
check("exactly one row survives", n, 1)

print()
print("scope — the coverage join must NOT be broken:")
raised2 = None
try:
    # The ClickUp link-row for the SAME post. This pairing is the editor-coverage
    # join and has to stay legal.
    _post(conn, "instagram:clickup:hash", IG_A, "clickup")
    conn.commit()
except sqlite3.IntegrityError as exc:
    raised2 = str(exc)
    conn.rollback()
check("a ClickUp row sharing the key is allowed", raised2, None)
n = conn.execute("SELECT COUNT(*) FROM posts WHERE post_key='ig:AAAAAAAAAAA'").fetchone()[0]
check("clickup + sprout coexist under one key", n, 2)

print()
print("abstains never collide:")
# post_key returns None for opaque FB forms — NULLs must not dedupe each other.
for i, url in enumerate((
    "https://www.facebook.com/permalink/pfbid0qrc/",
    "https://www.facebook.com/permalink/pfbid0uop/",
    "https://www.facebook.com/share/xyz/",
)):
    check(f"abstaining url {i} keys to NULL", post_key(url), None)
    conn.execute(
        "INSERT INTO posts (post_id, platform, permalink, post_key, source)"
        " VALUES (?, 'facebook', ?, ?, 'sprout')", (f"facebook:abstain{i}", url, post_key(url)),
    )
conn.commit()
n = conn.execute("SELECT COUNT(*) FROM posts WHERE post_key IS NULL AND source='sprout'").fetchone()[0]
check("three NULL-key rows coexist", n, 3)
conn.close()

print()
print("Sprout's one-status-two-formats pair stays LEGAL (production 2026-08-21):")
# The single collision that blocked the index in production: one X status carried
# by Sprout as both a TWEET and a RETWEET_COMMENT, same handle, same permalink,
# same native id, both with metrics. api.EXCLUDED_FORMATS already keeps
# TWITTER_REPLY/RETWEET_COMMENT out of every default aggregate, so the pair never
# double-counts anything displayed — forbidding it would break a real ingest.
X_URL = "https://twitter.com/founderhq/status/2299999999999999005"
conn = db.get_connection()
raised3 = None
try:
    for pid, fmt in (("x:t:2299999999999999005", "TWEET"),
                     ("x:rc:2299999999999999005", "RETWEET_COMMENT")):
        conn.execute(
            "INSERT INTO posts (post_id, platform, handle, post_format, permalink,"
            " post_key, source) VALUES (?, 'x', 'Founder Prime', ?, ?, ?, 'sprout')",
            (pid, fmt, X_URL, post_key(X_URL)),
        )
    conn.commit()
except sqlite3.IntegrityError as exc:
    raised3 = str(exc)
    conn.rollback()
check("TWEET + RETWEET_COMMENT for one status coexist", raised3, None)
n = conn.execute("SELECT COUNT(*) FROM posts WHERE post_key=?", (post_key(X_URL),)).fetchone()[0]
check("both rows survive", n, 2)

# But a THIRD row in a NON-excluded format is still refused — the exemption is
# for the reply/retweet classes only, not a hole in the constraint.
raised4 = None
try:
    conn.execute(
        "INSERT INTO posts (post_id, platform, handle, post_format, permalink,"
        " post_key, source) VALUES ('x:air:dup','x','Founder Prime','TWEET', ?, ?, 'air')",
        (X_URL, post_key(X_URL)),
    )
    conn.commit()
except sqlite3.IntegrityError as exc:
    raised4 = str(exc)
    conn.rollback()
check("an A.I.R. duplicate in a normal format is still rejected", raised4 is not None, True)
conn.close()

print()
print("sprout's writer stamps the key at write time:")
src = (ROOT / "ingest" / "sprout.py").read_text()
check("post_key is in the INSERT column list", "permalink, post_key, native_post_id" in src, True)
check("post_key is carried on the row dict", '"post_key": _post_key(perma_link)' in src, True)
check("ON CONFLICT preserves an existing key",
      "post_key       = COALESCE(excluded.post_key, posts.post_key)" in src, True)

print()
print("FAILED" if FAILED else "PASS", f"({FAILED} failure(s))" if FAILED else "")
sys.exit(1 if FAILED else 0)

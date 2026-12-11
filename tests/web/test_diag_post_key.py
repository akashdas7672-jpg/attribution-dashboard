"""post_key collision diagnostics (web/diag_post_key.py).

No network, no pytest. Run directly:
    ./.venv/bin/python tests/web/test_diag_post_key.py

Production's 2026-08-21 boot logged one colliding key and therefore did NOT create
the dedup unique index. This endpoint exists to show WHICH rows collide, because
the two possible causes call for opposite fixes:

  * same permalink, same handle  -> one post ingested twice. Artefact. Reconcile
    the rows; the constraint as written is correct.
  * same permalink, two handles  -> Sprout reporting one status under two
    profiles. Then `post_key` alone is TOO STRICT a scope and forcing the index
    would break the nightly sync.

`distinct_handles` is the field that discriminates, so it is what these tests pin.

Also proves the readiness gate is honest: `safe_to_enable_air_posts` must be
False while anything blocks, since that flag is what gates promoting A.I.R. to a
post source.
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

_TMP = tempfile.mkdtemp(prefix="diag_post_key_test_")
os.environ["ATTRIBUTION_DB_PATH"] = str(Path(_TMP) / "test.db")
os.environ.setdefault("SESSION_SECRET", "test-secret-never-real")
os.environ.setdefault("KLIPER_DISABLE_AUTH", "1")

from db import db  # noqa: E402
from web.post_key import post_key  # noqa: E402

FAILED = 0


def check(name, got, want):
    global FAILED
    ok = got == want
    if not ok:
        FAILED += 1
    print(f"  {'ok' if ok else 'FAIL'}: {name}" + ("" if ok else f" — got {got!r}, want {want!r}"))


X_URL = "https://twitter.com/founderhq/status/2299999999999999005"
IG_URL = "https://www.instagram.com/p/AAAAAAAAAAA/"

db.init_db()
conn = db.get_connection()

# Reproduce production's ORDERING, not just its data. A fresh DB has no
# collisions, so init_db creates the unique index immediately — and then the
# colliding rows cannot be written at all. Production got here the other way
# round: the rows predate the index, which is precisely why the migration had to
# fail open. Drop it first so this fixture matches the real state.
conn.execute("DROP INDEX IF EXISTS uq_posts_post_key_metric_src")

# Two SPROUT rows for one X status under two different handles — the shape
# production is actually blocked on. Written before the index exists, which is
# exactly how the real collision got in.
for pid, handle in (("x:guidA", "Founder Prime"), ("x:guidB", "FounderHQ Video Experience")):
    conn.execute(
        "INSERT INTO posts (post_id, platform, handle, permalink, post_key, source)"
        " VALUES (?, 'x', ?, ?, ?, 'sprout')", (pid, handle, X_URL, post_key(X_URL)),
    )
conn.execute(
    "INSERT INTO post_metrics (post_id, captured_at, source_system, views)"
    " VALUES ('x:guidA','2026-08-01','sprout', 5)"
)

# A ClickUp link row + its Sprout post: shares a key BY DESIGN (the coverage
# join). Must never be reported as blocking.
conn.execute(
    "INSERT INTO posts (post_id, platform, handle, permalink, post_key, source)"
    " VALUES ('instagram:sprout1','instagram','Founder Pr-I-Me', ?, ?, 'sprout')",
    (IG_URL, post_key(IG_URL)),
)
conn.execute(
    "INSERT INTO posts (post_id, platform, permalink, post_key, source)"
    " VALUES ('instagram:clickup1','instagram', ?, ?, 'clickup')",
    (IG_URL, post_key(IG_URL)),
)
# The REAL production shape: one X status under two formats, one handle. Exempt
# from the constraint (api.EXCLUDED_FORMATS keeps RETWEET_COMMENT out of every
# default aggregate), so it must never be counted as blocking.
X2 = "https://twitter.com/founderhq/status/2099000000000000001"
for pid, fmt in (("x:t:2085", "TWEET"), ("x:rc:2085", "RETWEET_COMMENT")):
    conn.execute(
        "INSERT INTO posts (post_id, platform, handle, post_format, permalink,"
        " post_key, source) VALUES (?, 'x', 'Founder Prime', ?, ?, ?, 'sprout')",
        (pid, fmt, X2, post_key(X2)),
    )

conn.commit()
conn.close()

from fastapi.testclient import TestClient  # noqa: E402
from web import api  # noqa: E402

client = TestClient(api.app)
res = client.get("/api/diag/post-key-dupes")
check("endpoint responds 200", res.status_code, 200)
body = res.json()

print("readiness gate:")
check("blocked count is reported", body["index_blocked_by"], 1)
check("unique index absent while blocked", body["unique_index_present"], False)
check("air_posts is NOT declared safe", body["safe_to_enable_air_posts"], False)

print()
print("only metric-bearing collisions block:")
keys = [g["post_key"] for g in body["groups"]]
check("the X collision is reported", "x:2299999999999999005" in keys, True)
check("the clickup+sprout pair is NOT reported", post_key(IG_URL) in keys, False)
check("exactly one blocking group", body["group_count"], 1)

print()
print("the reply/retweet exemption:")
check("the two-format X pair is NOT counted as blocking",
      post_key(X2) in [g["post_key"] for g in body["groups"]], False)
check("blocked count still only the genuine collision", body["index_blocked_by"], 1)

print()
print("the discriminator — artefact vs too-strict-constraint:")
g = body["groups"][0]
check("both rows carry the same permalink", g["same_permalink"], True)
check("two distinct handles -> a two-profile report, not a re-ingest",
      g["distinct_handles"],
      ["Founder Prime", "FounderHQ Video Experience"])
check("row detail is returned for inspection", len(g["rows"]), 2)
check("metric-carrying rows counted", g["carries_metrics"], 1)

print()
print("scope=all still surfaces the by-design pair, without calling it blocking:")
all_body = client.get("/api/diag/post-key-dupes?scope=all").json()
all_keys = [g["post_key"] for g in all_body["groups"]]
check("clickup+sprout pair visible under scope=all", post_key(IG_URL) in all_keys, True)
check("blocked count unchanged by scope", all_body["index_blocked_by"], 1)

print()
print("FAILED" if FAILED else "PASS", f"({FAILED} failure(s))" if FAILED else "")
sys.exit(1 if FAILED else 0)

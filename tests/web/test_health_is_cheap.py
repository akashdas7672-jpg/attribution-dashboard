"""A liveness probe must not scan a table that grows.

THE OUTAGE (2026-10-03). /api/health ran `SELECT COUNT(*) FROM post_metrics` —
a FULL SCAN of 7.67M rows — plus a COUNT over posts, on every call. Warm, that
was tolerable. Cold, over a network-attached volume with an empty page cache, it
was slow enough that Railway's healthcheck timed out:

    18:01:25  Starting Healthcheck  Path: /api/health  Retry window: 2m0s
    18:01:45  Uvicorn running on http://0.0.0.0:8080     <- app IS up
    18:01:46  Attempt #2 failed with service unavailable
    18:02:56  1/1 replicas never became healthy!

The app listened for 70+ seconds while every probe failed. FOUR consecutive
deploys died this way and production went down with them.

A probe that gets slower as the database grows is a time bomb: it passes until
the table is big enough, then fails forever. This pins that the default path
issues NO aggregate.

    ./.venv/bin/python tests/web/test_health_is_cheap.py
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

TMP = Path(tempfile.mkdtemp(prefix="health_"))
os.environ["ATTRIBUTION_DB_PATH"] = str(TMP / "t.db")
os.environ["USAGE_DB_PATH"] = str(TMP / "usage.db")
for _v in ("SESSION_SECRET", "GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_SECRET",
           "GOOGLE_REDIRECT_URI", "RAILWAY_ENVIRONMENT"):
    os.environ.pop(_v, None)

from fastapi.testclient import TestClient  # noqa: E402

from db import db  # noqa: E402
from web.api import app  # noqa: E402

FAILED = 0


def check(name, got, want):
    global FAILED
    ok = got == want
    if not ok:
        FAILED += 1
    print(f"  {'ok' if ok else 'FAIL'}: {name}" + ("" if ok else f" — got {got!r}, want {want!r}"))


db.init_db()

# Record every statement the probe issues, so "it does not scan" is measured
# rather than asserted. sqlite3's trace callback sees the real SQL.
seen: list[str] = []
# web.api.db_conn() calls sqlite3.connect DIRECTLY (it needs a read-write handle
# with PRAGMA query_only, not db.get_connection), so the trace has to go on the
# driver itself or it records nothing — which is how the first version of this
# test "passed" the no-aggregate check while observing no SQL at all.
import sqlite3 as _sqlite3  # noqa: E402

_real_connect = _sqlite3.connect


def tracing_connect(*a, **k):
    c = _real_connect(*a, **k)
    c.set_trace_callback(lambda stmt: seen.append(" ".join(stmt.split()).upper()))
    return c


_sqlite3.connect = tracing_connect
client = TestClient(app)

print("the default probe is 200 and issues NO aggregate")
seen.clear()
r = client.get("/api/health")
check("200", r.status_code, 200)
check("ok", r.json()["ok"], True)
aggregates = [s for s in seen if "COUNT(" in s]
check("NO COUNT(*) anywhere in the probe", aggregates, [])
check("...and it did touch the DB (a probe that queries nothing proves nothing)",
      any("SELECT" in s for s in seen), True)
check("the heavy fields are absent by default", "metric_rows" in r.json(), False)

print("the counts are still reachable, explicitly, for a human")
seen.clear()
full = client.get("/api/health?counts=1")
check("200", full.status_code, 200)
check("posts present", "posts" in full.json(), True)
check("metric_rows present", "metric_rows" in full.json(), True)
check("and THAT path does aggregate", any("COUNT(" in s for s in seen), True)

print("it stays open to the platform probe without auth")
check("no session required", client.get("/api/health").status_code, 200)

_sqlite3.connect = _real_connect
print("FAIL" if FAILED else "PASS")
sys.exit(1 if FAILED else 0)

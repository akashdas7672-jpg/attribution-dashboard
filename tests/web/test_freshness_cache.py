"""The most-polled endpoint must not scan a 7.67M-row table to redraw a stamp.

MEASURED 2026-10-03. /api/sync/status was 199 of 201 requests in a 22-minute
window — the dashboard polls it continuously. Inside it:

    status()      1.2ms
    freshness() 316.9ms   <- 99.6% of the request

of which 218ms was ONE query: MAX(captured_at) FROM post_metrics WHERE
source_system='sprout'. post_metrics has 7.67M rows and no index that can serve
that MAX — idx_metrics_src_post_cap leads on (source_system, post_id), so SQLite
walks every post for the source. So the dashboard performed ~199 scans of a
7.67M-row table in 22 minutes to redraw a stamp that moves ONCE A DAY.

The stamps change only when a sync writes, so they are cached and the cache is
dropped when a sync finishes — the one moment they can actually have moved.

    ./.venv/bin/python tests/web/test_freshness_cache.py
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

TMP = Path(tempfile.mkdtemp(prefix="fresh_"))
os.environ["ATTRIBUTION_DB_PATH"] = str(TMP / "t.db")
os.environ["USAGE_DB_PATH"] = str(TMP / "usage.db")

from db import db  # noqa: E402
from web import syncjob  # noqa: E402

FAILED = 0


def check(name, got, want):
    global FAILED
    ok = got == want
    if not ok:
        FAILED += 1
    print(f"  {'ok' if ok else 'FAIL'}: {name}" + ("" if ok else f" — got {got!r}, want {want!r}"))


db.init_db()

calls = {"n": 0}
_real = db.get_connection


def counting_conn(*a, **k):
    calls["n"] += 1
    return _real(*a, **k)


db.get_connection = counting_conn
syncjob.invalidate_freshness()

print("the first call does the work")
syncjob.freshness()
first = calls["n"]
check("it opened the DB", first >= 1, True)

print("every later poll is served from cache — this is the 316ms")
for _ in range(20):
    syncjob.freshness()
check("20 more polls cost ZERO further queries", calls["n"], first)

print("the shape is unchanged — callers see the same keys")
f = syncjob.freshness()
check("keys", sorted(f), ["air", "clickup", "sprout"])

print("a caller can force a recompute")
syncjob.freshness(force=True)
check("force bypasses the cache", calls["n"] > first, True)

print("A SYNC IS THE ONE THING THAT MOVES THESE STAMPS, so it drops the cache")
n_before = calls["n"]
syncjob.freshness()
check("cached again", calls["n"], n_before)
syncjob.invalidate_freshness()
syncjob.freshness()
check("after invalidate it recomputes", calls["n"] > n_before, True)

src = (ROOT / "web/syncjob.py").read_text()
check("run_sync drops it when a sync completes",
      "invalidate_freshness()   # a sync is the only thing" in src, True)

print("the TTL is a backstop, not the mechanism")
check("bounded so a stale stamp self-heals", syncjob.FRESHNESS_TTL_S <= 300, True)

db.get_connection = _real
print("FAIL" if FAILED else "PASS")
sys.exit(1 if FAILED else 0)

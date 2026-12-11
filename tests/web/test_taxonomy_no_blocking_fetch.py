"""A user request must never wait on an A.I.R. fetch.

THE MEASUREMENT THIS COMES FROM (2026-10-01, Railway's own latency over 24h):
p50 was 300ms while p95/p99 reached 14,000-30,000ms. The database was not the
cause -- every hot query timed 0.00-0.13s, including a 7.6M-row table. The cause
was air_taxonomy: TTL_SECS expiry made the NEXT user request synchronously fetch
A.I.R. with a 30s timeout, and with several gunicorn workers each holding its own
_mem cache, every worker stalled a user independently.

So the rule is not "cache it" (it was cached). The rule is that an EXPIRED cache
must be served stale while a refresh happens behind the request.

    ./.venv/bin/python tests/web/test_taxonomy_no_blocking_fetch.py
"""
from __future__ import annotations

import os
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

TMP = Path(tempfile.mkdtemp(prefix="tax_swr_"))
os.environ["AIR_TAXONOMY_CACHE_PATH"] = str(TMP / "tax.json")

from web import air_taxonomy as T  # noqa: E402

FAILED = 0


def check(name, got, want):
    global FAILED
    ok = got == want
    if not ok:
        FAILED += 1
    print(f"  {'ok' if ok else 'FAIL'}: {name}" + ("" if ok else f" — got {got!r}, want {want!r}"))


ROWS = [{"name": "FounderHQ", "portfolio": "FounderHQ", "slug": "founderhq"}]
calls = {"n": 0}
SLOW = 2.0


def slow_fetch():
    """Stands in for A.I.R. behind Cloudflare Access on a bad day."""
    calls["n"] += 1
    time.sleep(SLOW)
    return list(ROWS), []


T.fetch_brands = slow_fetch

print("a COLD cache still fetches (there is nothing honest to serve)")
t0 = time.time()
first = T.brands()
cold = time.time() - t0
check("cold read came from A.I.R.", first["source"], "air")
check("...and it did block, as it must", cold >= SLOW, True)

print("a FRESH cache is served from memory")
r = T.brands()
check("source is cache", r["source"], "cache")
check("no extra fetch", calls["n"], 1)

print("an EXPIRED cache is served STALE, not waited on — the p95 fix")
with T._lock:
    T._mem["fetched_at"] = time.time() - (T.TTL_SECS + 60)
t0 = time.time()
r = T.brands()
elapsed = time.time() - t0
check("the caller still gets the brands", r["brands"], ROWS)
check("labelled stale, so the source stays honest", r["source"], "stale")
check("IT DID NOT BLOCK on the 2s upstream", elapsed < 0.5, True)

print("the refresh happens behind the request, and only one at a time")
with T._lock:
    T._mem["fetched_at"] = time.time() - (T.TTL_SECS + 60)
for _ in range(5):
    T.brands()
time.sleep(SLOW + 1.0)
check("5 stale reads did NOT start 5 fetches", calls["n"] <= 3, True)
check("and the cache did refresh in the background", T.brands()["source"], "cache")

print("FAIL" if FAILED else "PASS")
sys.exit(1 if FAILED else 0)

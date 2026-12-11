"""Tests for web/scheduler.py — the hosted daily Sprout-snapshot trigger.

Pure logic (is_due) + the hosted-only start gate + one live _tick that drives the
real single-flight sync via a stubbed source runner. No threads left running, no
network. Run: ./.venv/bin/python tests/web/test_scheduler.py
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

os.environ["ATTRIBUTION_DB_PATH"] = str(Path(tempfile.mkdtemp(prefix="sched_")) / "t.db")
os.environ["SYNC_STATE_PATH"] = str(Path(tempfile.mkdtemp(prefix="sched_state_")) / "s.json")
for v in ("RAILWAY_ENVIRONMENT", "SPROUT_SCHEDULE_DISABLED"):
    os.environ.pop(v, None)

from web import scheduler  # noqa: E402
from web import syncjob    # noqa: E402

FAILURES = []


def check(name, got, want):
    if got != want:
        FAILURES.append(f"{name}: got {got!r}, want {want!r}")


# ---- is_due: staleness logic --------------------------------------------------
TODAY = "2026-07-10"
check("never captured -> due", scheduler.is_due(None, TODAY), True)
check("captured today -> not due", scheduler.is_due("2026-07-10T00:00:00+00:00", TODAY), False)
check("captured yesterday -> due", scheduler.is_due("2026-07-09T00:00:00+00:00", TODAY), True)
check("captured 5 days ago -> due", scheduler.is_due("2026-07-05T00:00:00+00:00", TODAY), True)
check("date-only stamp today -> not due", scheduler.is_due("2026-07-10", TODAY), False)

# ---- start gate: hosted-only --------------------------------------------------
os.environ.pop("RAILWAY_ENVIRONMENT", None)
check("no RAILWAY_ENVIRONMENT -> does not start", scheduler.maybe_start(), False)

os.environ["RAILWAY_ENVIRONMENT"] = "production"
os.environ["SPROUT_SCHEDULE_DISABLED"] = "1"
check("kill switch -> does not start", scheduler.maybe_start(), False)
os.environ.pop("SPROUT_SCHEDULE_DISABLED", None)

# (We do NOT call maybe_start() to completion here — it would spawn a real daemon
# loop. The start gate is what matters; _tick below covers the trigger behaviour.)

# ---- _tick: drives the real single-flight sync when today's snapshot is missing
# Patch EVERY source in the scheduler's tuple (not just "sprout") so a widened SOURCES
# can never make a unit test hit the real network ingests. run_sync stays real.
_ran = {s: 0 for s in scheduler.SOURCES}


def _fake_runner(source):
    def _run():
        _ran[source] += 1  # stand in for the network ingest
    return _run


for _s in scheduler.SOURCES:
    syncjob.RUNNERS[_s] = _fake_runner(_s)
syncjob._state = {"state": "idle"}        # clear any cooldown from a prior test import

import time as _time  # noqa: E402


def _wait_idle(timeout=5.0):
    """request_sync runs the job on a daemon thread — wait for it to finish before
    asserting, so the check is deterministic under any machine load."""
    end = _time.time() + timeout
    while _time.time() < end:
        if syncjob.status().get("state") in ("done", "failed", "cooldown"):
            return
        _time.sleep(0.02)


# freshness reports no sprout snapshot yet -> _tick must trigger a sync
_orig_fresh = syncjob.freshness
syncjob.freshness = lambda: {"sprout": None}
try:
    scheduler._tick()
    _wait_idle()
finally:
    syncjob.freshness = _orig_fresh
check("due tick ran the sprout source exactly once", _ran["sprout"], 1)
check("due tick ran every scheduled source once",
      {s: n for s, n in _ran.items()}, {s: 1 for s in scheduler.SOURCES})
check("sync recorded done", syncjob.status().get("state") in ("done", "cooldown"), True)

# now freshness reports today's snapshot -> _tick must NOT trigger again
import datetime as _dt  # noqa: E402
_today = _dt.datetime.now(_dt.timezone.utc).date().isoformat()
syncjob._state = {"state": "idle"}  # bypass the post-run cooldown for a clean 'not due' check
syncjob.freshness = lambda: {"sprout": f"{_today}T00:00:00+00:00"}
try:
    scheduler._tick()
finally:
    syncjob.freshness = _orig_fresh
check("not-due tick did not run the source again", _ran["sprout"], 1)

# a tick must never raise even if freshness explodes
syncjob.freshness = lambda: (_ for _ in ()).throw(RuntimeError("boom"))
try:
    scheduler._tick()  # should swallow
    _raised = False
except Exception:
    _raised = True
finally:
    syncjob.freshness = _orig_fresh
check("tick swallows internal errors", _raised, False)

if FAILURES:
    print(f"FAIL ({len(FAILURES)}):")
    for f in FAILURES:
        print("  -", f)
    sys.exit(1)
print("OK — is_due staleness, hosted-only start gate, live single-flight trigger, error safety")

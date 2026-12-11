"""A phase that did nothing must not read as a phase that worked.

THE DEFECT. web/syncjob recorded {"ok": true, "seconds": n} into a file it
overwrote each run. No history, and — the part that mattered — no record of
WORK. Every silent failure found on 2026-10-01 reported ok: True:

  * Drive-link resolution skipped on the hosted path for months
  * the matcher's visual signal never firing (Drive unconfigured, five weeks)
  * Kliper reading a Sprout fallback instead of A.I.R.

So EMPTY — succeeded, expected work, did zero — is a failure state, and the
registry that decides which phases owe work is itself pinned here: a new phase
must not be able to appear without declaring what it owes, which is exactly how
drive-link resolution went unexamined.

    ./.venv/bin/python tests/web/test_job_health.py
"""
from __future__ import annotations

import os
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

TMP = Path(tempfile.mkdtemp(prefix="jobhealth_"))
os.environ["ATTRIBUTION_DB_PATH"] = str(TMP / "t.db")
os.environ["USAGE_DB_PATH"] = str(TMP / "usage.db")

from db import db  # noqa: E402
from web import job_health as JH  # noqa: E402
from web import syncjob  # noqa: E402

FAILED = 0
NOW = datetime(2026, 10, 1, 12, 0, tzinfo=timezone.utc)


def check(name, got, want):
    global FAILED
    ok = got == want
    if not ok:
        FAILED += 1
    print(f"  {'ok' if ok else 'FAIL'}: {name}" + ("" if ok else f" — got {got!r}, want {want!r}"))


db.init_db()
c = db.get_connection()


def run_row(job, ok=True, units=None, hours_ago=1.0, error=None):
    t = (NOW - timedelta(hours=hours_ago)).isoformat()
    c.execute("INSERT INTO job_runs(job, started_at, finished_at, ok, units, seconds, error) "
              "VALUES (?,?,?,?,?,?,?)", (job, t, t, 1 if ok else 0, units, 1.0, error))
    c.commit()


def verdict(job):
    return JH.report(c, now=NOW, jobs=[job])["jobs"][0]["verdict"]


print("THE SILENT NO-OP: succeeded, expected work, did zero")
run_row("air_replica", ok=True, units=0, hours_ago=1)
check("air_replica expects work", JH.EXPECTATIONS["air_replica"]["expects_work"], True)
check("zero units is EMPTY, not OK", verdict("air_replica"), "EMPTY")

print("...and real work is OK")
run_row("air_replica", ok=True, units=4120, hours_ago=0.5)
check("units > 0 is OK", verdict("air_replica"), "OK")

print("a phase that legitimately no-ops is NOT punished for zero")
run_row("publer", ok=True, units=0, hours_ago=1)
check("publer does not expect work", JH.EXPECTATIONS["publer"]["expects_work"], False)
check("so zero is OK", verdict("publer"), "OK")

print("a raise is FAILED, and an old success is STALE")
run_row("sprout", ok=False, units=None, hours_ago=0.5, error="RuntimeError: boom")
check("failure", verdict("sprout"), "FAILED")
run_row("plays", ok=True, units=9, hours_ago=200)
check("past its SLA", verdict("plays"), "STALE")

print("never-seen is UNKNOWN, not a quiet pass")
check("no rows at all", verdict("trend_corpus"), "UNKNOWN")

print("AN EXIT CODE IS NOT A UNIT COUNT")
# clickup.run() and sprout.run() return 0 on success. Wiring that in as `units`
# would make every SUCCESSFUL run look like zero work and fire a permanent false
# EMPTY — the exact bug this module exists to catch, manufactured by its own
# instrumentation. Both now fill a caller-supplied stats_out dict instead, and
# the phase returns the real count, so they may expect work.
import inspect  # noqa: E402

from ingest import clickup as _ck  # noqa: E402
from ingest import sprout as _sp  # noqa: E402

check("clickup.run takes stats_out", "stats_out" in inspect.signature(_ck.run).parameters, True)
check("sprout.run takes stats_out", "stats_out" in inspect.signature(_sp.run).parameters, True)
_src = Path(ROOT / "web/syncjob.py").read_text()
check("the clickup phase returns tickets_seen, not rc",
      'return int(st.get("tickets_seen") or 0)' in _src, True)
check("the sprout phase returns posts_seen, not rc",
      'return int(st.get("posts_seen") or 0)' in _src, True)
check("so clickup may now expect work", JH.EXPECTATIONS["clickup"]["expects_work"], True)

# And the verdict actually fires on it.
run_row("clickup", ok=True, units=0, hours_ago=1)
check("zero tickets seen is EMPTY — ClickUp is our OWN upstream, zero is broken",
      verdict("clickup"), "EMPTY")
run_row("clickup", ok=True, units=812, hours_ago=0.5)
check("real work is OK", verdict("clickup"), "OK")

# A phase that is NOT instrumented still reports NULL and must not read as EMPTY.
run_row("trend_mirror", ok=True, units=None, hours_ago=1)
check("NULL units is OK, not a fake zero", verdict("trend_mirror"), "OK")

print("the registry and the runners cannot drift apart")
reg, runners = set(JH.EXPECTATIONS), set(syncjob.RUNNERS)
check("every expected job is a real phase", sorted(reg - runners), [])
check("every phase declares what it owes", sorted(runners - reg), [])

print("a phase that expects work MUST be instrumented to report it")
# Otherwise EMPTY can never fire for it and the declaration is decorative.
uninstrumented = [j for j, spec in JH.EXPECTATIONS.items()
                  if spec.get("expects_work") and "not instrumented" in (spec.get("why") or "")]
check("no phase expects work it cannot measure", uninstrumented, [])

print("overall colour")
check("a FAILED anywhere makes it red", JH.report(c, now=NOW)["overall"], "red")

print("FAIL" if FAILED else "PASS")
sys.exit(1 if FAILED else 0)

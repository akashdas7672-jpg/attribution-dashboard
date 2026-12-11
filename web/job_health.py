"""Did the job accomplish anything, or did it merely not crash?

THE DEFECT THIS CLOSES. web/syncjob recorded `{"ok": True, "seconds": n}` and
nothing else, so a phase that did NOTHING was indistinguishable from one that
worked. Every silent failure found on 2026-10-01 was that one defect:

  * Drive-link resolution was skipped on the hosted path for months  -> ok: True
  * the matcher's visual signal never fired (Drive unconfigured, 5 wk) -> ok: True
  * Kliper read Sprout behind a silent fallback instead of A.I.R.      -> ok: True

A job that does nothing looks exactly like a job that works. So success is no
longer a boolean: a phase reports UNITS OF WORK, and a phase that is supposed to
do work and reports zero is EMPTY, which is a failure state.

The taxonomy is A.I.R.'s cron_health, ported rather than reinvented (the standing
rule: a capability proven on one sibling ports, with a parity check):

  FAILED   the run raised
  STALE    no successful run inside sla_hours (or never ran and is overdue)
  EMPTY    succeeded, expects work, and did ZERO  <- the silent no-op
  OK       succeeded inside SLA, having done work (or not expected to)
  UNKNOWN  never seen in the ledger

Deliberately NOT a monitoring stack: one table, one registry beside SOURCES, one
verdict function, one read-only endpoint. The ledger is the only new state, and
it is append-only history of what syncjob already computed.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Optional

# WHAT EACH PHASE OWES. `expects_work` is the load-bearing field: it is the
# difference between "nothing to do" and "silently did nothing". A phase that
# legitimately no-ops (no credentials, nothing due) sets it False and says why.
#
# CI asserts every name here exists in syncjob.RUNNERS and vice versa, so a new
# phase cannot be added without declaring what it owes -- the gap that let
# drive-link resolution go unexamined for months.
EXPECTATIONS: dict[str, dict] = {
    # Instrumented 2026-10-03 via clickup.run(stats_out=...) — the exit code is
    # still the return value, and the COUNT travels separately. ClickUp is
    # Pulse's own upstream, so zero tickets seen is broken, not quiet.
    "clickup":          {"expects_work": True,  "sla_hours": 36},
    "title_parse":      {"expects_work": False, "sla_hours": 36, "why": "pure re-derivation; zero is normal when no titles changed"},
    "attribute":        {"expects_work": False, "sla_hours": 36, "why": "local pass; zero is normal"},
    "air_taxonomy":     {"expects_work": False, "sla_hours": 36, "why": "cache refresh; zero is normal inside TTL"},
    "sprout":           {"expects_work": True,  "sla_hours": 36},
    "sprout_profiles":  {"expects_work": False, "sla_hours": 48},
    "air_posts":        {"expects_work": False, "sla_hours": 36, "why": "declines anything already held; zero is the steady state"},
    # Instrumented: air_posts_read is what the replica actually consumed, and is
    # zero only if it genuinely saw nothing. This is the one phase where EMPTY is
    # a real alarm today.
    "air_replica":      {"expects_work": True,  "sla_hours": 36},
    "rekey_to_air":     {"expects_work": False, "sla_hours": 36},
    "air_durations":    {"expects_work": False, "sla_hours": 48},
    "drive_links":      {"expects_work": False, "sla_hours": 36, "why": "zero once the backlog is drained; EMPTY would be a false alarm. Coverage is watched by the canary instead."},
    "drive_durations":  {"expects_work": False, "sla_hours": 48},
    "graph_weekly":     {"expects_work": False, "sla_hours": 192},
    "air_insights":     {"expects_work": False, "sla_hours": 48},
    "publer":           {"expects_work": False, "sla_hours": 48, "why": "clean no-op without PUBLER_API_TOKEN"},
    "auto_credit":      {"expects_work": False, "sla_hours": 48},
    "trend_mirror":     {"expects_work": False, "sla_hours": 48},
    "transcript_sweep": {"expects_work": False, "sla_hours": 48},
    "trend_corpus":     {"expects_work": False, "sla_hours": 48},
    "plays":            {"expects_work": False, "sla_hours": 48},
    "title_orphans":    {"expects_work": False, "sla_hours": 36},
    "suggest_links":    {"expects_work": False, "sla_hours": 36, "why": "the freshness gate legitimately skips everything on a quiet night"},
}

VERDICTS = ("OK", "EMPTY", "STALE", "FAILED", "UNKNOWN")


def _parse(ts: Optional[str]) -> Optional[datetime]:
    if not ts:
        return None
    try:
        d = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
        return d if d.tzinfo else d.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def verdict_for(job: str, last_ok, last_run, now: datetime) -> dict:
    """One job's verdict. `last_ok` is its most recent SUCCESSFUL run row,
    `last_run` its most recent row of any kind."""
    spec = EXPECTATIONS.get(job, {"expects_work": False, "sla_hours": 48})
    sla = int(spec.get("sla_hours") or 48)
    out = {"job": job, "expects_work": bool(spec.get("expects_work")),
           "sla_hours": sla, "units": None, "last_ok_at": None, "error": None}

    if last_run is None:
        return {**out, "verdict": "UNKNOWN",
                "detail": "never recorded a run on this deployment"}

    out["units"] = last_run["units"]
    if not last_run["ok"]:
        return {**out, "verdict": "FAILED", "error": last_run["error"],
                "detail": f"last run raised: {last_run['error']}"}

    ok_at = _parse(last_ok["finished_at"]) if last_ok is not None else None
    out["last_ok_at"] = last_ok["finished_at"] if last_ok is not None else None
    if ok_at is None:
        return {**out, "verdict": "STALE", "detail": "no successful run recorded"}
    age_h = (now - ok_at).total_seconds() / 3600.0
    if age_h > sla:
        return {**out, "verdict": "STALE",
                "detail": f"last success {age_h:.0f}h ago, SLA {sla}h"}

    units = last_ok["units"]
    if spec.get("expects_work") and (units is not None) and units == 0:
        return {**out, "verdict": "EMPTY", "units": units,
                "detail": "succeeded but did zero work, and this job should always do some"}
    return {**out, "verdict": "OK", "units": units,
            "detail": f"success {age_h:.0f}h ago" + (f", {units} units" if units is not None else "")}


def report(conn, now: Optional[datetime] = None, jobs=None) -> dict:
    """Verdicts for every expected job, plus one overall colour."""
    now = now or datetime.now(timezone.utc)
    names = list(jobs or EXPECTATIONS)
    rows = []
    for job in names:
        last_run = conn.execute(
            "SELECT ok, units, error, finished_at FROM job_runs WHERE job = ? "
            "ORDER BY finished_at DESC LIMIT 1", (job,)).fetchone()
        last_ok = conn.execute(
            "SELECT ok, units, error, finished_at FROM job_runs WHERE job = ? AND ok = 1 "
            "ORDER BY finished_at DESC LIMIT 1", (job,)).fetchone()
        rows.append(verdict_for(job, last_ok, last_run, now))

    bad = [r for r in rows if r["verdict"] in ("FAILED", "STALE")]
    warn = [r for r in rows if r["verdict"] in ("EMPTY", "UNKNOWN")]
    return {
        "generated_at": now.isoformat(),
        "overall": "red" if bad else ("warn" if warn else "ok"),
        "counts": {v: sum(1 for r in rows if r["verdict"] == v) for v in VERDICTS},
        "jobs": sorted(rows, key=lambda r: (VERDICTS.index(r["verdict"]), r["job"]), reverse=True),
    }

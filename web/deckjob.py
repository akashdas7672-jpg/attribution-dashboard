"""Weekly Deck — async generation jobs (the Cloudflare-524 fix).

The synchronous POST /api/deck/generate was doing ~100 serial Drive/Slides round-trips
(clone + re-host + replaceImage across ~25 images) and crossing Cloudflare's ~100s edge
timeout on cold-cache weeks — the edge returned a 524 while the origin was still working.

This kicks the network-heavy Slides build onto a daemon thread and hands the caller a
`job_id` immediately; GET /api/deck/generate/status?job_id polls until done|failed. That is
the SAME pattern the on-demand sync button already uses (web/syncjob.py + /api/sync/status),
so the edge timeout can never cut a long build again.

Why in-memory (no JSON checkpoint, unlike syncjob): the hosted service runs a SINGLE uvicorn
worker (scripts/railway-entrypoint.sh, no --workers), so one process serves the POST and
every poll — the registry is consistent. Deck jobs are ephemeral and short-lived, so a
process restart mid-build simply makes the poll 404 (the UI degrades to "interrupted, try
again") rather than haunting a checkpoint. Finished jobs are pruned by TTL + a hard cap so
the registry can't grow unbounded.

Assembly (the local-SQLite read) stays SYNCHRONOUS in the endpoint — it is sub-second and
its clean 503 on a bad week is worth keeping, and it avoids handing a SQLite connection
across threads. Only the network build (`build` here) runs on the thread.
"""
from __future__ import annotations

import sys
import threading
import time
import traceback
import uuid
from datetime import datetime, timezone
from typing import Callable, Optional

# Keep a finished job around this long so a slow/late poll still sees its result, then prune.
DONE_TTL_S = 1800        # 30 min
# Ceiling on retained FINISHED (done/failed) jobs, so the result cache can't grow without bound.
# Running jobs are deliberately never evicted (see _prune_locked) — each maps to a live build a
# user is polling, and they're already bounded by real concurrency (one uvicorn worker + a build
# that finishes in ~1-2 min, so only a handful are ever in flight at once).
MAX_JOBS = 64

_lock = threading.Lock()
_jobs: dict[str, dict] = {}


def _now() -> float:
    return time.time()


def _iso(ts: Optional[float] = None) -> str:
    return datetime.fromtimestamp(ts if ts is not None else _now(),
                                  tz=timezone.utc).isoformat(timespec="seconds")


def _public(job: dict) -> dict:
    """The poll-facing view of a job — drop the private bookkeeping keys (prefixed '_')."""
    return {k: v for k, v in job.items() if not k.startswith("_")}


def _prune_locked() -> None:
    """Drop finished jobs past the TTL; if still over the cap, drop the oldest finished ones.
    Running jobs are NEVER pruned — evicting one would orphan a live build whose user is still
    polling (the build keeps running on its thread but the poll would 404 mid-flight). So the cap
    bounds the FINISHED-job cache, not in-flight builds (which real concurrency bounds). Caller
    holds `_lock`."""
    now = _now()
    for jid in [jid for jid, j in _jobs.items()
                if j.get("state") in ("done", "failed")
                and now - j.get("_finished_mono", now) > DONE_TTL_S]:
        _jobs.pop(jid, None)
    if len(_jobs) > MAX_JOBS:
        finished = sorted(((jid, j) for jid, j in _jobs.items()
                           if j.get("state") in ("done", "failed")),
                          key=lambda kv: kv[1].get("_finished_mono", 0.0))
        while len(_jobs) > MAX_JOBS and finished:
            _jobs.pop(finished.pop(0)[0], None)


def start(build: Callable[[], dict], *, platform: Optional[str], week: str,
          started_by: str = "unknown") -> dict:
    """Register a running job and spawn `build` on a daemon thread. `build()` must return the
    final generate-response dict on success or raise on failure (its result/error are recorded
    for the poll). Returns the running-state snapshot immediately (job_id + state:'running')."""
    job_id = uuid.uuid4().hex[:16]
    started = _now()
    job = {"job_id": job_id, "state": "running", "platform": platform, "week": week,
           "started_by": started_by, "started_at": _iso(started), "_started_mono": started}
    with _lock:
        _jobs[job_id] = job
        _prune_locked()   # AFTER insert, so the post-insert count honors the cap (never the new
        snapshot = _public(dict(job))   # running job — prune only evicts FINISHED ones)

    def _run() -> None:
        try:
            result = build()
            _finish(job_id, state="done", started=started, result=result)
        except Exception as exc:  # noqa: BLE001 — a job must REPORT failure, never crash the thread
            print(f"[deckjob] build {job_id} failed:\n{traceback.format_exc()}", file=sys.stderr)
            _finish(job_id, state="failed", started=started,
                    error=f"{type(exc).__name__}: {exc}")

    threading.Thread(target=_run, name=f"deck-gen-{job_id}", daemon=True).start()
    return snapshot


def _finish(job_id: str, *, state: str, started: float,
            result: Optional[dict] = None, error: Optional[str] = None) -> None:
    """Record a terminal outcome on the job (if it still exists — a redeploy/prune may have
    dropped it). Never resurrects a pruned job."""
    with _lock:
        job = _jobs.get(job_id)
        if job is None:
            return
        job["state"] = state
        job["finished_at"] = _iso()
        job["_finished_mono"] = _now()
        job["elapsed_s"] = round(_now() - started, 1)
        if result is not None:
            job["result"] = result
        if error is not None:
            job["error"] = error


def status(job_id: str) -> Optional[dict]:
    """The poll-facing job state, or None if unknown (wrong id / pruned / interrupted by a
    process restart). Adds a live `elapsed_s` while the job is still running."""
    with _lock:
        job = _jobs.get(job_id)
        if job is None:
            return None
        out = _public(dict(job))
        started_mono = job.get("_started_mono")
    if out.get("state") == "running" and started_mono is not None:
        out["elapsed_s"] = round(_now() - started_mono, 1)
    return out


def _reset_for_tests() -> None:
    """Clear the registry between tests (no production caller)."""
    with _lock:
        _jobs.clear()

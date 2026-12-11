"""Hosted weekly transcript-sweep scheduler — the trend-cron pattern, weekly.

Mirrors web/trend_scheduler.py: a thread that checks a STALENESS condition on a
fixed interval and, when due, triggers the existing single-flight sync job for
the transcript chain. "Due" is ingest/transcript_sweep.is_due(): the most
recent expected Monday drop (EXPECTED_BY_UTC) is not yet reflected in
coverage_through. Staleness-based, so a container restart, a slow boot, a
missed tick, or a LATE drop self-heals on the next check; once coverage
reaches the expected date, further ticks are no-ops until next Monday.

The trigger requests sources ("transcript_sweep", "trend_corpus", "plays") —
a landed shard moves the index fingerprint, then the matcher and plays run
behind their own flags in the SAME sync, so the re-cascade is automatic
(decision 2026-07-17). request_sync is single-flight: a manual "Sync now"
joins/blocks the tick, same acceptance as the other schedulers.

HOSTED ONLY: starts only when RAILWAY_ENVIRONMENT is set — a laptop dev server
never auto-pulls Drive. Kill switch: TRANSCRIPT_SWEEP_DISABLED=1.
"""
from __future__ import annotations

import os
import sys
import threading
import time

from web import scheduler_boot as _boot

SOURCES = ("transcript_sweep", "trend_corpus", "plays")
CHECK_INTERVAL_S = int(os.environ.get("TRANSCRIPT_SWEEP_INTERVAL_S", "1800"))  # 30 min

_started = False
_start_lock = threading.Lock()


def _tick() -> None:
    """One check: trigger the transcript chain if a drop is due. Never
    raises — a scheduler tick must not be able to take down the web app."""
    try:
        from ingest import drive_folder, transcript_sweep  # noqa: PLC0415
        from web import syncjob  # noqa: PLC0415

        if not drive_folder.configured():
            return  # no pipeline identity minted yet — quietly wait for the vars
        if not transcript_sweep.is_due():
            return
        state = syncjob.request_sync(SOURCES, triggered_by="transcript-cron")
        print(f"[transcript-scheduler] weekly drop due -> sync {state.get('state')}",
              file=sys.stderr)
    except Exception as exc:  # noqa: BLE001
        print(f"[transcript-scheduler] tick failed: {exc!r}", file=sys.stderr)


def _loop() -> None:
    # ONE boot delay for every scheduler (web/scheduler_boot). Each of these
    # used to hand-roll its own, all of them inside Railway's healthcheck
    # window — a sync starting there failed three deploys on 2026-10-03.
    _boot.wait_for_boot(CHECK_INTERVAL_S)
    while True:
        _tick()
        time.sleep(CHECK_INTERVAL_S)


def maybe_start() -> bool:
    """Start the weekly transcript-sweep thread on the hosted container only.
    Idempotent (once per process). Returns whether it started this call."""
    global _started
    if os.environ.get("TRANSCRIPT_SWEEP_DISABLED"):
        print("[transcript-scheduler] disabled by TRANSCRIPT_SWEEP_DISABLED — "
              "not started.", file=sys.stderr)
        return False
    if not os.environ.get("RAILWAY_ENVIRONMENT"):
        return False  # laptop / dev / tests never auto-pull
    with _start_lock:
        if _started:
            return False
        _started = True
    threading.Thread(target=_loop, daemon=True, name="transcript-scheduler").start()
    from ingest.transcript_sweep import EXPECTED_BY_UTC  # noqa: PLC0415

    print(f"[transcript-scheduler] weekly transcript-sweep scheduler started "
          f"(drop expected Mondays by {EXPECTED_BY_UTC[0]:02d}:"
          f"{EXPECTED_BY_UTC[1]:02d} UTC, check every {CHECK_INTERVAL_S}s, hosted).",
          file=sys.stderr)
    return True

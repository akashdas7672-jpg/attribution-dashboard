"""Hosted daily trend-pull scheduler — the Slice B cron, on the Sprout pattern.

Mirrors web/scheduler.py (the Sprout snapshot daemon): a thread that checks a
STALENESS condition on a fixed interval and, when due, triggers the existing
single-flight sync job for the trend chain — never a Claude session, never a
local machine. "Due" is ingest/trend_pull.is_due(): today's report missing
past the daily pull time (PULL_AT_UTC, 13:45 — the RE writes ~13:07–13:28,
observed a day late once), a multi-day catch-up, or a recent interior gap
(a late upstream backfill) — the conditions live in is_due's docstring, not
here. Staleness-based, so
a container restart, a slow boot, a missed tick, or a LATE upstream write
self-heals on the next check instead of skipping the day; once today's report
lands, further ticks are no-ops.

The trigger requests sources ("trend_mirror", "trend_corpus", "plays") — the
pull lands mirror rows + adapter output, then the matcher and plays composer
run behind their own flags, so one pull feeds the whole chain in order.
request_sync is single-flight: if a manual "Sync now" is running, the tick
joins it (same known interaction as the Sprout scheduler, same acceptance).

HOSTED ONLY: starts only when RAILWAY_ENVIRONMENT is set — a laptop dev server
never auto-pulls Drive. Kill switch: TREND_PULL_DISABLED=1.
"""
from __future__ import annotations

import os
import sys
import threading
import time

from web import scheduler_boot as _boot

SOURCES = ("trend_mirror", "trend_corpus", "plays")
CHECK_INTERVAL_S = int(os.environ.get("TREND_PULL_INTERVAL_S", "1800"))  # 30 min

_started = False
_start_lock = threading.Lock()


def _tick() -> None:
    """One check: trigger the trend chain if today's report is due. Never
    raises — a scheduler tick must not be able to take down the web app."""
    try:
        from ingest import drive_folder, trend_pull  # noqa: PLC0415 — thread-time only
        from web import syncjob  # noqa: PLC0415

        if not drive_folder.configured():
            return  # no pipeline identity minted yet — quietly wait for the vars
        if not trend_pull.is_due():
            return
        state = syncjob.request_sync(SOURCES, triggered_by="trend-cron")
        print(f"[trend-scheduler] today's report due -> sync {state.get('state')}",
              file=sys.stderr)
    except Exception as exc:  # noqa: BLE001
        print(f"[trend-scheduler] tick failed: {exc!r}", file=sys.stderr)


def _loop() -> None:
    # ONE boot delay for every scheduler (web/scheduler_boot). Each of these
    # used to hand-roll its own, all of them inside Railway's healthcheck
    # window — a sync starting there failed three deploys on 2026-10-03.
    _boot.wait_for_boot(CHECK_INTERVAL_S)
    while True:
        _tick()
        time.sleep(CHECK_INTERVAL_S)


def maybe_start() -> bool:
    """Start the daily trend-pull thread on the hosted container only.
    Idempotent (once per process). Returns whether it started this call."""
    global _started
    if os.environ.get("TREND_PULL_DISABLED"):
        print("[trend-scheduler] disabled by TREND_PULL_DISABLED — not started.",
              file=sys.stderr)
        return False
    if not os.environ.get("RAILWAY_ENVIRONMENT"):
        return False  # laptop / dev / tests never auto-pull
    with _start_lock:
        if _started:
            return False
        _started = True
    threading.Thread(target=_loop, daemon=True, name="trend-scheduler").start()
    from ingest.trend_pull import PULL_AT_UTC  # noqa: PLC0415

    print(f"[trend-scheduler] daily trend-pull scheduler started "
          f"(pull due from {PULL_AT_UTC[0]:02d}:{PULL_AT_UTC[1]:02d} UTC, "
          f"check every {CHECK_INTERVAL_S}s, hosted).", file=sys.stderr)
    return True

"""Daily off-site backup scheduler — the thread that makes ingest/backup_r2 run.

Same shape as web/scheduler.py: a daemon thread, hosted-only, staleness-based
rather than wall-clock, and a tick that can never take the web app down.

STALENESS-BASED IS THE POINT. Each tick asks R2 "is the newest backup older than
INTERVAL_HOURS?" — so a container restart, a slow boot, a failed upload or a
missed tick self-heals on the next check instead of skipping the day. A
wall-clock "run at 04:00" job silently skips whenever the container happens to
be restarting at 04:00, which is precisely when you would most want a backup.

The freshness question is asked of R2 ITSELF, not of a local marker file. A
marker on the volume would claim success for a backup whose object is gone, and
the volume is the thing we are protecting against losing.

HOSTED ONLY: starts only when RAILWAY_ENVIRONMENT is set, so a laptop dev server
never uploads. Kill switch: BACKUP_DISABLED=1 (shared with ingest/backup_r2, so
one variable stops both the thread and any manual run).
"""
from __future__ import annotations

import os
import sys
import threading
import time

from web import scheduler_boot as _boot
from typing import Optional

INTERVAL_HOURS = float(os.environ.get("BACKUP_INTERVAL_HOURS", "24"))
CHECK_INTERVAL_S = int(os.environ.get("BACKUP_CHECK_INTERVAL_S", "3600"))  # 1 hour

_started = False
_start_lock = threading.Lock()


def is_due(age_hours: Optional[float], interval_hours: float = INTERVAL_HOURS) -> bool:
    """True when there is no backup at all, or the newest is older than the
    interval. Pure, so the schedule decision is unit-testable without a thread,
    a clock, or a network."""
    return age_hours is None or age_hours >= interval_hours


def _tick() -> None:
    """One check. Never raises — a scheduler tick must not be able to take down
    the web app, and a backup failure must be LOUD in the log rather than fatal."""
    try:
        from ingest import backup_r2  # noqa: PLC0415 — heavy path, thread-time only

        if backup_r2.disabled():
            return
        if not backup_r2.configured():
            # Said once per tick on purpose. An unconfigured backup is the exact
            # failure this whole module exists to prevent, so it does not get to
            # be quiet about it.
            print(f"[backup-scheduler] NOT CONFIGURED — missing "
                  f"{backup_r2.missing_config()}; no backup is being taken.",
                  file=sys.stderr)
            return
        st = backup_r2.status()
        if st.get("error"):
            print(f"[backup-scheduler] cannot read R2: {st['error']}", file=sys.stderr)
            return
        if not is_due(st.get("age_hours")):
            return
        age = st.get("age_hours")
        print(f"[backup-scheduler] backup due (newest="
              f"{'never' if age is None else f'{age}h old'}) -> running",
              file=sys.stderr)
        res = backup_r2.run()
        print(f"[backup-scheduler] done: verified={res.get('verified')} "
              f"key={res.get('key')}", file=sys.stderr)
    except Exception as exc:  # noqa: BLE001
        print(f"[backup-scheduler] tick failed: {exc!r}", file=sys.stderr)


def _loop() -> None:
    # ONE boot delay for every scheduler (web/scheduler_boot). Each of these
    # used to hand-roll its own, all of them inside Railway's healthcheck
    # window — a sync starting there failed three deploys on 2026-10-03.
    _boot.wait_for_boot(CHECK_INTERVAL_S)
    while True:
        _tick()
        time.sleep(CHECK_INTERVAL_S)


def maybe_start() -> bool:
    """Start the daily backup thread on the hosted container only. Idempotent."""
    global _started
    if os.environ.get("BACKUP_DISABLED"):
        print("[backup-scheduler] disabled by BACKUP_DISABLED — not started.", file=sys.stderr)
        return False
    if not os.environ.get("RAILWAY_ENVIRONMENT"):
        return False  # laptop / dev / tests never upload
    with _start_lock:
        if _started:
            return False
        _started = True
    threading.Thread(target=_loop, daemon=True, name="backup-scheduler").start()
    print(f"[backup-scheduler] off-site backup scheduler started "
          f"(every {INTERVAL_HOURS}h, check every {CHECK_INTERVAL_S}s, hosted).",
          file=sys.stderr)
    return True

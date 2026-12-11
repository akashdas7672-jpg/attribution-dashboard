"""One boot delay for every in-process scheduler.

🔴 WHY THIS EXISTS. Four schedulers each hand-rolled their own "let things settle
after boot" sleep — 60s (sprout), 90s (trend), 120s (backup), 120s (transcript).
Every one of them was INSIDE Railway's healthcheck window, so a scheduler that
decided work was due would start a full sync while the deployment was still
being health-checked. Three consecutive deploys failed that way on 2026-10-03,
each with the same signature:

    17:44:29  Application startup complete / Uvicorn running
    17:46:00  [trend-scheduler] today's report due -> sync running
    17:46:00  INFO:     Shutting down          <- failureStage: HEALTHCHECK

90 seconds, to the second, matching trend_scheduler's delay. The deploys that
succeeded were simply the ones where nothing happened to be due.

A deploy must become healthy BEFORE the process takes on background work. The
delay is therefore one shared value, past any healthcheck window, and raising it
once raises it everywhere — the four copies could drift under it, and did.
"""
from __future__ import annotations

import os
import time

# Railway's healthcheck window for this service is 120s (railway.json
# healthcheckTimeout). 300s clears it with room for a slow cold start, and still
# leaves every scheduler checking on its normal interval for the rest of the
# process's life — these are daily jobs; five minutes costs nothing.
BOOT_DELAY_S = int(os.environ.get("SCHEDULER_BOOT_DELAY_S") or 300)


def wait_for_boot(check_interval_s: int) -> None:
    """Block until it is safe to start background work.

    Never sleeps longer than the caller's own check interval — a scheduler that
    polls every 60s should not be held for 300s — so this cannot turn a frequent
    checker into a slow one.
    """
    time.sleep(min(BOOT_DELAY_S, max(check_interval_s, 1)))

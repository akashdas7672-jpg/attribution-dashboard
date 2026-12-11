"""Hosted daily Sprout-snapshot scheduler — replaces the Mac launchd.

The Sprout metric snapshot is the time axis every velocity surface reads
(v_post_metrics_velocity, /api/movers, the Overview "what changed" cards). It
used to run from a launchd job on a Mac that is often asleep at 04:00, so
snapshots arrived with multi-day gaps that lower every velocity's resolution
(the Δt math is gap-aware, so a gap doesn't corrupt — it just blurs). This runs
the same ingest on the always-on Railway container instead: a daemon thread
that, once per UTC day, triggers the existing single-flight sync job for the
`sprout` source.

STALENESS-BASED, not wall-clock: each tick asks "does TODAY (UTC) already have a
sprout snapshot?" and triggers only if not — so a container restart, a slow
boot, or a missed tick self-heals on the next check instead of skipping the day.
captured_at is day-anchored to UTC midnight, so at most one snapshot lands per
day no matter how many times the thread checks (the ingest upserts in place).

HOSTED ONLY: the thread starts only when RAILWAY_ENVIRONMENT is set, so a laptop
dev server never auto-pulls Sprout. Kill switch: SPROUT_SCHEDULE_DISABLED=1.

RECONCILIATION (load-bearing): with Sprout now writing on the container, the
manual DB push from the Mac (docs/DEPLOY-RAILWAY.md) MUST pull hosted snapshots
first (scripts/merge_metrics.py) or a wholesale replace destroys the accumulated
daily history — which, unlike write-through mirrors or ClickUp-derived rows,
CANNOT be regenerated (Sprout only returns current lifetime values, not past
days). See the runbook's step 0b.
"""
from __future__ import annotations

import os
import sys
import threading
import time

from web import scheduler_boot as _boot
from datetime import datetime, timezone
from typing import Optional

# The daily tick refreshes every account-basis source the weekly deck reads, not just the
# post snapshot (the W29 incident: with only "sprout" here, profile_metrics refreshed ONLY
# on manual full syncs — the Monday deck summed a 5.5/7-day week as 17.4M "Views" vs the
# settled 26.4M, and the sentinel recount read the same partial table):
#   sprout          — post-level lifetime metrics (the original launchd replacement)
#   sprout_profiles — the DAILY account rows (slide-8/9 Views/Interactions basis; 100-day
#                     idempotent upsert, so yesterday's unsettled tail self-heals each day)
#   graph_weekly    — weekly-unique reach/engaged snapshots (fills Monday decks' slide-8
#                     reach; honest no-op without META_SYSTEM_USER_TOKEN)
# Widen further (e.g. the AIR trajectory feeds) as deliberately as these were added.
#   title_orphans   — the text-tier orphan cascade. Runs LAST so it re-matches
#                     against the posts this same tick just pulled. Making it
#                     part of the daily tick is the whole point: as a manual
#                     script it sat unrun for 72 days while 938 addressable
#                     tickets accumulated behind it.
# air_posts sits between sprout and title_orphans for the same reason it does in
# syncjob.SOURCES: it needs THIS run's Sprout keys to dedup against, and
# title_orphans needs THIS run's A.I.R. candidates to match against. Gated by
# AIR_POSTS_ENABLED — listing it here does not enable it.
# clickup + title_parse + attribute FIRST (operator, 2026-09-24): the ticket ingest ran only on
# manual Sync now and Pulse's tickets were a MONTH stale (freshness 2026-08-24 on 09-24 — a
# refresh added 45 link rows and +42M attributed views). Every pass below depends on fresh tickets.
SOURCES = ("clickup", "title_parse", "attribute", "air_taxonomy",
           "sprout", "sprout_profiles", "air_posts", "air_replica", "air_durations",
           # drive_links recovers content.source_drive_url for in-scope UNLINKED
           # tickets whose Drive link is in ClickUp but was never stored: the
           # hosted ClickUp pass runs with skip_drive_resolve=True, so 220 of 244
           # queue tickets were missing a link they already had (2026-10-01).
           # Must precede drive_durations, which reads that column.
           "drive_links",
           # drive_durations feeds content.drive_duration_secs, which
           # matcher/ticket_adapter sends to A.I.R. as the ticket's DURATION
           # signal. Wired on both ends and scheduled by nothing: measured
           # 2026-09-26, duration was present on 1 of 1,224 unlinked tickets.
           # Not dead code — a corroborating signal never switched on. Bounded
           # per run, gated by DRIVE_DURATIONS_ENABLED.
           "drive_durations",
           "graph_weekly",
           # publer writes post_attribution — the shared-channel splitter read by
           # registry, second_chances, drivers, moment_pairs, auto_credit and the
           # API. Wired on both ends, scheduled by nothing until 2026-09-26. A
           # missing PUBLER_API_TOKEN is a clean no-op, so listing it is safe.
           # ORDER: matches syncjob.SOURCES — tests/web/test_sync_order.py pins
           # that the nightly run cannot order sources differently from a full one.
           "publer",
           "title_orphans",
           # The live-link suggestion pass, LAST: after the cascade has claimed what it
           # can, against this run's candidates. Gated by SUGGEST_LINKS_ENABLED.
           "suggest_links")
CHECK_INTERVAL_S = int(os.environ.get("SPROUT_SCHEDULE_INTERVAL_S", "1800"))  # 30 min

_started = False
_start_lock = threading.Lock()


def _today_utc() -> str:
    return datetime.now(timezone.utc).date().isoformat()


def _snapshot_date(sprout_stamp: Optional[str]) -> Optional[str]:
    """YYYY-MM-DD of the latest sprout captured_at, or None when never captured."""
    return str(sprout_stamp)[:10] if sprout_stamp else None


def is_due(sprout_stamp: Optional[str], today: Optional[str] = None) -> bool:
    """True when TODAY (UTC) has no sprout snapshot yet — the trigger condition.
    Pure, so the schedule decision is unit-testable without a thread or a clock."""
    return _snapshot_date(sprout_stamp) != (today or _today_utc())


def _tick() -> None:
    """One check: trigger a sprout sync if today has no snapshot. Never raises —
    a scheduler tick must not be able to take down the web app."""
    try:
        from web import syncjob  # noqa: PLC0415 — heavy ingest stack, thread-time only

        stamp = syncjob.freshness().get("sprout")
        if not is_due(stamp):
            return
        # request_sync is single-flight + cooldown-aware: if a manual "Sync now"
        # is already running, this joins it rather than double-capturing.
        # Known minor interaction (adversarial-review finding, accepted): the
        # reverse can also happen — an admin "Sync now" (full sources) that lands
        # while THIS sprout-only tick is running joins it and inherits sources=
        # ('sprout',), so their broader refresh is skipped and cooldown blocks a
        # retry for ~10 min. Self-healing (next manual sync or tomorrow's tick),
        # narrow window (a tick is seconds–minutes at ~00:xx UTC), no data loss.
        state = syncjob.request_sync(SOURCES, triggered_by="cron")
        print(f"[scheduler] sprout snapshot due (last={_snapshot_date(stamp) or 'never'}) "
              f"-> sync {state.get('state')}", file=sys.stderr)
    except Exception as exc:  # noqa: BLE001
        print(f"[scheduler] tick failed: {exc!r}", file=sys.stderr)


def _loop() -> None:
    # ONE boot delay for every scheduler (web/scheduler_boot). Each of these
    # used to hand-roll its own, all of them inside Railway's healthcheck
    # window — a sync starting there failed three deploys on 2026-10-03.
    _boot.wait_for_boot(CHECK_INTERVAL_S)
    while True:
        _tick()
        time.sleep(CHECK_INTERVAL_S)


def maybe_start() -> bool:
    """Start the daily scheduler thread on the hosted container only. Idempotent
    (once per process). Returns whether it started this call."""
    global _started
    if os.environ.get("SPROUT_SCHEDULE_DISABLED"):
        print("[scheduler] disabled by SPROUT_SCHEDULE_DISABLED — not started.", file=sys.stderr)
        return False
    if not os.environ.get("RAILWAY_ENVIRONMENT"):
        return False  # laptop / dev / tests never auto-sync
    with _start_lock:
        if _started:
            return False
        _started = True
    threading.Thread(target=_loop, daemon=True, name="sprout-scheduler").start()
    print(f"[scheduler] daily Sprout snapshot scheduler started "
          f"(check every {CHECK_INTERVAL_S}s, hosted).", file=sys.stderr)
    return True

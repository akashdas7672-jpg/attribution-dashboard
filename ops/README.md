# Ops — daily metric-snapshot capture (momentum foundation)

> ## ⚠️ DEPRECATED 2026-07-10 — the daily snapshot now runs ON RAILWAY
>
> The `launchd` job below has been **superseded by the hosted scheduler**
> (`web/scheduler.py`): the always-on Railway container captures one Sprout
> snapshot per UTC day, ending the multi-day gaps a sleeping Mac left in the
> velocity time series (that "⚠ N day(s) missed" line was firing far too often).
>
> **Decommission the Mac job (run these yourself):**
> ```bash
> launchctl bootout gui/$(id -u)/com.attribution.sprout-snapshot 2>/dev/null
> rm -f ~/Library/LaunchAgents/com.attribution.sprout-snapshot.plist
> sudo pmset repeat cancel            # only if you set the 03:55 wake for it
> ```
> The plist stays in `ops/launchagents/` as the manual-run reference and a local
> fallback. **New reconciliation cost:** because the hosted volume now owns the
> snapshot history, the DB-push runbook pulls it back first — see
> `docs/DEPLOY-RAILWAY.md` step **0b-2** (`scripts/merge_metrics.py`). Skipping it
> destroys days the container captured (Sprout cannot backfill past days). The
> **Manual run** section at the bottom still works for an ad-hoc local snapshot.

The daily Sprout pull (`ingest/sprout.py`) appends **one day-anchored snapshot per
post** to `post_metrics`, building the metric time series that velocity/momentum
needs. `post_metrics` IS the history table (PK `(post_id, captured_at, source_system)`);
there is no separate table. `captured_at` is anchored to midnight UTC, and the insert
is `ON CONFLICT … DO UPDATE`, so:

- a **same-day** re-run **refreshes** that day's row (idempotent — no duplicates),
- a **new day** **appends** a snapshot (the series grows),
- `v_post_metrics_velocity` computes Δt-aware per-day growth between the two latest
  snapshots (rate = Δmetric / *actual* elapsed days), so a missed day lowers
  resolution, never correctness.

## What the per-run log line looks like

Every run prints one grep-able line (to `logs/sprout-snapshot.log` under launchd):

```
[snapshot] new=2026-06-08T00:00:00+00:00  prev=2026-06-07T00:00:00+00:00  gap=1.0d  | profiles=144/144 ok  | posts_written=15660  | with_metrics=14502
```

- **First ever run:** `prev=(none — first snapshot)  gap=n/a`
- **A day was missed** (Mac off/asleep): the gap widens and a warning is appended:

```
[snapshot] new=2026-06-11T00:00:00+00:00  prev=2026-06-08T00:00:00+00:00  gap=3.0d  ⚠ 2 day(s) missed — interval resolution reduced  | profiles=144/144 ok  | posts_written=15672  | with_metrics=14530
```

That `⚠ N day(s) missed` is your signal that the schedule didn't fire — the series
still continues (next run captures the cumulative value), you just lost that
interval's resolution.

## Location & Full Disk Access (why this project lives OUTSIDE `~/Downloads`)

This project lives at **`~/attribution-dashboard`** — deliberately **not** under
`~/Downloads`, `~/Desktop`, or `~/Documents`, which are **TCC-protected** by macOS.
That keeps the `launchd` job working with **no Full Disk Access grant required**.

**Why it matters:** a `launchd` agent is its own "responsible process" and does not
inherit your Terminal's access to protected folders. When this project briefly lived
under `~/Downloads`, the agent's Python couldn't even read its own `.venv/pyvenv.cfg`
and died at startup:

```
Fatal Python error: init_import_site: Failed to import the site module
PermissionError: [Errno 1] Operation not permitted: '.../.venv/pyvenv.cfg'
```

`[Errno 1] Operation not permitted` (**EPERM**) is the TCC signature — a real
file-permission problem would be `[Errno 13] Permission denied` (EACCES). It is an
environment-grant issue, **not** a code bug.

**If you ever move this project back under a protected folder**, either move it out
again (preferred, zero-grant) or grant Full Disk Access to the interpreter the agent
runs — `.venv/bin/python`, which resolves to the Command Line Tools `python3.9` — via
**System Settings → Privacy & Security → Full Disk Access**. Note that the FDA picker
will not let you select a binary inside a hidden `.venv`, and Apple's relocatable
framework Python is awkward to grant, which is exactly why **moving out of the
protected folder is the robust fix this project uses.**

## Load the LaunchAgent (run these yourself)

```bash
# 1. Copy the agent into your user LaunchAgents dir.
cp ops/launchagents/com.attribution.sprout-snapshot.plist ~/Library/LaunchAgents/

# 2. Load it (modern launchctl). Use bootout first if you're reloading after an edit.
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.attribution.sprout-snapshot.plist
#   to reload after editing the plist:
#   launchctl bootout gui/$(id -u)/com.attribution.sprout-snapshot 2>/dev/null
#   launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.attribution.sprout-snapshot.plist

# 3. Confirm it's registered (should print the label).
launchctl print gui/$(id -u)/com.attribution.sprout-snapshot | grep -E 'state|label'

# 4. Bank a SECOND snapshot right now (don't wait for 04:00) so velocity is
#    computable immediately. This runs the same job once, on demand:
launchctl kickstart -k gui/$(id -u)/com.attribution.sprout-snapshot
#    …then check the log:
tail -n 5 logs/sprout-snapshot.log
```

To stop/remove it later:

```bash
launchctl bootout gui/$(id -u)/com.attribution.sprout-snapshot
rm ~/Library/LaunchAgents/com.attribution.sprout-snapshot.plist
```

## Recommended: wake the Mac for the run (`pmset`)

`launchd` runs a missed `StartCalendarInterval` job on the next **wake**, but if the
Mac is **off** at 04:00 the run is skipped. For a usually-plugged-in Mac, schedule a
hardware wake a few minutes before so the job actually fires on time:

```bash
# Wake (or power on) every day at 03:55 so the 04:00 agent runs. Needs sudo + power.
sudo pmset repeat wakeorpoweron MTWRFSU 03:55:00

# verify / cancel:
pmset -g sched
sudo pmset repeat cancel
```

Notes:
- `pmset` wake requires the Mac to be **on power** (lid may be closed).
- This turns "best-effort" into "reliable unless unplugged." A true always-on host
  (mini/Pi/VM running the same job under cron/systemd-timer) is the eventual upgrade
  if momentum becomes load-bearing — deferred for now.

## Manual run (no launchd)

```bash
./.venv/bin/python ingest/sprout.py            # write a snapshot now (90-day lookback)
./.venv/bin/python ingest/sprout.py --dry-run  # print per-profile summary, write nothing
```

"""Daily trend-report pull: Drive folder -> mirror dir -> trend_mirror ingest.

The Slice B job. Lists the "PULSE Trend Reports" folder with the pipeline's
own read-only credentials (ingest/drive_folder.py), downloads every
report-YYYY-MM-DD.json that is new or changed, lands them in the mirror dir,
and runs the Slice A ingest (thumb cache -> mirror row -> adapter -> scoped
contract sweep). The matcher and plays run as the NEXT sync steps — the
scheduler triggers sources ("trend_mirror", "trend_corpus", "plays") so the
whole chain follows one pull, each behind its own flag.

NEVER BLANK ON A MISS: every failure mode routes through alert() and returns —
the job must not take the web app or a broader sync down, and /trends keeps
serving the last good report (the staleness banner is the in-product signal).

ALERTING — ON HOLD BY DECISION (2026-07-14): alert() is a ONE-FUNCTION seam
whose only implementation is a structured log line "ALERT <reason> — <detail>".
A webhook may be added THERE if later approved; nothing else is built now.
Alert-level: Drive list empty/denied, auth failure/revocation, the NEWEST
folder file refusing to ingest (bad envelope / unexpected schema_version),
and a >2-day gap in the folder itself. "Today's file not there yet" is a
logged gap, not an alert.

Schedule facts live HERE (PULL_AT_UTC, EXPECTED_BY_UTC_HOUR) — the scheduler
thread and the /api/trends/reports staleness verdict both import them, so the
banner can never disagree with the cron.

Usage:
  python -m ingest.trend_pull            # one pull (also the backfill: first
                                         # run downloads every folder file)
  python -m ingest.trend_pull --dry-run  # list + say what would change
"""
from __future__ import annotations

import argparse
import os
import re
import shutil
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from db import db  # noqa: E402
from ingest import trend_mirror, trend_report  # noqa: E402
from ingest.drive_folder import (  # noqa: E402
    DOWNLOAD_MAX_BYTES, DriveAuthError, DriveFolderClient, TRENDS_FOLDER_ID, configured,
)

# The RE pipeline writes ~13:07–13:10 UTC (observed late to 13:28). We pull at
# 13:45; the staleness banner treats today's report as EXPECTED from the pull
# time plus a grace period — DERIVED, so moving PULL_AT_UTC can never orphan
# the banner threshold (the exact cry-wolf regression the Slice A review
# caught would otherwise be one schedule edit away).
PULL_AT_UTC = (13, 45)
_EXPECTED_GRACE_MIN = 15
_expected_min = PULL_AT_UTC[0] * 60 + PULL_AT_UTC[1] + _EXPECTED_GRACE_MIN
EXPECTED_BY_UTC = (_expected_min // 60, _expected_min % 60)   # (14, 0) today
GAP_ALERT_DAYS = 2

# After an unproductive pull (nothing ingested — upstream late, refused, or
# down), scheduler ticks stay quiet for this long instead of re-running the
# whole trend chain every 30 minutes until midnight (~20 no-op matcher+plays
# runs and as many cooldown windows on an outage day). Late files still land
# within QUIET + tick interval; manual pulls (CLI / Sync now) ignore this.
# CAPPED at the next PULL_AT_UTC moment: on 2026-07-20 a 12:59 catch-up pull
# (yesterday missing upstream) armed the full window and swallowed the 13:45
# daily pull — the day's report sat published-but-unpulled until a redeploy
# happened to reset the process. Backoff must never eat the daily window.
QUIET_AFTER_EMPTY_S = 2 * 60 * 60
_QUIET_UNTIL: Optional[datetime] = None

_MIRROR_FILE_RE = re.compile(r"^report-(\d{4}-\d{2}-\d{2})\.json$")

# Refused-file memo, process-lifetime: a file version that refused to ingest
# (e.g. the real 2026-07-16 envelope drop) is not re-downloaded/re-alerted on
# every 30-min tick — only a NEW modifiedTime re-attempts. A restart retries
# once by design.
_REFUSED_MEMO: dict[str, str] = {}   # file_id -> modifiedTime that refused


def alert(reason: str, detail: str) -> None:
    """THE alert seam (decision 2026-07-14: no webhook, no external POST —
    this one structured log line is the entire current implementation, and
    any future delivery mechanism gets added HERE, nowhere else)."""
    print(f"ALERT {reason} — {detail}", file=sys.stderr)


def is_due(now: Optional[datetime] = None) -> bool:
    """True when the daily pull should run. Three due conditions:
      * CATCH-UP: the newest mirror day is older than YESTERDAY (or the store
        is empty) — files are sitting in the folder that one pull would heal,
        so this is due at ANY hour (matching the banner, which calls 2+ days
        stale at any hour — the cron and the banner must agree);
      * RECENT INTERIOR GAP: a day within the last GAP_ALERT_DAYS (and not
        older than the store itself) is missing even though a NEWER day
        landed — the upstream publishes late backfills (report-2026-07-19
        arrived 2026-07-20 14:53 UTC, after that day's pull had already
        ingested today's report), and MAX(report_date) alone is blind to
        them. Due at any hour; the QUIET pacing bounds the re-checks, and
        the bounded lookback stops a permanently absent day churning forever;
      * TODAY: past PULL_AT_UTC and today's (UTC) report has not landed.
    Staleness-based like the Sprout scheduler — restarts, late RE writes, and
    missed ticks self-heal on the next check. After an unproductive pull the
    QUIET period suppresses re-triggering (see QUIET_AFTER_EMPTY_S); a DB that
    errors for any reason OTHER than the table not existing yet reads as NOT
    due (skip this tick; the next one retries — a locked DB must not storm)."""
    now = now or datetime.now(timezone.utc)
    if _QUIET_UNTIL is not None and now < _QUIET_UNTIL:
        return False
    today = now.date()
    lookback_floor = (today - timedelta(days=GAP_ALERT_DAYS)).isoformat()
    conn = db.get_connection()
    try:
        oldest, newest = conn.execute(
            "SELECT MIN(report_date), MAX(report_date) FROM trend_report_mirror").fetchone()
        recent_days = {r[0] for r in conn.execute(
            "SELECT DISTINCT report_date FROM trend_report_mirror WHERE report_date >= ?",
            (lookback_floor,))}
    except Exception as exc:  # noqa: BLE001
        return "no such table" in str(exc).lower()  # pre-first-ingest -> due; locked -> skip
    finally:
        conn.close()
    if newest is None or newest < (today - timedelta(days=1)).isoformat():
        return True   # catch-up: more than just today is missing
    for d in range(1, GAP_ALERT_DAYS + 1):
        day = (today - timedelta(days=d)).isoformat()
        if day >= oldest and day not in recent_days:
            return True   # recent interior gap: a late upstream backfill heals here
    if (now.hour, now.minute) < PULL_AT_UTC:
        return False
    return newest < today.isoformat()


def _next_pull_window(now: datetime) -> datetime:
    """The next daily PULL_AT_UTC moment strictly after `now` — the quiet
    period's hard ceiling (see QUIET_AFTER_EMPTY_S)."""
    candidate = now.replace(hour=PULL_AT_UTC[0], minute=PULL_AT_UTC[1],
                            second=0, microsecond=0)
    return candidate if candidate > now else candidate + timedelta(days=1)


def _current_rows() -> dict[str, dict]:
    """{report_date: {source_file_id, source_modified_time}} for pre-download
    skip decisions."""
    conn = db.get_connection()
    try:
        return {r["report_date"]: dict(r) for r in conn.execute(
            "SELECT report_date, source_file_id, source_modified_time "
            "FROM trend_report_mirror")}
    except Exception:  # noqa: BLE001 — pre-migration DB
        return {}
    finally:
        conn.close()


def _sweep_stale_staging(mdir: Path) -> None:
    """Reclaim .staging_* leftovers a killed process stranded in the mirror
    dir (same discipline as the drop dir's janitor in web/api.py — nothing
    else ever cleans this dir on the volume)."""
    try:
        cutoff = time.time() - 3600
        for p in mdir.glob(".staging_*"):
            if p.stat().st_mtime < cutoff:
                shutil.rmtree(p, ignore_errors=True) if p.is_dir() else p.unlink(missing_ok=True)
    except OSError:
        pass  # janitorial only — never fail a pull over it


def pull(client: Optional[DriveFolderClient] = None, dry_run: bool = False,
         now: Optional[datetime] = None, fetch=None) -> dict:
    """One pull. Returns an honest summary dict; NEVER raises for pull-level
    problems (auth, empty folder, refusals) — those alert() and return.
    summary["alerts"] IS the failure signal (empty = clean run). An
    unproductive run (nothing ingested) arms the scheduler's QUIET period;
    a productive one clears it. Manual invocations ignore the quiet period
    (it lives in is_due, which only the scheduler consults)."""
    global _QUIET_UNTIL
    now = now or datetime.now(timezone.utc)
    summary: dict = {"listed": 0, "downloaded": [], "skipped": [],
                     "refused": [], "ingested": [], "alerts": []}

    def _alert(reason: str, detail: str) -> None:
        alert(reason, detail)
        summary["alerts"].append(reason)

    try:
        client = client or DriveFolderClient()
        files = [f for f in client.list_folder(TRENDS_FOLDER_ID, name_contains="report-")
                 if _MIRROR_FILE_RE.match(f.get("name", ""))]
    except DriveAuthError as exc:
        _alert("drive-auth", f"{exc} — serving the last good report; "
                             "re-mint via scripts/mint_drive_token.py if revoked")
        return summary
    except Exception as exc:  # noqa: BLE001 — network etc.: log, keep serving
        _alert("drive-list-failed", f"{type(exc).__name__}: {exc}")
        return summary

    summary["listed"] = len(files)
    if not files:
        _alert("drive-folder-empty", f"no report-*.json visible in folder {TRENDS_FOLDER_ID} "
                                     "— access lost or the RE pipeline moved its output")
        return summary

    newest_name = max(f["name"] for f in files)
    newest_date = _MIRROR_FILE_RE.match(newest_name).group(1)
    gap_days = (now.date() - datetime.strptime(newest_date, "%Y-%m-%d").date()).days
    if gap_days > GAP_ALERT_DAYS:
        _alert("report-gap", f"newest folder file is {newest_name} ({gap_days} days old) — "
                             "the RE pipeline has not written in over "
                             f"{GAP_ALERT_DAYS} days")
    elif gap_days > 0 and (now.hour, now.minute) >= PULL_AT_UTC:
        print(f"[trend_pull] no file for today yet (newest {newest_name}) — "
              "logged gap, not an alert.", file=sys.stderr)

    # Drive folders allow DUPLICATE names; the store is keyed by date. Keep
    # the newest modifiedTime per name so provenance can't flap between twins
    # (the upstream emitter has already shown create-instead-of-update drift).
    by_name: dict[str, dict] = {}
    for f in files:
        prev = by_name.get(f["name"])
        if prev is None or (f.get("modifiedTime") or "") > (prev.get("modifiedTime") or ""):
            by_name[f["name"]] = f
    if len(by_name) != len(files):
        print(f"[trend_pull] folder holds duplicate report names "
              f"({len(files)} entries, {len(by_name)} distinct) — using the newest "
              "modifiedTime of each.", file=sys.stderr)

    rows = _current_rows()
    mdir = trend_mirror._default_mirror_dir()
    _sweep_stale_staging(mdir)
    ingested_any = False

    conn = None
    try:
        for name in sorted(by_name):   # chronological — adoption needs day N before N+1
            f = by_name[name]
            rd = _MIRROR_FILE_RE.match(name).group(1)
            have = rows.get(rd)
            if have and have.get("source_file_id") == f.get("id") \
                    and have.get("source_modified_time") == f.get("modifiedTime"):
                summary["skipped"].append(name)   # current — not even downloaded
                continue
            if _REFUSED_MEMO.get(f.get("id", "")) == f.get("modifiedTime"):
                summary["skipped"].append(name + " (refused earlier, unchanged)")
                continue
            size = int(f.get("size") or 0)
            if size > DOWNLOAD_MAX_BYTES:
                summary["refused"].append({"ok": False, "source_file": name,
                                           "errors": [f"listed size {size}B exceeds the "
                                                      f"{DOWNLOAD_MAX_BYTES}B cap — not downloaded"]})
                _REFUSED_MEMO[f.get("id", "")] = f.get("modifiedTime", "")
                _alert("mirror-refused", f"{name}: {size}B exceeds the download cap")
                continue
            if dry_run:
                summary["downloaded"].append(name + " (dry-run)")
                continue
            try:
                body = client.download(f["id"])
            except DriveAuthError as exc:
                _alert("drive-auth", str(exc))
                return summary
            except Exception as exc:  # noqa: BLE001 — incl. transient rate limits
                _alert("drive-download-failed", f"{name}: {type(exc).__name__}: {exc}")
                continue
            summary["downloaded"].append(name)

            # Ingest FROM BYTES, then promote to the on-disk mirror ONLY on
            # acceptance — a refused correction must never clobber the last
            # good bytes (the mirror dir is the DB-rebuild source of truth).
            if conn is None:
                db.init_db()
                conn = db.get_connection()
            r = trend_mirror.ingest_bytes(body, name, conn,
                                          source_file_id=f.get("id"),
                                          source_modified_time=f.get("modifiedTime"),
                                          fetch=fetch)
            if r.get("ok"):
                summary["ingested"].append(r)   # the receipt, verbatim
                ingested_any = True
                if r.get("adapter_outcome") == "written":
                    if trend_report.run(only_dates={r["report_date"]}) != 0:
                        _alert("contract-sweep-failed",
                               f"{r['report_date']}: scoped sweep returned non-zero — "
                               "the next sync retries it")
                mdir.mkdir(parents=True, exist_ok=True)
                staging = Path(tempfile.mkdtemp(prefix=".staging_", dir=mdir))
                try:
                    (staging / name).write_bytes(body)
                    os.replace(staging / name, mdir / name)
                finally:
                    shutil.rmtree(staging, ignore_errors=True)
            else:
                summary["refused"].append(r)    # the receipt, verbatim
                if f.get("id"):
                    _REFUSED_MEMO[f["id"]] = f.get("modifiedTime", "")
                reasons = "; ".join(r.get("errors", []))[:300]
                if name == newest_name:
                    # the NEWEST file refusing is alert-level (bad envelope /
                    # unexpected schema_version) — older days are log-only.
                    _alert("mirror-refused", f"{name}: {reasons}")
                else:
                    print(f"[trend_pull] {name} refused ({reasons}) — logged, not "
                          "alerted (not the newest file).", file=sys.stderr)
    finally:
        if conn is not None:
            conn.close()

    # Scheduler pacing: an unproductive run arms the quiet period (no point
    # re-running the whole chain every 30 min while upstream has nothing new);
    # a productive one clears it. Dry runs pace nothing. The period is CAPPED
    # at the next PULL_AT_UTC moment — an unproductive morning catch-up pull
    # must never suppress the daily window itself (the 2026-07-20 miss).
    if not dry_run:
        _QUIET_UNTIL = None if ingested_any else min(
            now + timedelta(seconds=QUIET_AFTER_EMPTY_S), _next_pull_window(now))

    # One honest line per run.
    ing = ", ".join(f"{i.get('report_date')}({i.get('skipped') or i.get('adapter_outcome')}, "
                    f"thumbs {i.get('thumbs_cached', 0)}/"
                    f"{(i.get('thumbs_cached') or 0) + (i.get('thumbs_missed') or 0)})"
                    for i in summary["ingested"]) or "nothing"
    print(f"[trend_pull] run done: listed {summary['listed']}, "
          f"downloaded {len(summary['downloaded'])}, ingested {ing}, "
          f"refused {len(summary['refused'])}, alerts {summary['alerts'] or 'none'}.",
          file=sys.stderr)
    return summary


def main(argv: Optional[list] = None) -> int:
    ap = argparse.ArgumentParser(
        description="Pull the daily trend report(s) from Drive into the mirror "
                    "pipeline (read-only against Drive; alert() seam on failure).")
    ap.add_argument("--dry-run", action="store_true",
                    help="List the folder and say what would change; write nothing.")
    args = ap.parse_args(argv)
    if not configured():
        print("[trend_pull] GOOGLE_OAUTH_* env not set — nothing to do "
              "(mint: scripts/mint_drive_token.py).", file=sys.stderr)
        return 0
    out = pull(dry_run=args.dry_run)
    return 1 if out["alerts"] else 0


if __name__ == "__main__":
    raise SystemExit(main())

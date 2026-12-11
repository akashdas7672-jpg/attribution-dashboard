"""Weekly transcript-drop sweep: Larry's Drive folder -> validated shard -> rebuild.

Larry drops `transcripts-YYYY-MM-DD.jsonl` + `manifest-YYYY-MM-DD.json` into the
transcripts folder every Monday ~7am ET. This module (the trend_pull pattern,
applied to the corpus) lists the folder MANIFEST-FIRST, SHA-verifies the payload
BEFORE parsing a single line, runs the full import gate
(scripts/import_transcript_backfill: check_manifest -> validate -> apply_import),
and lands the shard in the RUNTIME index dir — on Railway that is the /data
volume overlay (see scripts/seed_title_index_volume.py), so the fingerprint
moves and the next surface use rebuilds (~2s, atomic).

NEVER BLANK ON A MISS: every failure routes through alert() and returns — a
refused or missing drop keeps the index serving exactly what it served before,
and the coverage_through stamp on every receipt IS the staleness banner. The
drift lesson from the trend pipeline applies verbatim: never bend the gate to
accept a drifted payload (the 2026-07-16 RE envelope drop was refused, not
absorbed); refuse loudly, memoize the refused file version so the alert fires
once per version, and let a re-uploaded fix re-attempt.

CONVERGENCE CAVEAT: the importer's strongest check — cross-fetch agreement with
an independent laptop fetch — has nothing to compare against on the hosted
sweep. A swept shard is protected by the SHA pin + the record contract only;
when a laptop run banked overlapping records that week, the manual CLI path
with --converge-records remains the stronger import. Documented, not solved.

GIT CATCH-UP: a swept shard lives on the volume until someone re-runs the
importer locally against the same drop (deterministic: same SHA -> same
(vid,t,text) content) and commits. Until then `pending_git_shards` in
sweep_status() names it — surfaced on the Data Sync card. The boot merge
(seed_title_index_volume.py) swaps in the git twin by shard key when it ships.

ALERTING — ON HOLD BY DECISION (2026-07-14, reaffirmed 2026-07-17): alert() is
the same one-function seam as ingest/trend_pull.py — a structured log line. A
webhook gets added THERE if ever approved; nothing else is built now.

Usage:
  python -m ingest.transcript_sweep            # one sweep
  python -m ingest.transcript_sweep --dry-run  # list + say what would change
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from ingest.drive_folder import (  # noqa: E402
    DOWNLOAD_MAX_BYTES, DriveAuthError, DriveFolderClient, configured,
)
from matcher.trend_corpus import index_store  # noqa: E402
from scripts.import_transcript_backfill import (  # noqa: E402
    advance_coverage, apply_import, check_manifest, load_records, validate,
)

# Larry's drop folder (owner-side name: transcript drops). A resource id, not a
# secret; env-overridable like TRENDS_FOLDER_ID.
TRANSCRIPTS_FOLDER_ID = (os.environ.get("TRANSCRIPTS_DRIVE_FOLDER_ID") or "").strip() \
    or "14aBu85T9Otq7hf-A-B0_RAMFHfbY1AtR"

# Monday 7am ET is 11:00 UTC in summer, 12:00 in winter. EXPECTED_BY is the
# DST-safe later bound plus grace; the scheduler's staleness check self-heals a
# late drop anyway, so the only cost of the conservative bound is a quiet hour.
DROP_DOW = 0                      # Monday
EXPECTED_BY_UTC = (13, 0)
GAP_ALERT_DAYS = 9                # one missed Monday + grace -> alert

# Scheduler pacing after an unproductive sweep. TWO horizons, because the folder
# states differ in what can change without human action:
#   * UNSETTLED (a refusal/alert happened, or a fresh half-pair is waiting for its
#     twin): short quiet — Larry fixing or finishing an upload should land within
#     a couple of hours.
#   * SETTLED (listed clean, nothing newer than coverage): quiet until the NEXT
#     expected drop. Without this, a drop whose run_date lands before the
#     following Monday (e.g. Friday-stamped) keeps is_due() true all week and the
#     scheduler re-runs the whole chain every quiet-expiry for nothing.
# Manual sweeps ignore both (quiet lives in is_due, which only the scheduler asks).
QUIET_UNSETTLED_S = 2 * 60 * 60
_QUIET_UNTIL: Optional[datetime] = None

# The drop-gap alert fires once per newest-pair value, not on every tick.
_GAP_ALERTED_FOR: Optional[str] = None

_MANIFEST_RE = re.compile(r"^manifest-(\d{4}-\d{2}-\d{2})\.json$")
_JSONL_RE = re.compile(r"^transcripts-(\d{4}-\d{2}-\d{2})\.jsonl$")

# Refused-version memo, process-lifetime: a drop version that refused the gate
# is not re-downloaded/re-alerted on every tick — only a NEW modifiedTime (a
# fixed re-upload) re-attempts. A restart retries once by design.
_REFUSED_MEMO: dict = {}          # file_id -> modifiedTime that refused


def alert(reason: str, detail: str) -> None:
    """THE alert seam — same shape and same standing decision as
    ingest/trend_pull.alert: one structured log line, no webhook."""
    print(f"ALERT {reason} — {detail}", file=sys.stderr)


def drops_dir() -> Path:
    """Volume mirror of accepted drops (audit/replay + the git catch-up source)."""
    root = Path(__file__).resolve().parent.parent
    return Path(os.environ.get("TRANSCRIPT_DROPS_DIR")
                or ("/data/transcript_drops" if os.environ.get("RAILWAY_ENVIRONMENT")
                    else root / "var" / "transcript_drops"))


def expected_drop_date(now: Optional[datetime] = None) -> str:
    """ISO date of the most recent EXPECTED drop: the last DROP_DOW whose
    EXPECTED_BY_UTC has passed."""
    now = now or datetime.now(timezone.utc)
    d = now.date()
    back = (d.weekday() - DROP_DOW) % 7
    candidate = d - timedelta(days=back)
    if back == 0 and (now.hour, now.minute) < EXPECTED_BY_UTC:
        candidate -= timedelta(days=7)
    return candidate.isoformat()


def next_expected_after(now: datetime) -> datetime:
    """The next Monday EXPECTED_BY_UTC strictly after `now` — the settled-folder
    quiet horizon."""
    d = now.date()
    ahead = (DROP_DOW - d.weekday()) % 7
    cand = datetime(d.year, d.month, d.day, *EXPECTED_BY_UTC,
                    tzinfo=timezone.utc) + timedelta(days=ahead)
    if cand <= now:
        cand += timedelta(days=7)
    return cand


def is_due(now: Optional[datetime] = None) -> bool:
    """True when a sweep should run: the most recent expected drop is not yet
    reflected in coverage_through. Staleness-based — restarts, late drops, and
    missed ticks self-heal on the next check; once coverage reaches the
    expected date, further ticks are no-ops until next Monday."""
    now = now or datetime.now(timezone.utc)
    if _QUIET_UNTIL is not None and now < _QUIET_UNTIL:
        return False
    index_store.reset_cache()   # another process (CLI import) may have advanced it
    return index_store.coverage_through() < expected_drop_date(now)


def pending_git_shards() -> list:
    """Shard keys present in the RUNTIME index dir but absent from the IMAGE
    copy — swept shards awaiting their git commit. Empty off-Railway (the
    runtime dir IS the repo dir)."""
    runtime = index_store.index_dir()
    image = Path(__file__).resolve().parent.parent / "data" / "title_index"
    if runtime.resolve() == image.resolve():
        return []
    return sorted(set(index_store.shard_keys(runtime)) -
                  set(index_store.shard_keys(image)))


def sweep_status() -> dict:
    """For surfaces (Data Sync card): coverage, due-ness, pending git catch-up."""
    index_store.reset_cache()
    return {
        "coverage_through": index_store.coverage_through(),
        "expected_drop_date": expected_drop_date(),
        "due": is_due(),
        "pending_git_shards": pending_git_shards(),
    }


def _newest_by_name(files: list) -> dict:
    """Drive folders allow DUPLICATE names; keep the newest modifiedTime per
    name so a fixed re-upload wins (same lesson as trend_pull)."""
    by_name: dict = {}
    for f in files:
        prev = by_name.get(f.get("name", ""))
        if prev is None or (f.get("modifiedTime") or "") > (prev.get("modifiedTime") or ""):
            by_name[f.get("name", "")] = f
    return by_name


def _mirror(name: str, body: bytes) -> None:
    """Land accepted bytes in the drops dir atomically (staging + os.replace).
    rmtree, not rmdir: a failed write leaves a partial file inside the staging
    dir, and rmdir would silently leak it on the volume forever."""
    mdir = drops_dir()
    mdir.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=".staging_", dir=mdir))
    try:
        (staging / name).write_bytes(body)
        os.replace(staging / name, mdir / name)
    finally:
        shutil.rmtree(staging, ignore_errors=True)


def _valid_pair_date(d: str) -> bool:
    """The filename regexes accept 2026-06-31; strptime later would crash the
    whole sweep over one mis-named file. Validate at intake, skip-and-log."""
    try:
        datetime.strptime(d, "%Y-%m-%d")
        return True
    except ValueError:
        return False


def sweep(client: Optional[DriveFolderClient] = None, dry_run: bool = False,
          now: Optional[datetime] = None) -> dict:
    """One sweep. Returns an honest summary dict; NEVER raises for sweep-level
    problems (auth, empty folder, refusals, malformed payloads, torn index
    state) — those alert() and return. SystemExit is contained here too:
    fetch_transcripts' helpers exit-refuse (existing_vids on a torn gz,
    assert_shard_free on an occupied key), and an escaped SystemExit would
    bypass syncjob's `except Exception` and wedge the whole sync machinery in
    'running' forever. summary["alerts"] IS the failure signal (empty = clean)."""
    global _QUIET_UNTIL, _GAP_ALERTED_FOR
    now = now or datetime.now(timezone.utc)
    summary: dict = {"listed": 0, "candidates": [], "skipped": [], "refused": [],
                     "imported": [], "advanced": [], "fresh_halves": [], "alerts": []}

    def _alert(reason: str, detail: str) -> None:
        alert(reason, detail)
        summary["alerts"].append(reason)

    def _pace_and_return() -> dict:
        global _QUIET_UNTIL          # noqa: PLW0603 — the module-level pacing state
        if not dry_run:
            productive = summary["imported"] or summary["advanced"]
            unsettled = (summary["refused"] or summary["alerts"]
                         or summary["fresh_halves"])
            if productive:
                _QUIET_UNTIL = None
            elif unsettled:
                _QUIET_UNTIL = now + timedelta(seconds=QUIET_UNSETTLED_S)
            else:
                # Settled: listed clean, nothing newer than coverage. Nothing can
                # change until the next scheduled drop (a surprise re-upload waits
                # at most until then) — do NOT re-run the chain every 2h all week
                # just because a drop's run_date predates next Monday.
                _QUIET_UNTIL = next_expected_after(now)
        print(f"[transcript_sweep] run done: listed {summary['listed']}, "
              f"candidates {summary['candidates'] or 'none'}, "
              f"imported {[i['key'] for i in summary['imported']] or 'nothing'}, "
              f"advanced {summary['advanced'] or 'none'}, "
              f"refused {len(summary['refused'])}, "
              f"alerts {summary['alerts'] or 'none'}.", file=sys.stderr)
        return summary

    try:
        client = client or DriveFolderClient()
        files = client.list_folder(TRANSCRIPTS_FOLDER_ID)
    except DriveAuthError as exc:
        _alert("drive-auth", f"{exc} — the index keeps serving; re-mint via "
                             "scripts/mint_drive_token.py if revoked")
        return _pace_and_return()
    except Exception as exc:  # noqa: BLE001 — network etc.: log, keep serving
        _alert("drive-list-failed", f"{type(exc).__name__}: {exc}")
        return _pace_and_return()

    summary["listed"] = len(files)
    named = _newest_by_name(files).values()
    manifests, jsonls = {}, {}
    for f in named:
        name = f.get("name", "")
        m = _MANIFEST_RE.match(name) or _JSONL_RE.match(name)
        if not m:
            continue
        if not _valid_pair_date(m.group(1)):
            print(f"[transcript_sweep] {name}: not a real calendar date — "
                  "skipped (mis-named drop?)", file=sys.stderr)
            continue
        (manifests if name.startswith("manifest-") else jsonls)[m.group(1)] = f
    if not manifests and not jsonls:
        _alert("drive-folder-empty",
               f"no transcripts-/manifest- files visible in folder "
               f"{TRANSCRIPTS_FOLDER_ID} — access lost or the drop moved")
        return _pace_and_return()

    index_store.reset_cache()
    coverage = index_store.coverage_through()
    pairs = sorted(set(manifests) & set(jsonls))
    for d in sorted(set(manifests) ^ set(jsonls)):
        if d > coverage:
            # Larry may be mid-upload; the short quiet horizon re-checks soon.
            summary["fresh_halves"].append(d)
            print(f"[transcript_sweep] {d}: only half the drop is present — "
                  "waiting for its twin.", file=sys.stderr)

    newest_known = max(pairs, default=None)
    if newest_known:
        gap = (now.date() - datetime.strptime(newest_known, "%Y-%m-%d").date()).days
        if gap > GAP_ALERT_DAYS and coverage < expected_drop_date(now) \
                and _GAP_ALERTED_FOR != newest_known:
            _GAP_ALERTED_FOR = newest_known   # once per stalled state, not per tick
            _alert("drop-gap", f"newest complete drop is {newest_known} ({gap} days "
                               f"old) and coverage is {coverage} — Larry's pipeline "
                               f"has missed at least one Monday; the laptop fetcher "
                               f"(docs/INDEX-REFRESH.md) is the fallback")

    candidates = [d for d in pairs if d > coverage]
    summary["candidates"] = candidates
    if not candidates:
        return _pace_and_return()

    # Oldest first: each accepted drop advances coverage, which is what makes the
    # NEXT window contiguous. A refusal breaks the chain — later drops would fail
    # the contiguity gate against the un-advanced coverage, and memoizing THEIR
    # versions for someone else's failure would wedge healthy drops.
    for d in candidates:
        mf, jf = manifests[d], jsonls[d]
        if _REFUSED_MEMO.get(mf.get("id", "")) == mf.get("modifiedTime") and \
                _REFUSED_MEMO.get(jf.get("id", "")) == jf.get("modifiedTime"):
            summary["skipped"].append(f"{d} (refused earlier, unchanged)")
            break

        def _refuse(errors: list) -> None:
            if not dry_run:
                _REFUSED_MEMO[mf.get("id", "")] = mf.get("modifiedTime", "")
                _REFUSED_MEMO[jf.get("id", "")] = jf.get("modifiedTime", "")
            summary["refused"].append({"date": d, "errors": errors[:12]})
            _alert("drop-refused", f"{d}: " + "; ".join(str(e) for e in errors)[:400])

        jsize = int(jf.get("size") or 0)
        if jsize > DOWNLOAD_MAX_BYTES:
            _refuse([f"listed size {jsize}B exceeds the {DOWNLOAD_MAX_BYTES}B cap "
                     f"— not downloaded"])
            break
        if dry_run:
            print(f"[transcript_sweep] dry-run: would download + validate {d}",
                  file=sys.stderr)
            continue

        try:
            m_body = client.download(mf["id"])
        except DriveAuthError as exc:
            _alert("drive-auth", str(exc))
            return _pace_and_return()
        except Exception as exc:  # noqa: BLE001
            _alert("drive-download-failed", f"manifest-{d}: {type(exc).__name__}: {exc}")
            break
        try:
            manifest = json.loads(m_body)
        except (json.JSONDecodeError, UnicodeDecodeError, ValueError) as exc:
            _refuse([f"manifest is not valid JSON: {exc}"])
            break
        m_fails = check_manifest(manifest)
        if m_fails:
            _refuse(m_fails)
            break

        try:
            body = client.download(jf["id"])
        except DriveAuthError as exc:
            _alert("drive-auth", str(exc))
            return _pace_and_return()
        except Exception as exc:  # noqa: BLE001
            _alert("drive-download-failed", f"transcripts-{d}: {type(exc).__name__}: {exc}")
            break

        # SHA BEFORE PARSE — the whole point of manifest-first.
        digest = hashlib.sha256(body).hexdigest()
        if digest != manifest["output_sha256"]:
            _refuse([f"jsonl SHA-256 {digest} != manifest output_sha256 "
                     f"{manifest['output_sha256']}"])
            break

        # Parse + gate from a staging file (load_records wants a path; pid-scoped
        # so a railway-ssh manual sweep can't collide with the scheduler's).
        mdir = drops_dir()
        mdir.mkdir(parents=True, exist_ok=True)
        staging = mdir / f".staging_{os.getpid()}_{jf.get('name')}"
        key = manifest["run_date"].replace("-", "")
        res = None
        try:
            staging.write_bytes(body)
            records, load_err = load_records(staging)
            if load_err:
                _refuse([load_err])
                break
            out_dir = index_store.index_dir()
            try:
                fails, already = validate(records, manifest, out_dir)
                if fails:
                    _refuse(fails)
                    break
                if len(already) == len(records):
                    # Fully banked already (a laptop fetch got here first while
                    # its coverage stamp trailed, or a genuinely quiet week).
                    # Advance the honest stamp or this drop re-downloads every
                    # tick forever and next week's window fails contiguity.
                    cov = advance_coverage(out_dir, manifest["run_date"])
                    summary["advanced"].append(d)
                    _mirror(jf["name"], body)
                    _mirror(mf["name"], m_body)
                    coverage = cov
                    print(f"[transcript_sweep] {d}: every record already indexed "
                          f"— coverage_through advanced to {cov} (no shard).",
                          file=sys.stderr)
                    continue
                res = apply_import(records, already, manifest, digest, out_dir,
                                   key, log=lambda s: print(
                                       f"[transcript_sweep] {s}", file=sys.stderr))
            except SystemExit as exc:
                # fetch_transcripts' helpers refuse via SystemExit (torn gz,
                # occupied shard key). Contain it: an escaped SystemExit passes
                # syncjob's `except Exception` and freezes _state at 'running',
                # killing every sync source until a redeploy.
                _alert("index-state", f"{d}: import machinery refused: "
                                      f"{str(exc)[:300]}")
                return _pace_and_return()
            if not res["ok"] and not res.get("committed"):
                _refuse([res["error"]])
                break
        finally:
            staging.unlink(missing_ok=True)

        # From here the payload was INGESTED (fully, or committed with a
        # post-commit complaint) — mirror it regardless: the drops dir is the
        # audit/replay copy and the git catch-up source for a LIVE shard.
        _mirror(jf["name"], body)
        _mirror(mf["name"], m_body)
        index_store.reset_cache()
        coverage = index_store.coverage_through()
        if not res["ok"]:
            # Committed but inconsistent (post-commit health/reconcile check).
            # NOT a drop refusal: the shard is serving and the drop is fine —
            # memoizing it as refused would misdescribe both.
            _alert("import-inconsistent",
                   f"{d}: shard {key} IS live but: {res['error']}")
            break
        summary["imported"].append({"key": key, "date": d, "videos": res["videos"],
                                    "passages": res["passages"],
                                    "coverage_through": coverage})
        print(f"[transcript_sweep] {d}: imported shard {key} "
              f"({res['videos']} videos / {res['passages']} passages), "
              f"coverage_through -> {coverage}; the trend_corpus/plays steps "
              f"re-cascade next in this sync.", file=sys.stderr)

    return _pace_and_return()


def main(argv: Optional[list] = None) -> int:
    ap = argparse.ArgumentParser(
        description="Sweep Larry's weekly transcript drop from Drive into the "
                    "index (read-only against Drive; alert() seam on failure).")
    ap.add_argument("--dry-run", action="store_true",
                    help="List the folder and say what would change; write nothing.")
    args = ap.parse_args(argv)
    if not configured():
        print("[transcript_sweep] GOOGLE_OAUTH_* env not set — nothing to do "
              "(mint: scripts/mint_drive_token.py).", file=sys.stderr)
        return 0
    out = sweep(dry_run=args.dry_run)
    return 1 if out["alerts"] else 0


if __name__ == "__main__":
    raise SystemExit(main())

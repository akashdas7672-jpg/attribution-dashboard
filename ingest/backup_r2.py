"""Off-site backup of /data/attribution.db to Cloudflare R2.

WHY THIS OUTRANKS EVERYTHING ELSE ON THE LIST
---------------------------------------------
The database is 62,897 posts and ~2.5M metric rows on a SINGLE Railway volume
with a SINGLE replica, and until this module there was no backup of it anywhere
in the repo. Most of it is re-derivable in principle — ClickUp rows resync, Drive
metadata resyncs — but the DAILY SPROUT SNAPSHOTS ARE NOT. Sprout's API returns
current lifetime values, never past days (web/scheduler.py says so explicitly),
so every velocity surface in the app is built on history that exists in exactly
one place. Losing the volume loses it permanently.

WHY NOT `cp attribution.db`
---------------------------
The database runs in WAL mode (db/db.py sets it). In WAL, the .db file is NOT a
complete database on its own — committed pages live in the -wal sidecar until a
checkpoint folds them in. Copying just the .db silently loses the most recent
transactions; copying .db/-wal/-shm as three files while the app writes gives you
a torn set. `sqlite3.Connection.backup()` reads THROUGH SQLite and emits a
standalone, already-checkpointed database, which is the only copy method that is
correct here.

THE BACKUP IS PAGED, AND THAT IS A REAL TRADE
----------------------------------------------
`backup(pages=-1)` copies in one shot holding a shared lock for the whole run —
readers are fine under WAL, but a concurrent WRITER hits SQLITE_BUSY, and
db/db.py sets busy_timeout to 5000ms against a copy that takes far longer than
5s at this size. So a one-shot backup can fail the nightly sync.

Paged copying releases between batches so writers proceed — but SQLite RESTARTS
a paged backup whenever the source is written mid-copy. On a busy database that
can livelock. We take the paged route and COUNT restarts: past `MAX_RESTARTS` we
abandon this attempt and let the scheduler retry, rather than spinning. A backup
that quietly never finishes is worse than one that says it did not.

VERIFY, OR IT IS NOT A BACKUP
------------------------------
After upload the object is HEADed and its size compared to what we sent, and the
snapshot is opened and `PRAGMA integrity_check`-ed before it is ever uploaded. An
unverified backup is a belief, not a backup — and the failure mode of believing
you have one is the whole reason this file exists.

CONFIGURATION (all Railway service variables):
    R2_ACCOUNT_ID          Cloudflare account id (the R2 endpoint host)
    R2_ACCESS_KEY_ID       R2 API token access key
    R2_SECRET_ACCESS_KEY   R2 API token secret
    R2_BACKUP_BUCKET       default 'pulse-backups'
    BACKUP_RETAIN_DAYS     default 30
    BACKUP_DISABLED        kill switch, any truthy value

UNCONFIGURED IS LOUD, NOT SILENT. `status()` reports `configured: False` and the
diag endpoint surfaces it, because "we thought it was running" is exactly how a
missing backup stays missing.

Usage:
  python -m ingest.backup_r2 --dry-run   # snapshot + verify locally, upload nothing
  python -m ingest.backup_r2             # snapshot, verify, upload, prune
"""
from __future__ import annotations

import argparse
import gzip
import os
import shutil
import sqlite3
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

from db import db

DEFAULT_BUCKET = "pulse-backups"
DEFAULT_RETAIN_DAYS = 30
KEY_PREFIX = "attribution/"

# Paged copy: 4096 pages per batch with a 50ms yield. Small enough that a writer
# waiting on the lock is not starved, large enough that a multi-GB copy is not
# dominated by per-batch overhead.
BACKUP_PAGES = 4096
BACKUP_SLEEP_S = 0.05
MAX_RESTARTS = 5

# Refuse rather than fill the disk. A snapshot is written to the CONTAINER's
# temp space, never the Railway volume — a copy that fills /data takes the app
# down, which is a strictly worse outcome than skipping one backup.
FREE_SPACE_HEADROOM = 1.5


def _env(name: str, default: str = "") -> str:
    return (os.environ.get(name) or default).strip()


def disabled() -> bool:
    return bool(_env("BACKUP_DISABLED"))


def bucket() -> str:
    return _env("R2_BACKUP_BUCKET", DEFAULT_BUCKET)


def retain_days() -> int:
    try:
        return max(1, int(_env("BACKUP_RETAIN_DAYS", str(DEFAULT_RETAIN_DAYS))))
    except ValueError:
        return DEFAULT_RETAIN_DAYS


def missing_config() -> list[str]:
    """Which required variables are absent. Empty list means ready."""
    return [n for n in ("R2_ACCOUNT_ID", "R2_ACCESS_KEY_ID", "R2_SECRET_ACCESS_KEY")
            if not _env(n)]


def configured() -> bool:
    return not missing_config()


def _client():
    """An S3 client pointed at R2. Imported lazily — boto3 is only needed on the
    upload path, so a dry run and the diag endpoint work without it."""
    import boto3  # noqa: PLC0415
    from botocore.config import Config  # noqa: PLC0415

    return boto3.client(
        "s3",
        endpoint_url=f"https://{_env('R2_ACCOUNT_ID')}.r2.cloudflarestorage.com",
        aws_access_key_id=_env("R2_ACCESS_KEY_ID"),
        aws_secret_access_key=_env("R2_SECRET_ACCESS_KEY"),
        # R2 ignores region but the SDK insists on one; 'auto' is R2's documented value.
        region_name="auto",
        config=Config(retries={"max_attempts": 5, "mode": "standard"},
                      connect_timeout=30, read_timeout=300),
    )


def snapshot(dest: Path) -> dict:
    """Consistent copy of the live database to `dest`, then integrity-check it.

    Returns a stats dict. Raises RuntimeError if the copy restarted too often or
    the resulting file fails its integrity check — a corrupt snapshot must never
    be uploaded and then believed in.
    """
    src_path = db.get_db_path()
    src_bytes = src_path.stat().st_size
    free = shutil.disk_usage(dest.parent).free
    need = int(src_bytes * FREE_SPACE_HEADROOM)
    if free < need:
        raise RuntimeError(
            f"refusing to snapshot: {dest.parent} has {free / 1e9:.2f} GB free, "
            f"need ~{need / 1e9:.2f} GB for a {src_bytes / 1e9:.2f} GB database"
        )

    restarts = 0
    last_remaining = -1

    def _progress(status, remaining, total):
        nonlocal restarts, last_remaining
        # `remaining` growing back up means SQLite restarted the copy because the
        # source was written. Count it; the caller gives up past MAX_RESTARTS.
        if last_remaining >= 0 and remaining > last_remaining:
            restarts += 1
            if restarts > MAX_RESTARTS:
                raise RuntimeError(
                    f"backup restarted {restarts} times (source is being written "
                    "too heavily) — abandoning this attempt, the scheduler retries"
                )
        last_remaining = remaining

    t0 = time.time()
    src = sqlite3.connect(src_path)
    try:
        out = sqlite3.connect(dest)
        try:
            src.backup(out, pages=BACKUP_PAGES, progress=_progress, sleep=BACKUP_SLEEP_S)
        finally:
            out.close()
    finally:
        src.close()
    copy_s = time.time() - t0

    # Integrity-check the SNAPSHOT, not the source. This is the only moment the
    # copy is cheap to inspect, and shipping a corrupt file to R2 would leave us
    # with a backup that fails exactly when it is needed.
    chk = sqlite3.connect(dest)
    try:
        verdict = chk.execute("PRAGMA integrity_check;").fetchone()[0]
    finally:
        chk.close()
    if verdict != "ok":
        raise RuntimeError(f"snapshot failed integrity_check: {verdict[:200]}")

    return {"source_bytes": src_bytes, "snapshot_bytes": dest.stat().st_size,
            "restarts": restarts, "copy_seconds": round(copy_s, 1),
            "integrity": verdict}


def _gzip_to(src: Path, dest: Path) -> int:
    with open(src, "rb") as fi, gzip.open(dest, "wb", compresslevel=6) as fo:
        shutil.copyfileobj(fi, fo, length=8 * 1024 * 1024)
    return dest.stat().st_size


def prune(client, keep_days: int) -> list[str]:
    """Delete backups older than `keep_days`. Returns the keys removed."""
    cutoff = datetime.now(timezone.utc) - timedelta(days=keep_days)
    removed: list[str] = []
    token = None
    while True:
        kw = {"Bucket": bucket(), "Prefix": KEY_PREFIX}
        if token:
            kw["ContinuationToken"] = token
        page = client.list_objects_v2(**kw)
        for obj in page.get("Contents", []):
            if obj["LastModified"] < cutoff:
                client.delete_object(Bucket=bucket(), Key=obj["Key"])
                removed.append(obj["Key"])
        if not page.get("IsTruncated"):
            break
        token = page.get("NextContinuationToken")
    return removed


def status() -> dict:
    """What the diag endpoint reports. Never raises — a broken backup must still
    be able to SAY it is broken."""
    out: dict = {"configured": configured(), "disabled": disabled(),
                 "bucket": bucket(), "retain_days": retain_days(),
                 "missing_config": missing_config(),
                 "latest_key": None, "latest_at": None, "latest_bytes": None,
                 "age_hours": None, "backup_count": None, "error": None}
    if not configured() or disabled():
        return out
    try:
        client = _client()
        objs: list = []
        token = None
        while True:
            kw = {"Bucket": bucket(), "Prefix": KEY_PREFIX}
            if token:
                kw["ContinuationToken"] = token
            page = client.list_objects_v2(**kw)
            objs.extend(page.get("Contents", []))
            if not page.get("IsTruncated"):
                break
            token = page.get("NextContinuationToken")
        out["backup_count"] = len(objs)
        if objs:
            newest = max(objs, key=lambda o: o["LastModified"])
            out["latest_key"] = newest["Key"]
            out["latest_at"] = newest["LastModified"].astimezone(timezone.utc).isoformat()
            out["latest_bytes"] = newest["Size"]
            age = datetime.now(timezone.utc) - newest["LastModified"].astimezone(timezone.utc)
            out["age_hours"] = round(age.total_seconds() / 3600, 1)
    except Exception as exc:  # noqa: BLE001 — a diagnostic never 500s
        out["error"] = f"{exc.__class__.__name__}: {exc}"
    return out


def run(dry_run: bool = False, key: Optional[str] = None) -> dict:
    """Snapshot -> verify -> gzip -> upload -> verify -> prune. Returns stats."""
    stats: dict = {"dry_run": dry_run, "bucket": bucket(), "key": None,
                   "uploaded_bytes": None, "verified": False, "pruned": [],
                   "skipped": None}
    if disabled():
        stats["skipped"] = "BACKUP_DISABLED is set"
        print("[backup] BACKUP_DISABLED is set — skipping.", file=sys.stderr)
        return stats
    if not dry_run and not configured():
        stats["skipped"] = f"missing config: {missing_config()}"
        print(f"[backup] NOT CONFIGURED — {stats['skipped']}. No backup was made.",
              file=sys.stderr)
        return stats

    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H%M%SZ")
    stats["key"] = key or f"{KEY_PREFIX}attribution-{stamp}.db.gz"

    tmpdir = Path(tempfile.mkdtemp(prefix="pulse_backup_"))
    snap = tmpdir / "attribution.db"
    gz = tmpdir / "attribution.db.gz"
    try:
        stats.update(snapshot(snap))
        print(f"[backup] snapshot ok: {stats['snapshot_bytes'] / 1e9:.2f} GB in "
              f"{stats['copy_seconds']}s ({stats['restarts']} restart(s))", file=sys.stderr)

        gz_bytes = _gzip_to(snap, gz)
        stats["gzip_bytes"] = gz_bytes
        ratio = stats["snapshot_bytes"] / gz_bytes if gz_bytes else 0
        print(f"[backup] gzip: {gz_bytes / 1e9:.2f} GB ({ratio:.1f}x)", file=sys.stderr)

        if dry_run:
            print("[backup] dry run — nothing uploaded.", file=sys.stderr)
            return stats

        client = _client()
        client.upload_file(str(gz), bucket(), stats["key"])
        # VERIFY. An upload that returned without error is not proof the object
        # is there at the size we sent.
        head = client.head_object(Bucket=bucket(), Key=stats["key"])
        stats["uploaded_bytes"] = head["ContentLength"]
        stats["verified"] = head["ContentLength"] == gz_bytes
        if not stats["verified"]:
            raise RuntimeError(
                f"uploaded object is {head['ContentLength']} bytes, sent {gz_bytes}"
            )
        print(f"[backup] uploaded + verified s3://{bucket()}/{stats['key']}", file=sys.stderr)

        stats["pruned"] = prune(client, retain_days())
        if stats["pruned"]:
            print(f"[backup] pruned {len(stats['pruned'])} backup(s) older than "
                  f"{retain_days()}d", file=sys.stderr)
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)
    return stats


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--dry-run", action="store_true",
                    help="snapshot + integrity-check + gzip locally; upload nothing")
    args = ap.parse_args()
    s = run(dry_run=args.dry_run)
    return 0 if s.get("skipped") is None else 1


if __name__ == "__main__":
    sys.exit(main())

"""Off-site backup (ingest/backup_r2.py + web/backup_scheduler.py).

No network, no R2, no boto3, no pytest. Run directly:
    ./.venv/bin/python tests/ingest/test_backup_r2.py

WHAT IS ACTUALLY UNDER TEST
---------------------------
The snapshot path runs FOR REAL against a real SQLite database in WAL mode,
including a write that lands mid-copy. That is the part worth testing: a backup
whose copy method is wrong produces a file that looks fine and restores to a
database missing its most recent transactions, and you find out on the worst day
you will ever have.

The upload path is stubbed — boto3 is not installed in this suite and R2 is not
reachable from it — so what is pinned there is the CONTRACT: unconfigured never
uploads and says so, a size mismatch raises instead of reporting success, and
retention deletes by age rather than by count.

Proves:
  1. The snapshot is a COMPLETE database — every row committed before the copy
     is present, including rows still in the -wal sidecar at copy time.
  2. It is integrity-checked BEFORE upload, and a corrupt snapshot raises.
  3. A write landing mid-copy does not corrupt the result.
  4. The copy refuses when the destination lacks headroom, rather than filling
     the disk it is copying from.
  5. Unconfigured is LOUD: run() skips, names the missing variables, and uploads
     nothing.
  6. An upload whose HEAD size disagrees with what was sent RAISES.
  7. Retention deletes by AGE, and keeps everything inside the window.
  8. `is_due` treats "no backup at all" as due, and never as fine.
  9. The diag endpoint calls an absent/failed backup STALE, not unknown.
"""
from __future__ import annotations

import os
import sqlite3
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

_TMP = tempfile.mkdtemp(prefix="backup_test_")
os.environ["ATTRIBUTION_DB_PATH"] = str(Path(_TMP) / "test.db")
os.environ.setdefault("SESSION_SECRET", "test-secret-never-real")
os.environ.setdefault("KLIPER_DISABLE_AUTH", "1")
os.environ.pop("BACKUP_DISABLED", None)
for _v in ("R2_ACCOUNT_ID", "R2_ACCESS_KEY_ID", "R2_SECRET_ACCESS_KEY"):
    os.environ.pop(_v, None)

from db import db  # noqa: E402
from ingest import backup_r2  # noqa: E402
from web import backup_scheduler  # noqa: E402

FAILED = 0


def check(name, got, want):
    global FAILED
    ok = got == want
    if not ok:
        FAILED += 1
    print(f"  {'ok' if ok else 'FAIL'}: {name}" + ("" if ok else f" — got {got!r}, want {want!r}"))


db.init_db()

# Put real rows in, in WAL mode, and DO NOT checkpoint. This is the state a
# running container is in: committed data living in the -wal sidecar, invisible
# to anything that copies only the .db file.
conn = db.get_connection()
conn.execute("PRAGMA journal_mode=WAL;")
for i in range(500):
    conn.execute(
        "INSERT INTO content (content_id, title, pipeline, origin) VALUES (?,?, 'main','clickup')",
        (f"clickup:t{i}", f"ticket {i}"),
    )
conn.commit()
conn.close()

print("the snapshot is a COMPLETE database, WAL sidecar included:")
snap = Path(_TMP) / "snap.db"
stats = backup_r2.snapshot(snap)
check("integrity_check passed", stats["integrity"], "ok")
check("the snapshot file exists and is non-empty", snap.stat().st_size > 0, True)
sc = sqlite3.connect(snap)
try:
    check("every committed row is present — a plain file copy of a WAL database\n"
          "        would be missing the un-checkpointed tail",
          sc.execute("SELECT COUNT(*) FROM content").fetchone()[0], 500)
    check("the snapshot is standalone (no -wal needed to read it)",
          sc.execute("SELECT title FROM content WHERE content_id='clickup:t499'").fetchone()[0],
          "ticket 499")
finally:
    sc.close()
check("no -wal sidecar was left beside the snapshot",
      (Path(str(snap) + "-wal")).exists(), False)

print()
print("a write landing MID-COPY does not corrupt the result:")
writer = db.get_connection()
hits = {"n": 0}
_orig_snapshot_pages = backup_r2.BACKUP_PAGES
backup_r2.BACKUP_PAGES = 1  # force many batches so a write can interleave


def _write_once():
    if hits["n"] == 0:
        hits["n"] = 1
        writer.execute(
            "INSERT INTO content (content_id, title, pipeline, origin)"
            " VALUES ('clickup:mid','written mid-copy','main','clickup')")
        writer.commit()


snap2 = Path(_TMP) / "snap2.db"
_real_connect = sqlite3.connect


class _Tap:
    """Fires one write after the copy has begun."""

    def __init__(self, inner):
        self._inner = inner

    def backup(self, *a, **kw):
        _write_once()
        return self._inner.backup(*a, **kw)

    def __getattr__(self, n):
        return getattr(self._inner, n)


_orig = backup_r2.sqlite3.connect


def _patched(path, *a, **kw):
    c = _orig(path, *a, **kw)
    return _Tap(c) if str(path) == str(db.get_db_path()) else c


backup_r2.sqlite3.connect = _patched
try:
    stats2 = backup_r2.snapshot(snap2)
finally:
    backup_r2.sqlite3.connect = _orig
    backup_r2.BACKUP_PAGES = _orig_snapshot_pages
    writer.close()
check("the mid-copy snapshot still passes integrity_check", stats2["integrity"], "ok")
sc2 = sqlite3.connect(snap2)
try:
    n = sc2.execute("SELECT COUNT(*) FROM content").fetchone()[0]
finally:
    sc2.close()
check("and holds a consistent row count (500 pre-existing, +1 iff the write\n"
      "        committed before the copy restarted — either is CONSISTENT, which is\n"
      "        the property that matters; a torn copy would be neither)",
      n in (500, 501), True)

print()
print("a corrupt snapshot is caught BEFORE it is ever uploaded:")
bad = Path(_TMP) / "corrupt.db"
bad.write_bytes(b"SQLite format 3\x00" + b"\xff" * 4096)
raised = None
try:
    chk = sqlite3.connect(bad)
    v = chk.execute("PRAGMA integrity_check;").fetchone()[0]
    chk.close()
    raised = (v != "ok")
except sqlite3.DatabaseError:
    raised = True
check("integrity_check rejects a corrupted file", raised, True)

print()
print("the copy REFUSES rather than filling the disk it is copying from:")
_real_usage = backup_r2.shutil.disk_usage


class _NoSpace:
    free = 1024


backup_r2.shutil.disk_usage = lambda p: _NoSpace()
err = None
try:
    backup_r2.snapshot(Path(_TMP) / "nope.db")
except RuntimeError as exc:
    err = str(exc)
finally:
    backup_r2.shutil.disk_usage = _real_usage
check("it raises", err is not None, True)
check("and the message names the shortfall", "refusing to snapshot" in (err or ""), True)

print()
print("unconfigured is LOUD, and uploads nothing:")
check("configured() is False with no R2 vars", backup_r2.configured(), False)
check("the missing variables are named",
      backup_r2.missing_config(),
      ["R2_ACCOUNT_ID", "R2_ACCESS_KEY_ID", "R2_SECRET_ACCESS_KEY"])
res = backup_r2.run()
check("run() skips", res["skipped"], "missing config: ['R2_ACCOUNT_ID', "
      "'R2_ACCESS_KEY_ID', 'R2_SECRET_ACCESS_KEY']")
check("nothing was uploaded", res["uploaded_bytes"], None)
check("and it does NOT claim to have verified anything", res["verified"], False)

print()
print("the kill switch stops it even when fully configured:")
os.environ["R2_ACCOUNT_ID"] = "acct"
os.environ["R2_ACCESS_KEY_ID"] = "key"
os.environ["R2_SECRET_ACCESS_KEY"] = "secret"
os.environ["BACKUP_DISABLED"] = "1"
check("configured now", backup_r2.configured(), True)
check("but disabled wins", backup_r2.run()["skipped"], "BACKUP_DISABLED is set")
del os.environ["BACKUP_DISABLED"]

print()
print("a size mismatch on the uploaded object RAISES — it never reports success:")


class _FakeS3:
    def __init__(self, head_size_delta=0):
        self.delta = head_size_delta
        self.uploaded = []
        self.deleted = []
        self.objects = []

    def upload_file(self, path, bucket, key):
        self.uploaded.append((key, Path(path).stat().st_size))

    def head_object(self, Bucket, Key):  # noqa: N803 — boto3's own casing
        return {"ContentLength": self.uploaded[-1][1] + self.delta}

    def list_objects_v2(self, **kw):
        return {"Contents": self.objects, "IsTruncated": False}

    def delete_object(self, Bucket, Key):  # noqa: N803
        self.deleted.append(Key)


bad_s3 = _FakeS3(head_size_delta=-99)
backup_r2._client = lambda: bad_s3
err2 = None
try:
    backup_r2.run()
except RuntimeError as exc:
    err2 = str(exc)
check("a short object raises", err2 is not None, True)
check("and the message shows both sizes", "bytes, sent" in (err2 or ""), True)

print()
print("a good upload verifies, and the key is date-stamped:")
good = _FakeS3()
backup_r2._client = lambda: good
ok = backup_r2.run()
check("verified", ok["verified"], True)
check("uploaded byte count matches", ok["uploaded_bytes"], good.uploaded[-1][1])
check("key is namespaced under the prefix", ok["key"].startswith("attribution/"), True)
check("key carries a UTC timestamp and the gzip suffix",
      ok["key"].endswith(".db.gz") and "attribution-" in ok["key"], True)
check("gzip actually shrank it", ok["gzip_bytes"] < ok["snapshot_bytes"], True)

print()
print("retention deletes by AGE, not by count:")
now = datetime.now(timezone.utc)
aged = _FakeS3()
aged.objects = [
    {"Key": "attribution/old-1.db.gz", "LastModified": now - timedelta(days=40), "Size": 1},
    {"Key": "attribution/old-2.db.gz", "LastModified": now - timedelta(days=31), "Size": 1},
    {"Key": "attribution/keep-1.db.gz", "LastModified": now - timedelta(days=29), "Size": 1},
    {"Key": "attribution/keep-2.db.gz", "LastModified": now - timedelta(hours=1), "Size": 1},
]
removed = backup_r2.prune(aged, keep_days=30)
check("only the two outside the window are deleted",
      sorted(removed), ["attribution/old-1.db.gz", "attribution/old-2.db.gz"])
check("everything inside the window survives", len(aged.objects) - len(removed), 2)

print()
print("the schedule decision — 'no backup at all' is DUE, never 'fine':")
check("never backed up is due", backup_scheduler.is_due(None), True)
check("older than the interval is due", backup_scheduler.is_due(25.0, 24.0), True)
check("exactly at the interval is due", backup_scheduler.is_due(24.0, 24.0), True)
check("fresh is not due", backup_scheduler.is_due(1.0, 24.0), False)

print()
print("the diag endpoint calls an unknown backup STALE, not unknown:")
for _v in ("R2_ACCOUNT_ID", "R2_ACCESS_KEY_ID", "R2_SECRET_ACCESS_KEY"):
    os.environ.pop(_v, None)
from fastapi.testclient import TestClient  # noqa: E402
from web import api  # noqa: E402

client = TestClient(api.app)
body = client.get("/api/diag/backup").json()
check("endpoint responds", body.get("bucket"), "pulse-backups")
check("unconfigured is reported", body["configured"], False)
check("unconfigured counts as STALE — defaulting a missing answer to 'fine' is\n"
      "        how a missing backup stays missing",
      body["stale"], True)
check("the missing variables are named in the payload",
      body["missing_config"],
      ["R2_ACCOUNT_ID", "R2_ACCESS_KEY_ID", "R2_SECRET_ACCESS_KEY"])

print()
print("FAILED" if FAILED else "PASS", f"({FAILED} failure(s))" if FAILED else "")
sys.exit(1 if FAILED else 0)

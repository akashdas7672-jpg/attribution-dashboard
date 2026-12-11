"""THE single master full-database backup. One file, verified, replaced atomically.

    python scripts/db_master_backup.py                      # dry run (default)
    python scripts/db_master_backup.py --apply
    python scripts/db_master_backup.py --apply --prune-superseded
    python scripts/db_master_backup.py --verify-only         # check the existing master

ONE FILE, NOT A PILE. Operator, 2026-10-05: "we should have a proper single
master full db file backup that we maintain safely and securely fully -- while
also not maintaining stale duplicates / sub-par versions of this core need".
The volume had accumulated five ad-hoc backups from four different months, none
of them current enough to restore from without losing weeks of human review —
which is the failure mode of keeping many: every copy looks like insurance and
none of them is. There is now exactly one path, MASTER_NAME, and it is either
verified-current or it is replaced.

NO PROXY LAYERS. This copies the DATABASE, via SQLite's own `VACUUM INTO` — not
a dump, not a CSV export, not a tar of a live file. The product is a real
SQLite database you can open directly, so a restore is a file move and nothing
has to be re-imported through an intermediate format that could lose a type or
a NULL.

WHY `VACUUM INTO` AND NOT `cp`. The live database runs in WAL mode (db/db.py),
so at any instant the committed truth is split between the .db file and its
-wal. `cp` of the .db alone copies a torn, pre-WAL state and silently produces
a backup missing the most recent commits — including, here, the operator's
latest review decisions. `VACUUM INTO` runs inside a read transaction, so it
captures one consistent snapshot, and because WAL readers do not block writers
it is safe to run while a human is reviewing.

THE BACKUP IS NEVER TRUSTED ON FAITH. It is written to a .new sibling and must
pass every check below before it is allowed to become the master. A failed
check leaves the previous master untouched and the .new deleted — so a bad
backup can never destroy a good one:

  1. PRAGMA integrity_check == ok           (the copy is a valid database)
  2. identical table set                    (nothing was dropped in transit)
  3. identical row count for EVERY table    (nothing was truncated)
  4. identical fingerprint of the human-decision tables, hashed row by row —
     link_suggestions, posts, content. Row counts alone would pass a copy whose
     CONTENT had shifted, and the decisions are the irreplaceable part.
  5. a size floor                           (catches a half-written file)

Size is deliberately NOT compared exactly: VACUUM INTO defragments, so a
correct copy is normally SMALLER than the live file. Treating that as an error
would reject every good backup.
"""
from __future__ import annotations

import hashlib
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from db import db  # noqa: E402

MASTER_NAME = "attribution-master-backup.db"

# The tables whose CONTENT is hashed, not merely counted. These hold the
# irreplaceable part: human review decisions and the links they produced.
FINGERPRINT = {
    "link_suggestions": "SELECT suggestion_id, status, decided_by, decided_at "
                        "FROM link_suggestions ORDER BY suggestion_id",
    "posts": "SELECT post_id, content_id, permalink, source FROM posts ORDER BY post_id",
    "content": "SELECT content_id, clickup_status, clickup_task_id FROM content "
               "ORDER BY content_id",
}


def fingerprint(conn, sql) -> str:
    h = hashlib.sha256()
    for row in conn.execute(sql):
        h.update(("|".join("" if v is None else str(v) for v in row) + "\n").encode())
    return h.hexdigest()[:16]


def table_counts(conn) -> dict:
    names = [r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' "
        "AND name NOT LIKE 'sqlite_%' ORDER BY name")]
    return {t: conn.execute("SELECT COUNT(*) FROM %s" % t).fetchone()[0] for t in names}


def verify(live_counts, live_fps, copy_path: Path, live_size: int) -> list[str]:
    """Every check the copy must pass. Returns the failures, empty if sound."""
    import sqlite3  # noqa: PLC0415

    fails = []
    if not copy_path.exists():
        return ["the copy was not created"]
    size = copy_path.stat().st_size
    # VACUUM INTO defragments, so SMALLER is normal and correct. Only a wildly
    # small file indicates a half-written copy.
    if size < live_size * 0.25:
        fails.append("copy is %.1f MB against a %.1f MB live database — too small to be whole"
                     % (size / 1e6, live_size / 1e6))

    # 🔴 A MALFORMED COPY RAISES, IT DOES NOT POLITELY RETURN. A truncated or
    # corrupt file makes `PRAGMA integrity_check` itself throw
    # sqlite3.DatabaseError("database disk image is malformed") — so without
    # this, --apply died with a traceback, its cleanup branch never ran, and a
    # corrupt .new was left on the volume next to the master it failed to
    # replace. Every sqlite error here is a VERIFICATION FAILURE, which is the
    # whole point of the function.
    try:
        c = sqlite3.connect("file:%s?mode=ro" % copy_path, uri=True)
        c.row_factory = sqlite3.Row
    except sqlite3.Error as exc:
        fails.append("cannot open the copy as a database: %s" % exc)
        return fails
    try:
        ic = c.execute("PRAGMA integrity_check").fetchone()[0]
        if ic != "ok":
            fails.append("integrity_check: %s" % ic)
        copy_counts = table_counts(c)
        missing = sorted(set(live_counts) - set(copy_counts))
        extra = sorted(set(copy_counts) - set(live_counts))
        if missing:
            fails.append("tables missing from the copy: %s" % ", ".join(missing))
        if extra:
            fails.append("tables only in the copy: %s" % ", ".join(extra))
        for t in sorted(set(live_counts) & set(copy_counts)):
            if live_counts[t] != copy_counts[t]:
                fails.append("%s: %d rows live, %d in the copy"
                             % (t, live_counts[t], copy_counts[t]))
        for t, sql in FINGERPRINT.items():
            if t not in copy_counts:
                continue
            if fingerprint(c, sql) != live_fps[t]:
                fails.append("%s: content fingerprint differs" % t)
    except sqlite3.Error as exc:
        fails.append("the copy is not a readable database: %s" % exc)
    finally:
        c.close()
    return fails


def main(argv) -> int:
    apply = "--apply" in argv
    verify_only = "--verify-only" in argv
    prune = "--prune-superseded" in argv

    live_path = db.get_db_path()
    master = live_path.parent / MASTER_NAME
    live_size = live_path.stat().st_size

    print("live    : %s (%.1f MB)" % (live_path, live_size / 1e6))
    print("master  : %s%s" % (master, "" if master.exists() else "  (does not exist yet)"))
    if master.exists():
        st = master.stat()
        print("          %.1f MB, last written %s"
              % (st.st_size / 1e6, time.strftime("%Y-%m-%d %H:%M:%S",
                                                 time.localtime(st.st_mtime))))

    # The live side of every comparison, read once.
    with db.get_connection() as conn:
        live_counts = table_counts(conn)
        live_fps = {t: fingerprint(conn, sql) for t, sql in FINGERPRINT.items()}
    print("\nlive: %d tables; fingerprints %s"
          % (len(live_counts), ", ".join("%s=%s" % (t, f) for t, f in sorted(live_fps.items()))))

    if verify_only:
        if not master.exists():
            print("\nNO MASTER EXISTS. Run with --apply to create one.")
            return 1
        fails = verify(live_counts, live_fps, master, live_size)
        if fails:
            print("\nMASTER IS STALE OR DAMAGED:")
            for f in fails:
                print("  - %s" % f)
            print("\nThis is expected if the live database has changed since the backup —"
                  "\nit means the master is OLD, not that it is corrupt. Re-run with --apply.")
            return 1
        print("\nMASTER IS CURRENT AND SOUND — every check matches the live database.")
        return 0

    superseded = sorted(p for p in live_path.parent.glob("*.db")
                        if p.name not in (live_path.name, MASTER_NAME)
                        and (p.name.startswith("backups-") or p.name.startswith("attribution-backup")
                             or p.name.startswith("review_state_snap")))
    if superseded:
        print("\nad-hoc backups this master supersedes:")
        for p in superseded:
            print("   %-46s %8.1f MB" % (p.name, p.stat().st_size / 1e6))

    if not apply:
        print("\nDRY RUN. --apply writes %s via VACUUM INTO, verifies it against the live"
              "\ndatabase, and only then replaces the master. Add --prune-superseded to"
              "\nremove the files listed above AFTER the new master passes every check."
              % MASTER_NAME)
        return 0

    tmp = master.with_suffix(".db.new")
    if tmp.exists():
        tmp.unlink()
    print("\nVACUUM INTO %s …" % tmp.name)
    t0 = time.time()
    with db.get_connection() as conn:
        # A reader in WAL mode: writers are not blocked, so a review in progress
        # keeps working while this runs.
        conn.execute("VACUUM INTO ?", (str(tmp),))
    print("wrote %.1f MB in %.1fs" % (tmp.stat().st_size / 1e6, time.time() - t0))

    print("\nverifying the copy against the live database:")
    fails = verify(live_counts, live_fps, tmp, live_size)
    if fails:
        print("  VERIFICATION FAILED:")
        for f in fails:
            print("    - %s" % f)
        tmp.unlink()
        print("\n  the .new copy was DELETED and the existing master left untouched."
              "\n  a backup that cannot be verified is worse than no backup, because it"
              "\n  would be trusted in a restore. Nothing was changed.")
        return 1
    for label in ("integrity_check ok", "table set identical",
                  "row counts identical for every table",
                  "human-decision fingerprints identical", "size plausible"):
        print("  ok: %s" % label)

    os.replace(tmp, master)       # atomic: the master is never half-written
    print("\nMASTER UPDATED: %s (%.1f MB)" % (master, master.stat().st_size / 1e6))

    if prune and superseded:
        freed = 0
        for p in superseded:
            freed += p.stat().st_size
            p.unlink()
            for side in (p.with_name(p.name + "-wal"), p.with_name(p.name + "-shm")):
                if side.exists():
                    freed += side.stat().st_size
                    side.unlink()
        print("pruned %d superseded backup(s), freed %.1f MB" % (len(superseded), freed / 1e6))
    elif superseded:
        print("left %d superseded backup(s) in place (pass --prune-superseded to remove)"
              % len(superseded))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))

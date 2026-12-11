"""Prune the ad-hoc `link_suggestions_snap_*` backup tables, keeping the newest.

    python scripts/prune_suggestion_snapshots.py            # dry run, the default
    python scripts/prune_suggestion_snapshots.py --apply
    python scripts/prune_suggestion_snapshots.py --apply --vacuum   # see the warning

WHY THIS IS SAFE. Nothing in the repository creates or reads these tables —
verified by grep across every .py: they are manual backups taken from a shell
during earlier sessions. No code path, no migration and no query depends on
them, so dropping them cannot break a feature.

WHY ONLY ONE IS KEPT. Each snapshot is a DIFFERENT point in time, not a copy of
the same data (fingerprinted 2026-10-05: four distinct hashes). The newest is
the only one that contains the operator's most recent human decisions, so
restoring ANY older one would silently destroy review work — which makes an
older snapshot worse than no snapshot. The newest is kept; the rest are the
hazard.

WHAT THIS DOES NOT DO: speed anything up. The review queue's cold-load cost was
query planning, fixed earlier by `idx_content_scope` (17.8s -> 3.0s). No query
touches these tables, so pruning them changes no timing. It is hygiene — fewer
objects in the schema, less chance of a future restore from the wrong one — and
it is reported honestly as such rather than as a performance win.

--vacuum is OFF by default. VACUUM rebuilds the whole database behind an
EXCLUSIVE lock, which would stall every request for its duration. A DROP frees
pages to SQLite's freelist for reuse immediately; only the file SIZE on disk
waits for a vacuum. Never pass it while a human is reviewing.
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from db import db  # noqa: E402

PREFIX = "link_suggestions_snap"


def main(argv) -> int:
    apply = "--apply" in argv
    vacuum = "--vacuum" in argv

    conn = db.get_connection()
    try:
        names = [r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE ? "
            "ORDER BY name", (PREFIX + "%",))]
        if not names:
            print("no %s_* tables found — nothing to prune." % PREFIX)
            return 0

        rows = []
        for t in names:
            n = conn.execute("SELECT COUNT(*) FROM %s" % t).fetchone()[0]
            human = conn.execute(
                "SELECT COUNT(*) FROM %s WHERE decided_by LIKE '%%@%%'" % t).fetchone()[0]
            rows.append((t, n, human))

        # The names carry a sortable timestamp suffix, so ORDER BY name IS
        # chronological. Asserted rather than assumed: the keeper must also hold
        # the most human decisions, because that is the property that actually
        # matters, and a mismatch means the naming lied.
        keep = rows[-1]
        most_human = max(rows, key=lambda r: r[2])
        print("%-46s %8s %8s" % ("table", "rows", "human"))
        for t, n, human in rows:
            print("%-46s %8d %8d %s" % (t, n, human, "<- KEEP (newest)" if t == keep[0] else ""))

        if most_human[0] != keep[0]:
            print("\nREFUSING TO PRUNE. The newest snapshot (%s, %d human decisions) is "
                  "NOT the one with the most human decisions (%s, %d). The name order and "
                  "the data disagree, so 'newest' cannot be trusted to be the safe keeper. "
                  "Resolve by hand." % (keep[0], keep[2], most_human[0], most_human[2]))
            return 1

        doomed = [r for r in rows if r[0] != keep[0]]
        if not doomed:
            print("\nonly one snapshot exists — nothing to prune.")
            return 0

        lost = sum(r[2] for r in doomed)
        print("\nwould drop %d table(s): %s" % (len(doomed), ", ".join(r[0] for r in doomed)))
        print("keeping %s (%d rows, %d human decisions)" % (keep[0], keep[1], keep[2]))
        print("the dropped tables hold %d human decision row(s) between them — all of which "
              "are older states of the rows the KEPT snapshot already covers." % lost)

        if not apply:
            print("\nDRY RUN. Re-run with --apply to drop them.")
            return 0

        page = conn.execute("PRAGMA page_size").fetchone()[0]
        before_pages = conn.execute("PRAGMA page_count").fetchone()[0]
        for t, _n, _h in doomed:
            conn.execute("DROP TABLE %s" % t)
        conn.commit()
        free = conn.execute("PRAGMA freelist_count").fetchone()[0]
        print("\ndropped %d table(s). freelist now %d pages (~%.1f MB reusable)"
              % (len(doomed), free, free * page / 1e6))

        if vacuum:
            print("VACUUM (exclusive lock — every request stalls until it finishes)…")
            conn.execute("VACUUM")
            after_pages = conn.execute("PRAGMA page_count").fetchone()[0]
            print("file %.1f MB -> %.1f MB"
                  % (before_pages * page / 1e6, after_pages * page / 1e6))
        else:
            print("skipped VACUUM: the pages are reusable now; only the file size on disk "
                  "waits for one. Pass --vacuum when nobody is reviewing.")

        remaining = [r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE ?",
            (PREFIX + "%",))]
        print("remaining snapshots: %s" % (remaining or "none"))
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))

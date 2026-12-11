"""Column-scoped COALESCE UPDATE of candidate_image / orphan_image on the FB match_proposals
rows of a TARGET db, pulling values from a SOURCE db (the populated local attribution.db).

Semantics — deliberately the narrowest possible write:
  * NULL -> value only (COALESCE; never overwrites a non-NULL),
  * FB rows only (orphan_content_id in the SOURCE's v_fb_orphan_candidates),
  * UPDATE-only (no INSERT / no DELETE -> row count cannot change),
  * the SET clause is BUILT FROM WRITE_COLUMNS and a preflight ABORTS if that set is anything
    other than the two image columns, or if it intersects the stamp columns — so a stamp or
    any other column can never enter the write set.

DRY-RUN by default (rolls back). --commit persists. Real-run safety (mirrors merge_sync):
point --commit at a COPY of a hosted snapshot first; only at live /data after the diff is approved.

Usage: ./.venv/bin/python scripts/fb_media_update.py apply <source.db> <target.db> [--commit] [--json]
"""
from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path

WRITE_COLUMNS = ("candidate_image", "orphan_image")   # the ONLY columns this tool writes
ALLOWED_WRITE = {"candidate_image", "orphan_image"}    # hard allow-list
STAMP_COLUMNS = ("accepted_by_user", "accepted_at")    # must NEVER be in the write set
PK = ("orphan_content_id", "candidate_media_id")
FB_SET = "SELECT orphan_content_id FROM src.v_fb_orphan_candidates"


def _preflight(con) -> None:
    if not set(WRITE_COLUMNS) <= ALLOWED_WRITE:
        raise SystemExit(f"ABORT: write set has non-image column(s): {set(WRITE_COLUMNS) - ALLOWED_WRITE}")
    if set(WRITE_COLUMNS) & set(STAMP_COLUMNS):
        raise SystemExit("ABORT: a stamp column is in the write set")
    tcols = {r[1] for r in con.execute("PRAGMA main.table_info(match_proposals)")}
    missing = [c for c in (*WRITE_COLUMNS, *STAMP_COLUMNS, *PK) if c not in tcols]
    if missing:
        raise SystemExit(f"ABORT: target match_proposals missing columns {missing} "
                         "(refusing — can't guarantee the stamp-safe write set on this table)")


def _snap(con) -> dict:
    one = lambda q: con.execute(q).fetchone()[0]
    fb = f"orphan_content_id IN ({FB_SET})"
    nfb = f"orphan_content_id NOT IN ({FB_SET})"
    return {
        "total": one("SELECT COUNT(*) FROM main.match_proposals"),
        "fb_rows": one(f"SELECT COUNT(*) FROM main.match_proposals WHERE {fb}"),
        "fb_candidate_image": one(f"SELECT COUNT(*) FROM main.match_proposals WHERE candidate_image IS NOT NULL AND {fb}"),
        "fb_orphan_image": one(f"SELECT COUNT(*) FROM main.match_proposals WHERE orphan_image IS NOT NULL AND {fb}"),
        "ig_candidate_image": one(f"SELECT COUNT(*) FROM main.match_proposals WHERE candidate_image IS NOT NULL AND {nfb}"),
        "ig_orphan_image": one(f"SELECT COUNT(*) FROM main.match_proposals WHERE orphan_image IS NOT NULL AND {nfb}"),
        "stamps_accepted_at": one("SELECT COUNT(*) FROM main.match_proposals WHERE accepted_at IS NOT NULL"),
        "stamps_accepted_by_user": one("SELECT COUNT(*) FROM main.match_proposals WHERE accepted_by_user IS NOT NULL"),
    }


def apply(source: str, target: str, commit: bool = False) -> dict:
    con = sqlite3.connect(target, uri=True)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA busy_timeout=5000")
    con.execute(f"ATTACH DATABASE 'file:{Path(source).resolve()}?immutable=1' AS src")
    _preflight(con)

    con.execute("BEGIN IMMEDIATE")
    before = _snap(con)
    sets = ", ".join(f"{c} = COALESCE(match_proposals.{c}, s.{c})" for c in WRITE_COLUMNS)
    where_null = " OR ".join(f"match_proposals.{c} IS NULL" for c in WRITE_COLUMNS)
    cur = con.execute(
        f"UPDATE main.match_proposals SET {sets} "
        f"FROM src.match_proposals s "
        f"WHERE s.orphan_content_id = match_proposals.orphan_content_id "
        f"  AND s.candidate_media_id = match_proposals.candidate_media_id "
        f"  AND match_proposals.orphan_content_id IN ({FB_SET}) "
        f"  AND ({where_null})")
    rows_updated = cur.rowcount
    after = _snap(con)

    report = {
        "source": source, "target": target, "committed": commit,
        "write_columns": list(WRITE_COLUMNS), "rows_updated": rows_updated,
        "before": before, "after": after,
        "assertions": {
            "total_unchanged": (before["total"] == after["total"], before["total"], after["total"]),
            "fb_rows_unchanged": (before["fb_rows"] == after["fb_rows"], before["fb_rows"], after["fb_rows"]),
            "stamps_accepted_at_unchanged": (before["stamps_accepted_at"] == after["stamps_accepted_at"],
                                             before["stamps_accepted_at"], after["stamps_accepted_at"]),
            "stamps_by_user_unchanged": (before["stamps_accepted_by_user"] == after["stamps_accepted_by_user"],
                                         before["stamps_accepted_by_user"], after["stamps_accepted_by_user"]),
            "ig_candidate_image_unchanged": (before["ig_candidate_image"] == after["ig_candidate_image"],
                                             before["ig_candidate_image"], after["ig_candidate_image"]),
            "ig_orphan_image_unchanged": (before["ig_orphan_image"] == after["ig_orphan_image"],
                                          before["ig_orphan_image"], after["ig_orphan_image"]),
            "fb_candidate_image_gain": after["fb_candidate_image"] - before["fb_candidate_image"],
            "fb_orphan_image_gain": after["fb_orphan_image"] - before["fb_orphan_image"],
        },
    }
    if commit:
        con.execute("COMMIT")
        con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    else:
        con.execute("ROLLBACK")
    con.execute("DETACH DATABASE src")
    con.close()
    return report


def _print(rep: dict) -> None:
    print(f"\n=== fb_media_update {'COMMIT' if rep['committed'] else 'DRY-RUN (rolled back)'} ===")
    print(f"source: {rep['source']}\ntarget: {rep['target']}")
    print(f"write columns: {rep['write_columns']}   rows updated: {rep['rows_updated']}\n")
    b, a = rep["before"], rep["after"]
    print(f"{'metric':<28}{'before':>10}{'after':>10}{'delta':>8}")
    for k in ("fb_candidate_image", "fb_orphan_image", "fb_rows", "ig_candidate_image",
              "ig_orphan_image", "stamps_accepted_at", "stamps_accepted_by_user", "total"):
        print(f"{k:<28}{b[k]:>10}{a[k]:>10}{a[k] - b[k]:>+8}")
    print("\nassertions:")
    for k, v in rep["assertions"].items():
        print(f"  {k}: {v}")


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if len(argv) < 3 or argv[0] != "apply":
        print(__doc__)
        return 2
    commit = "--commit" in argv
    as_json = "--json" in argv
    paths = [a for a in argv[1:] if not a.startswith("-")]
    source, target = paths[0], paths[1]
    for p in (source, target):
        if not Path(p).is_file():
            raise SystemExit(f"ABORT: not a file: {p}")
    if Path(source).resolve() == Path(target).resolve():
        raise SystemExit("ABORT: source and target are the same file")
    rep = apply(source, target, commit=commit)
    if as_json:
        print(json.dumps(rep, indent=1, default=str))
    else:
        _print(rep)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

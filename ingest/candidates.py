"""Per-orphan Sprout candidate inventory (Sprout-only; no Meta). Pure derive over the DB.

The derivation lives in the v_orphan_candidates VIEW (db/schema.sql): for each IG "orphan"
(IG-titled main-pipeline content with a Drive link but no matched post) it windows the
Sprout posts that could be its published self —
  * same platform (platform-aware, from content.platform),
  * a MAIN handle, classified by handle STRING (NOT handle_type — sprout.py marks every
    sprout post handle_type='alt', so the string is the only signal),
  * published within [date_done - 1 day, date_done + 14 days],
  * INSTAGRAM_STORY excluded (ephemeral + non-matchable; orphans are feed content),
carrying permalink, native IG media id (the igmed:<id> suffix stored as native_post_id),
published_at, and post_type.

This module is the access + verification layer over that view. No external calls; no writes
beyond db.init_db() creating the view if a pre-view database is opened.

Usage:
  python ingest/candidates.py                # print the verification summary
  python ingest/candidates.py <content_id>   # list one orphan's candidate posts
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from db import db                                  # noqa: E402
from ingest.backfill_content import IG_ORPHAN_WHERE  # noqa: E402  (single source for "IG orphan")

# The @founderhq MAIN account handle string(s). Classified by handle STRING — NOT handle_type,
# which sprout.py sets to 'alt' on every sprout post. MUST stay in sync with the IN(...) list
# in v_orphan_candidates (db/schema.sql). Lowercased for case-insensitive comparison.
MAIN_HANDLES = ("founder pr-i-me",)

CANDIDATE_COLUMNS = (
    "candidate_post_id, candidate_permalink, candidate_native_media_id, "
    "candidate_published_at, candidate_post_type, candidate_handle"
)


def candidates_for(conn, content_id):
    """All candidate posts for one orphan content_id, oldest first."""
    return conn.execute(
        f"SELECT {CANDIDATE_COLUMNS} FROM v_orphan_candidates "
        "WHERE orphan_content_id = ? ORDER BY candidate_published_at",
        (content_id,),
    ).fetchall()


def summary(conn) -> dict:
    """Verification stats tying the inventory back to the recon orphan count (434)."""
    def scalar(sql):
        return conn.execute(sql).fetchone()[0]

    total = scalar(f"SELECT COUNT(*) FROM content WHERE {IG_ORPHAN_WHERE}")
    with_dd = scalar(f"SELECT COUNT(*) FROM content WHERE {IG_ORPHAN_WHERE} AND date_done IS NOT NULL")
    with_plat = scalar(f"SELECT COUNT(*) FROM content WHERE {IG_ORPHAN_WHERE} AND platform IS NOT NULL")
    windowable = scalar(
        f"SELECT COUNT(*) FROM content WHERE {IG_ORPHAN_WHERE} "
        "AND date_done IS NOT NULL AND platform IS NOT NULL"
    )
    with_cand = scalar("SELECT COUNT(DISTINCT orphan_content_id) FROM v_orphan_candidates")
    rows = scalar("SELECT COUNT(*) FROM v_orphan_candidates")
    per = conn.execute(
        "SELECT MIN(n), ROUND(AVG(n), 1), MAX(n) FROM "
        "(SELECT COUNT(*) n FROM v_orphan_candidates GROUP BY orphan_content_id)"
    ).fetchone()
    by_type = conn.execute(
        "SELECT candidate_post_type, COUNT(*) n FROM v_orphan_candidates "
        "GROUP BY candidate_post_type ORDER BY n DESC"
    ).fetchall()
    by_asset = conn.execute(
        "SELECT orphan_asset_type, COUNT(DISTINCT orphan_content_id) orphans, COUNT(*) cands "
        "FROM v_orphan_candidates GROUP BY orphan_asset_type ORDER BY cands DESC"
    ).fetchall()
    return {
        "ig_orphans_total": total,
        "with_date_done": with_dd,
        "with_platform": with_plat,
        "windowable": windowable,
        "orphans_with_candidates": with_cand,
        "windowable_without_candidates": windowable - with_cand,
        "candidate_rows": rows,
        "per_orphan_min_avg_max": tuple(per),
        "by_candidate_post_type": [(r[0], r[1]) for r in by_type],
        "by_orphan_asset_type": [(r[0], r[1], r[2]) for r in by_asset],
    }


def _print_summary(s: dict) -> None:
    print("v_orphan_candidates — Sprout candidate inventory (read-only derive)\n")
    print(f"  IG orphans (recon: 434)         : {s['ig_orphans_total']}")
    print(f"    with date_done                : {s['with_date_done']}")
    print(f"    with platform                 : {s['with_platform']}")
    print(f"    windowable (both)             : {s['windowable']}")
    print(f"  orphans with >=1 candidate      : {s['orphans_with_candidates']}")
    print(f"  windowable but 0 candidates     : {s['windowable_without_candidates']}")
    print(f"  candidate rows (orphan x post)  : {s['candidate_rows']}")
    mn, avg, mx = s["per_orphan_min_avg_max"]
    print(f"  candidates per orphan (min/avg/max): {mn} / {avg} / {mx}")
    print("  by candidate post_type          :")
    for t, n in s["by_candidate_post_type"]:
        print(f"      {t or '(null)':18} {n}")
    print("  by orphan asset_type (orphans / candidates):")
    for a, orphans, cands in s["by_orphan_asset_type"]:
        print(f"      {a or '(null)':10} {orphans:>4} / {cands}")


def main(argv=None) -> int:
    argv = argv if argv is not None else sys.argv[1:]
    db.init_db()  # creates v_orphan_candidates if the DB predates it (additive, idempotent)
    conn = db.get_connection()
    try:
        if argv:
            cid = argv[0]
            rows = candidates_for(conn, cid)
            print(f"{len(rows)} candidate(s) for orphan {cid}:")
            for r in rows:
                print(f"  {r['candidate_published_at'][:10]}  {r['candidate_post_type']:16} "
                      f"media={r['candidate_native_media_id']}  {r['candidate_permalink']}")
        else:
            _print_summary(summary(conn))
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    raise SystemExit(main())

"""Per-orphan Sprout FB candidate inventory (Sprout-only; no Meta, no writes). Pure derive.

The Facebook analogue of ingest/candidates.py. The derivation lives in the
v_fb_orphan_candidates VIEW (db/schema.sql): for each FB "orphan" (Facebook-platform
main-pipeline content with a Drive link but no matched post) it windows the Sprout FB
posts from @founderhq's MAIN FB page (page 55999999003) within [date_done - 1, +14],
carrying permalink, native FB media id ({page_id}_{post_id}, stored as native_post_id),
published_at, and post_type.

Keying is settled (native-id): candidate_native_media_id = posts.native_post_id, which
matcher/fb_thumbs.FBGraphThumbnailSource fetches thumbnails for directly. This module is
the access + verification layer over the view. No external calls; no writes beyond
db.init_db() creating the view if a pre-view database is opened.

Usage:
  python ingest/fb_candidates.py                # print the verification summary
  python ingest/fb_candidates.py <content_id>   # list one FB orphan's candidate posts
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from db import db                                   # noqa: E402
from ingest.backfill_content import FB_ORPHAN_WHERE  # noqa: E402  (single source for "FB orphan")

# @founderhq's MAIN Facebook page id — the {page_id} prefix of native_post_id. Several FB
# pages share the "Founder Prime" handle string, so the page id (NOT the handle) is the
# unambiguous main-page anchor. MUST stay in sync with the literal in v_fb_orphan_candidates
# (db/schema.sql).
FB_MAIN_PAGE_ID = "55999999003"

CANDIDATE_COLUMNS = (
    "candidate_post_id, candidate_permalink, candidate_native_media_id, "
    "candidate_published_at, candidate_post_type, candidate_handle"
)


def candidates_for(conn, content_id):
    """All FB candidate posts for one orphan content_id, oldest first."""
    return conn.execute(
        f"SELECT {CANDIDATE_COLUMNS} FROM v_fb_orphan_candidates "
        "WHERE orphan_content_id = ? ORDER BY candidate_published_at",
        (content_id,),
    ).fetchall()


def summary(conn) -> dict:
    """Verification stats for the FB candidate inventory (read-only)."""
    def scalar(sql):
        return conn.execute(sql).fetchone()[0]

    total = scalar(f"SELECT COUNT(*) FROM content WHERE {FB_ORPHAN_WHERE}")
    with_dd = scalar(f"SELECT COUNT(*) FROM content WHERE {FB_ORPHAN_WHERE} AND date_done IS NOT NULL")
    with_cand = scalar("SELECT COUNT(DISTINCT orphan_content_id) FROM v_fb_orphan_candidates")
    rows = scalar("SELECT COUNT(*) FROM v_fb_orphan_candidates")
    per = conn.execute(
        "SELECT MIN(n), ROUND(AVG(n), 1), MAX(n) FROM "
        "(SELECT COUNT(*) n FROM v_fb_orphan_candidates GROUP BY orphan_content_id)"
    ).fetchone()
    return {
        "fb_orphans_total": total,
        "with_date_done": with_dd,
        "windowable": with_dd,
        "orphans_with_candidates": with_cand,
        "windowable_without_candidates": with_dd - with_cand,
        "candidate_rows": rows,
        "per_orphan_min_avg_max": tuple(per),
    }


def _print_summary(s: dict) -> None:
    print("v_fb_orphan_candidates — Sprout FB candidate inventory (read-only derive)\n")
    print(f"  FB orphans (platform=facebook)  : {s['fb_orphans_total']}")
    print(f"    with date_done (windowable)   : {s['with_date_done']}")
    print(f"  orphans with >=1 candidate      : {s['orphans_with_candidates']}")
    print(f"  windowable but 0 candidates     : {s['windowable_without_candidates']}")
    print(f"  candidate rows (orphan x post)  : {s['candidate_rows']}")
    mn, avg, mx = s["per_orphan_min_avg_max"]
    print(f"  candidates per orphan (min/avg/max): {mn} / {avg} / {mx}")


def main(argv=None) -> int:
    argv = argv if argv is not None else sys.argv[1:]
    db.init_db()  # creates v_fb_orphan_candidates if the DB predates it (additive, idempotent)
    conn = db.get_connection()
    try:
        if argv:
            cid = argv[0]
            rows = candidates_for(conn, cid)
            print(f"{len(rows)} FB candidate(s) for orphan {cid}:")
            for r in rows:
                print(f"  {r['candidate_published_at'][:10]}  {r['candidate_post_type'] or '(null)':16} "
                      f"media={r['candidate_native_media_id']}  {r['candidate_permalink']}")
        else:
            _print_summary(summary(conn))
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    raise SystemExit(main())

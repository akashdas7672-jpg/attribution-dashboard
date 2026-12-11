"""One-off repair: clickup posts whose permalink is a Facebook URL but whose
platform label is NOT 'facebook'.

Background: before fix 7931560, the review-queue accept mirror
(web/writethrough.record_accepted_link) hardcoded platform='instagram', so every
FACEBOOK match accepted through it wrote a posts row with platform='instagram'
(a handful also carry other stray labels, e.g. 'yt shorts', from adjacent
paths). The permalink is ground truth — a facebook.com URL IS a facebook post —
so the platform label is objectively wrong and these rows never metric-match on
the facebook keying.

Repair (idempotent, permalink-authoritative): for each such row, INSERT the
correctly-keyed row (post_id = make_post_id('facebook', permalink, task_id),
platform='facebook') and DELETE the mislabeled one. ON CONFLICT DO NOTHING so a
correct row the ingest already wrote is never disturbed; a re-run finds nothing.

    ./.venv/bin/python -m scripts.heal_fb_mirror_platform --dry-run
    ./.venv/bin/python -m scripts.heal_fb_mirror_platform

Writes only the local SQLite DB (ATTRIBUTION_DB_PATH). Read-only against every
external system.
"""
from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from db import db  # noqa: E402
from ingest.clickup import make_post_id  # noqa: E402

# A permalink is a Facebook post URL (any host: www/m/web, any path shape).
_FB_URL = re.compile(r"https?://([a-z0-9-]+\.)?facebook\.com/", re.IGNORECASE)


def find_mislabeled(conn) -> list:
    """clickup-source posts whose permalink is facebook but platform isn't."""
    rows = conn.execute(
        "SELECT post_id, content_id, platform, post_state, status, permalink, "
        "       published_at, ingested_at, handle_type "
        "FROM posts WHERE source='clickup' AND platform!='facebook' "
        "AND permalink IS NOT NULL"
    ).fetchall()
    return [r for r in rows if _FB_URL.match((r["permalink"] or "").strip())]


def heal(conn, dry_run: bool = False) -> dict:
    rows = find_mislabeled(conn)
    stats = {"found": len(rows), "healed": 0, "already_correct_kept": 0,
             "by_old_platform": {}}
    for r in rows:
        old = r["platform"]
        stats["by_old_platform"][old] = stats["by_old_platform"].get(old, 0) + 1
        # The task id anchors the post_id digest exactly as the accept mirror /
        # ingest derive it (content clickup:<task> -> task; else the content id).
        task_row = conn.execute(
            "SELECT clickup_task_id FROM content WHERE content_id = ?",
            (r["content_id"],)).fetchone()
        task_id = (task_row["clickup_task_id"] if task_row else None) or r["content_id"]
        new_id = make_post_id("facebook", r["permalink"], str(task_id))
        if not dry_run:
            conn.execute(
                "INSERT INTO posts (post_id, content_id, platform, handle_type, status, "
                "post_state, permalink, source, published_at, ingested_at) "
                "VALUES (?,?, 'facebook', ?,?,?,?, 'clickup', ?,?) "
                "ON CONFLICT(post_id) DO NOTHING",
                (new_id, r["content_id"], r["handle_type"] or "main", r["status"],
                 r["post_state"], r["permalink"], r["published_at"], r["ingested_at"]))
            conn.execute("DELETE FROM posts WHERE post_id = ?", (r["post_id"],))
        stats["healed"] += 1
    if not dry_run:
        conn.commit()
    return stats


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--dry-run", action="store_true", help="report only, write nothing")
    args = ap.parse_args()
    conn = db.get_connection()
    try:
        stats = heal(conn, dry_run=args.dry_run)
    finally:
        conn.close()
    mode = "DRY-RUN (nothing written)" if args.dry_run else "healed"
    print(f"[heal_fb_mirror_platform] {mode} in {db.get_db_path()}")
    print(f"  mislabeled clickup+facebook-permalink rows found: {stats['found']}")
    print(f"  by wrong platform label: {stats['by_old_platform']}")
    print(f"  relabeled to facebook: {stats['healed']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

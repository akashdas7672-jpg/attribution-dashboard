"""Fill candidate_image / orphan_image on the LOCAL match_proposals FB rows and copy the
jpgs into var/review_media/ — mirroring the IG run-stage media logic (run_orphans.py:279-304).

COALESCE-style: only fills columns that are currently NULL, never overwrites — so re-running
is a no-op. Candidate thumbnails come from the var/fb_thumbs cache (FBGraphThumbnailSource,
offline cache-only: thumbnails_for is cache-first, so token="" never hits the network).
Orphan rep images come from the already-rendered var/fb_orphans_run/assets/<orphan>/ (the FB
cascade's assets stage). FB filenames (c_<page>_<post>.jpg / o_<fileid>.jpg) are a distinct
namespace from IG's c_<17-digit>.jpg, so nothing in review_media collides.

Text/BSU FB orphans with no Drive asset have no assets dir -> orphan_image stays NULL (the
"no ticket media" text-fallback is correct for them). Local only; never touches hosted.

Usage: ./.venv/bin/python scripts/fb_media_persist.py
"""
from __future__ import annotations

import shutil
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from db import db  # noqa: E402
from matcher.fb_thumbs import FBGraphThumbnailSource  # noqa: E402
from scripts.pilot_live import _safe  # noqa: E402

ASSETS = ROOT / "var" / "fb_orphans_run" / "assets"
FB_THUMBS_DIR = ROOT / "var" / "fb_thumbs"
MEDIA = ROOT / "var" / "review_media"
BACKUPS = ROOT / "backups"
FB_SET = "SELECT orphan_content_id FROM v_fb_orphan_candidates"


def _rep_image(content_id: str):
    """First still (preferred) else first frame in the orphan's assets dir — mirrors
    run_orphans._rep_image. None when the orphan has no rendered asset (text/BSU)."""
    odir = ASSETS / _safe(content_id)
    if not odir.is_dir():
        return None
    stills = sorted(odir.glob("still*.jpg")) or sorted(odir.glob("*.jpg"))
    return stills[0] if stills else None


def _backup_local() -> Path:
    """WAL-safe online backup of the live local DB before any write."""
    BACKUPS.mkdir(parents=True, exist_ok=True)
    ts = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    dst = BACKUPS / f"attribution-pre-fbmedia-{ts}.db"
    src = db.get_db_path()
    s = sqlite3.connect(f"file:{src}?mode=ro", uri=True)
    d = sqlite3.connect(str(dst))
    s.backup(d)
    d.close()
    s.close()
    return dst


def main() -> int:
    backup = _backup_local()
    print(f"backup: {backup.name} ({backup.stat().st_size} bytes)")
    MEDIA.mkdir(parents=True, exist_ok=True)
    thumbs = FBGraphThumbnailSource(FB_THUMBS_DIR, token="")  # offline: cache only

    conn = db.get_connection()
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            f"SELECT orphan_content_id, candidate_media_id FROM match_proposals "
            f"WHERE orphan_content_id IN ({FB_SET})").fetchall()
        orphan_ids = sorted({r["orphan_content_id"] for r in rows})
        cand_ids = sorted({r["candidate_media_id"] for r in rows})

        # --- orphan_image (per orphan): rep still from the rendered assets dir ---
        o_orphans_set = o_rows_set = o_jpgs = o_no_asset = 0
        for oid in orphan_ids:
            rep = _rep_image(oid)
            if not rep:
                o_no_asset += 1  # text/BSU -> correctly stays NULL
                continue
            oimg = f"o_{_safe(oid)}.jpg"
            dst = MEDIA / oimg
            if not dst.is_file():
                shutil.copyfile(rep, dst)
                o_jpgs += 1
            cur = conn.execute(
                "UPDATE match_proposals SET orphan_image = COALESCE(orphan_image, ?) "
                "WHERE orphan_content_id = ? AND orphan_image IS NULL", (oimg, oid))
            if cur.rowcount:
                o_orphans_set += 1
                o_rows_set += cur.rowcount

        # --- candidate_image (per distinct candidate): cover from the fb_thumbs cache ---
        c_cands_set = c_rows_set = c_jpgs = c_no_thumb = 0
        for mid in cand_ids:
            thumb = thumbs.thumbnails_for(mid)  # cache-first, offline
            if not thumb:
                c_no_thumb += 1  # media-less candidate (text status / reel) -> stays NULL
                continue
            cimg = f"c_{mid}.jpg"
            dst = MEDIA / cimg
            if not dst.is_file():
                shutil.copyfile(thumb[0], dst)  # cover/first tile (single-cover panel)
                c_jpgs += 1
            cur = conn.execute(
                f"UPDATE match_proposals SET candidate_image = COALESCE(candidate_image, ?) "
                f"WHERE candidate_media_id = ? AND candidate_image IS NULL "
                f"AND orphan_content_id IN ({FB_SET})", (cimg, mid))
            if cur.rowcount:
                c_cands_set += 1
                c_rows_set += cur.rowcount
        conn.commit()

        # --- report ---
        agg = conn.execute(
            f"SELECT COUNT(*) n, SUM(candidate_image IS NOT NULL) ci, SUM(orphan_image IS NOT NULL) oi, "
            f"SUM(candidate_image IS NULL) ci0, SUM(orphan_image IS NULL) oi0 "
            f"FROM match_proposals WHERE orphan_content_id IN ({FB_SET})").fetchone()
        print(f"\nFB match_proposals rows: {agg['n']}")
        print(f"  candidate_image set: {agg['ci']} rows  (distinct candidates w/ cover: {c_cands_set}; "
              f"media-less candidates left NULL: {c_no_thumb})")
        print(f"  orphan_image set   : {agg['oi']} rows  (orphans w/ rep image: {o_orphans_set}; "
              f"orphans w/o asset left NULL (text-fallback): {o_no_asset})")
        print(f"  jpgs copied to review_media: candidate {c_jpgs}, orphan {o_jpgs}")
        print(f"  still NULL (correct text-fallback): candidate_image {agg['ci0']}, orphan_image {agg['oi0']}")
    finally:
        conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

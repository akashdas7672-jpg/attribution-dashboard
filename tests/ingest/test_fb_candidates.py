"""Tests for the v_fb_orphan_candidates derive (db/schema.sql) + ingest/fb_candidates.

Builds a temp DB with synthetic FB content + sprout posts and asserts the view's
windowing: platform-aware, MAIN-FB-page-by-id (native_post_id {page_id}_ prefix),
[date_done-1, +14], sprout-only, orphans-only (content with a post is not an orphan),
and that candidate_native_media_id == posts.native_post_id (the settled join key).

No network. Run: ./.venv/bin/python tests/ingest/test_fb_candidates.py
"""
from __future__ import annotations

import os
import re
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

# Self-contained temp DB (per the run_all.py contract) — must be set before importing db.
_TMP = tempfile.mkdtemp()
os.environ["ATTRIBUTION_DB_PATH"] = str(Path(_TMP) / "fb_candidates_test.db")

from db import db             # noqa: E402
from ingest import fb_candidates  # noqa: E402

ORPHAN = "c_fb_orphan1"
DRIVE = "https://drive.google.com/drive/folders/FAYZEFEP91"
PAGE = fb_candidates.FB_MAIN_PAGE_ID          # "55999999003"
OTHER_PAGE = "109999999999016"                # a different FB page (must be excluded)


def _content(conn, content_id, title, date_done, platform, drive=DRIVE):
    conn.execute(
        "INSERT INTO content (content_id, title, pipeline, origin, source_drive_url, "
        "platform, date_done, asset_type) VALUES (?, ?, 'main', 'clickup', ?, ?, ?, 'video')",
        (content_id, title, drive, platform, date_done),
    )


def _post(conn, post_id, *, source, platform, handle, fmt, published_at, content_id=None,
          permalink=None, native=None):
    conn.execute(
        "INSERT INTO posts (post_id, content_id, platform, handle, handle_type, post_format, "
        "permalink, native_post_id, source, published_at) "
        "VALUES (?, ?, ?, ?, 'alt', ?, ?, ?, ?, ?)",
        (post_id, content_id, platform, handle, fmt, permalink, native, source, published_at),
    )


def build():
    db.init_db()
    conn = db.get_connection()
    # The orphan: FB platform, Drive link, date_done 2026-06-10, NO post.
    _content(conn, ORPHAN, "[FB Reel] test orphan", "2026-06-10", "facebook")

    MAIN = "Founder Prime"
    # In-window MAIN-page FB posts -> candidates (incl. both window boundaries).
    _post(conn, "fb_good",   source="sprout", platform="facebook", handle=MAIN,
          fmt="FACEBOOK_REEL", published_at="2026-06-12T10:00:00Z", permalink="fb/reel/G",
          native=f"{PAGE}_1001")
    _post(conn, "fb_edge_lo", source="sprout", platform="facebook", handle=MAIN,
          fmt="FACEBOOK_POST", published_at="2026-06-09T23:00:00Z", permalink="fb/p/LO",
          native=f"{PAGE}_1002")    # date_done-1
    _post(conn, "fb_edge_hi", source="sprout", platform="facebook", handle=MAIN,
          fmt="FACEBOOK_REEL", published_at="2026-06-24T01:00:00Z", permalink="fb/reel/HI",
          native=f"{PAGE}_1003")    # date_done+14
    # Excluded for each distinct reason:
    _post(conn, "fb_otherpage", source="sprout", platform="facebook", handle=MAIN,
          fmt="FACEBOOK_REEL", published_at="2026-06-12T10:00:00Z",
          native=f"{OTHER_PAGE}_2001")                                       # not the main page
    _post(conn, "fb_before",  source="sprout", platform="facebook", handle=MAIN,
          fmt="FACEBOOK_REEL", published_at="2026-06-08T10:00:00Z", native=f"{PAGE}_2002")  # before window
    _post(conn, "fb_after",   source="sprout", platform="facebook", handle=MAIN,
          fmt="FACEBOOK_REEL", published_at="2026-06-25T10:00:00Z", native=f"{PAGE}_2003")  # after window
    _post(conn, "fb_wrongplat", source="sprout", platform="instagram", handle=MAIN,
          fmt="INSTAGRAM_REEL", published_at="2026-06-12T10:00:00Z", native=f"{PAGE}_2004")  # wrong platform
    _post(conn, "ck_main",    source="clickup", platform="facebook", handle=MAIN,
          fmt="FACEBOOK_REEL", published_at="2026-06-12T10:00:00Z", native=f"{PAGE}_2005")  # not sprout

    # A non-orphan: FB content that ALREADY has a post -> excluded from the view.
    _content(conn, "c_linked", "[FB Reel] linked", "2026-06-10", "facebook")
    _post(conn, "linked_post", source="clickup", platform="facebook", handle=MAIN,
          fmt="FACEBOOK_REEL", published_at="2026-06-12T10:00:00Z", content_id="c_linked")
    conn.commit()
    return conn


def test_view_windows_correctly():
    conn = build()
    rows = fb_candidates.candidates_for(conn, ORPHAN)
    ids = sorted(r["candidate_post_id"] for r in rows)
    assert ids == ["fb_edge_hi", "fb_edge_lo", "fb_good"], ids
    print("  ok: candidates = in-window MAIN-page FB posts only (boundaries inclusive)")


def test_candidate_key_is_native_post_id():
    conn = db.get_connection()
    rows = fb_candidates.candidates_for(conn, ORPHAN)
    conn.close()
    by_post = {r["candidate_post_id"]: r["candidate_native_media_id"] for r in rows}
    assert by_post["fb_good"] == f"{PAGE}_1001", by_post
    assert all("_" in v for v in by_post.values()), by_post
    print("  ok: candidate_native_media_id == posts.native_post_id ({page}_{post})")


def test_linked_content_is_not_an_orphan():
    conn = db.get_connection()
    n = conn.execute(
        "SELECT COUNT(*) FROM v_fb_orphan_candidates WHERE orphan_content_id = 'c_linked'"
    ).fetchone()[0]
    conn.close()
    assert n == 0, f"content with a post must not be an orphan ({n})"
    print("  ok: content that already has a post is excluded (orphan = no matched post)")


def test_main_page_id_in_sync_with_view():
    """The main-page id is defined twice (view literal + fb_candidates.FB_MAIN_PAGE_ID);
    lock them together so one can't silently drift from the other."""
    sql = (ROOT / "db" / "schema.sql").read_text()
    stmt = re.search(
        r"CREATE VIEW IF NOT EXISTS v_fb_orphan_candidates\b.*?;", sql, re.DOTALL | re.IGNORECASE
    )
    assert stmt, "v_fb_orphan_candidates definition not found in db/schema.sql"
    lit = re.search(r"=\s*'(\d{6,})'", stmt.group(0))
    assert lit, "page-id literal not found in v_fb_orphan_candidates"
    assert lit.group(1) == fb_candidates.FB_MAIN_PAGE_ID, (
        f"page id drifted: view={lit.group(1)} vs FB_MAIN_PAGE_ID={fb_candidates.FB_MAIN_PAGE_ID}"
    )
    print("  ok: view page-id literal == fb_candidates.FB_MAIN_PAGE_ID")


def test_summary_counts():
    conn = db.get_connection()
    s = fb_candidates.summary(conn)
    conn.close()
    assert s["fb_orphans_total"] == 1, s          # c_linked has a post -> not an orphan
    assert s["windowable"] == 1, s
    assert s["orphans_with_candidates"] == 1, s
    assert s["candidate_rows"] == 3, s
    assert s["per_orphan_min_avg_max"] == (3, 3.0, 3), s
    print("  ok: summary ties FB orphans -> windowable -> with-candidates -> rows")


def main() -> int:
    failed = 0
    for fn in (test_view_windows_correctly, test_candidate_key_is_native_post_id,
               test_linked_content_is_not_an_orphan, test_main_page_id_in_sync_with_view,
               test_summary_counts):
        try:
            fn()
        except AssertionError as exc:
            failed += 1
            print(f"  FAIL: {fn.__name__}: {exc}")
        except Exception as exc:  # noqa: BLE001
            failed += 1
            print(f"  ERROR: {fn.__name__}: {type(exc).__name__}: {exc}")
    print("\n" + "=" * 52)
    print("ALL PASSED" if not failed else f"{failed} TEST(S) FAILED")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())

"""Tests for the v_orphan_candidates derive (db/schema.sql) + ingest/candidates.

Builds a temp DB with synthetic content + sprout posts and asserts the view's windowing:
platform-aware, main-handle-by-string, [date_done-1, +14], stories excluded, sprout-only,
and orphans-only (a content row that already has a post is not an orphan).

No network. Run: ./.venv/bin/python tests/ingest/test_candidates.py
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
os.environ["ATTRIBUTION_DB_PATH"] = str(Path(_TMP) / "candidates_test.db")

from db import db          # noqa: E402
from ingest import candidates  # noqa: E402

ORPHAN = "c_orphan1"
DRIVE = "https://drive.google.com/drive/folders/FOLDER000001"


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
    # The orphan: IG-titled, Drive link, date_done 2026-06-10, platform instagram, NO post.
    _content(conn, ORPHAN, "[IG REEL] test orphan", "2026-06-10", "instagram")

    MAIN = "Founder Pr-I-Me"
    # In-window main-handle feed posts -> candidates (incl. both window boundaries).
    _post(conn, "sp_good",   source="sprout", platform="instagram", handle=MAIN,
          fmt="INSTAGRAM_REEL",  published_at="2026-06-12T10:00:00Z", permalink="ig/reel/G", native="111")
    _post(conn, "sp_edge_lo", source="sprout", platform="instagram", handle=MAIN,
          fmt="INSTAGRAM_MEDIA", published_at="2026-06-09T23:00:00Z", permalink="ig/p/LO", native="112")  # date_done-1
    _post(conn, "sp_edge_hi", source="sprout", platform="instagram", handle=MAIN,
          fmt="INSTAGRAM_REEL",  published_at="2026-06-24T01:00:00Z", permalink="ig/reel/HI", native="113")  # date_done+14
    # Excluded for each distinct reason:
    _post(conn, "sp_story",   source="sprout", platform="instagram", handle=MAIN,
          fmt="INSTAGRAM_STORY", published_at="2026-06-12T10:00:00Z", native="901")            # story
    _post(conn, "sp_alt",     source="sprout", platform="instagram", handle="DailyVlog",
          fmt="INSTAGRAM_REEL",  published_at="2026-06-12T10:00:00Z", native="902")            # not a main handle
    _post(conn, "sp_before",  source="sprout", platform="instagram", handle=MAIN,
          fmt="INSTAGRAM_REEL",  published_at="2026-06-08T10:00:00Z", native="903")            # before window
    _post(conn, "sp_after",   source="sprout", platform="instagram", handle=MAIN,
          fmt="INSTAGRAM_REEL",  published_at="2026-06-25T10:00:00Z", native="904")            # after window
    _post(conn, "sp_wrongplat", source="sprout", platform="youtube", handle=MAIN,
          fmt="INSTAGRAM_REEL",  published_at="2026-06-12T10:00:00Z", native="905")            # wrong platform
    _post(conn, "ck_main",    source="clickup", platform="instagram", handle=MAIN,
          fmt="INSTAGRAM_REEL",  published_at="2026-06-12T10:00:00Z", native="906")            # not sprout

    # A non-orphan: IG content that ALREADY has a post -> excluded from the view AND from the
    # IG-orphan count (orphan = no matched post). (Candidates are time-windowed, not tied to a
    # content row, so we add no extra sprout post here — sp_good et al. are the only candidates.)
    _content(conn, "c_linked", "[IG REEL] linked", "2026-06-10", "instagram")
    _post(conn, "linked_post", source="clickup", platform="instagram", handle=MAIN,
          fmt="INSTAGRAM_REEL", published_at="2026-06-12T10:00:00Z", content_id="c_linked")
    conn.commit()
    return conn


def test_view_windows_correctly():
    conn = build()
    rows = candidates.candidates_for(conn, ORPHAN)
    ids = sorted(r["candidate_post_id"] for r in rows)
    assert ids == ["sp_edge_hi", "sp_edge_lo", "sp_good"], ids
    assert all(r["candidate_post_type"] != "INSTAGRAM_STORY" for r in rows)
    print("  ok: candidates = in-window main-handle feed posts only (boundaries inclusive)")


def test_linked_content_is_not_an_orphan():
    conn = db.get_connection()
    n = conn.execute(
        "SELECT COUNT(*) FROM v_orphan_candidates WHERE orphan_content_id = 'c_linked'"
    ).fetchone()[0]
    conn.close()
    assert n == 0, f"content with a post must not be an orphan ({n})"
    print("  ok: content that already has a post is excluded (orphan = no matched post)")


def test_main_handles_in_sync_with_view():
    """The main-handle list is defined twice (view IN(...) + candidates.MAIN_HANDLES);
    this locks them together so one can't silently drift from the other."""
    sql = (ROOT / "db" / "schema.sql").read_text()
    stmt = re.search(
        r"CREATE VIEW IF NOT EXISTS v_orphan_candidates\b.*?;", sql, re.DOTALL | re.IGNORECASE
    )
    assert stmt, "v_orphan_candidates definition not found in db/schema.sql"
    inlist = re.search(r"lower\(p\.handle\)\s+IN\s*\(([^)]*)\)", stmt.group(0), re.IGNORECASE)
    assert inlist, "lower(p.handle) IN (...) clause not found in v_orphan_candidates"
    view_handles = sorted(h.lower() for h in re.findall(r"'([^']*)'", inlist.group(1)))
    module_handles = sorted(h.lower() for h in candidates.MAIN_HANDLES)
    assert view_handles == module_handles, (
        f"handle lists drifted: view={view_handles} vs MAIN_HANDLES={module_handles}"
    )
    print("  ok: view IN(...) handle list == candidates.MAIN_HANDLES")


def test_summary_counts():
    conn = db.get_connection()
    s = candidates.summary(conn)
    conn.close()
    # c_linked has a post -> NOT an orphan, so the IG-orphan count excludes it (only c_orphan1).
    assert s["ig_orphans_total"] == 1, s
    assert s["windowable"] == 1, s
    assert s["orphans_with_candidates"] == 1, s
    assert s["candidate_rows"] == 3, s
    assert s["per_orphan_min_avg_max"] == (3, 3.0, 3), s
    print("  ok: summary ties orphans -> windowable -> with-candidates -> rows")


def main() -> int:
    failed = 0
    for fn in (test_view_windows_correctly, test_linked_content_is_not_an_orphan,
               test_main_handles_in_sync_with_view, test_summary_counts):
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

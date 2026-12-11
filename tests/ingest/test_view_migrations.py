"""Tests for db.py's view redefinition mechanism + the multi-source-safe views.

CREATE VIEW IF NOT EXISTS never updates an existing view, so hosted DBs keep stale
definitions forever unless init_db detects and recreates them (_VIEW_MARKERS).
Also pins the 2026-07-09 multi-source semantics: v_post_metrics_current merges a
newer guarded 'meta' row with an older Sprout snapshot instead of evicting it, and
v_post_metrics_velocity is sprout-scoped so meta rows can't NULL the deltas.

No network, no pytest. Run directly:
    ./.venv/bin/python tests/ingest/test_view_migrations.py
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

_TMP = tempfile.mkdtemp(prefix="view_mig_test_")
os.environ["ATTRIBUTION_DB_PATH"] = str(Path(_TMP) / "test.db")

from db import db  # noqa: E402


def reset_db():
    path = Path(os.environ["ATTRIBUTION_DB_PATH"])
    for suffix in ("", "-wal", "-shm"):
        p = Path(str(path) + suffix)
        if p.exists():
            p.unlink()
    db.init_db()


def view_sql(name):
    c = db.get_connection()
    try:
        r = c.execute("SELECT sql FROM sqlite_master WHERE type='view' AND name=?",
                      (name,)).fetchone()
        return r["sql"] if r else None
    finally:
        c.close()


def test_fresh_db_has_new_views():
    reset_db()
    assert view_sql("v_post_metrics_current"), "the multi-source-safe view must exist"
    assert "source_system = 'sprout'" in view_sql("v_post_metrics_velocity")
    assert "v_post_metrics_current" in view_sql("v_content_totals")
    assert "v_post_metrics_current" in view_sql("v_post_performance")
    print("  ok: fresh init creates the multi-source-safe view definitions")


def test_stale_view_detected_and_recreated():
    # Simulate a hosted DB whose views predate the redefinition: recreate the OLD
    # definitions (no markers), then run init_db — it must drop + recreate them.
    reset_db()
    c = db.get_connection()
    c.execute("DROP VIEW v_post_metrics_velocity")
    c.execute("""CREATE VIEW v_post_metrics_velocity AS
        WITH ranked AS (SELECT post_id, captured_at, impressions, views, reach, engagements,
             ROW_NUMBER() OVER (PARTITION BY post_id ORDER BY captured_at DESC) AS rn
             FROM post_metrics)
        SELECT cur.post_id FROM ranked cur JOIN ranked prev
          ON prev.post_id = cur.post_id AND prev.rn = cur.rn + 1 WHERE cur.rn = 1""")
    c.execute("DROP VIEW v_content_totals")
    c.execute("""CREATE VIEW v_content_totals AS
        SELECT c.content_id, COUNT(p.post_id) AS posts,
               COALESCE(SUM(m.views),0) AS total_views
        FROM content c LEFT JOIN posts p ON p.content_id = c.content_id
        LEFT JOIN v_post_metrics_latest m ON m.post_id = p.post_id
        GROUP BY c.content_id""")
    c.commit()
    c.close()
    db.init_db()
    assert "source_system = 'sprout'" in view_sql("v_post_metrics_velocity"), \
        "stale velocity view must be recreated with the sprout scope"
    assert "v_post_metrics_current" in view_sql("v_content_totals"), \
        "stale content-totals view must be repointed at v_post_metrics_current"
    print("  ok: stale view definitions are detected, dropped and recreated")


def _seed_multisource():
    c = db.get_connection()
    c.execute("INSERT INTO posts(post_id, platform, source, permalink) "
              "VALUES('p1','instagram','sprout','https://www.instagram.com/p/AAA/')")
    c.execute("INSERT INTO post_metrics(post_id, captured_at, source_system, views, impressions, reach) "
              "VALUES('p1','2026-06-01','sprout',100,200,150)")
    # newer guarded meta row: counts only
    c.execute("INSERT INTO post_metrics(post_id, captured_at, source_system, likes, saves) "
              "VALUES('p1','2026-07-09','meta',9,4)")
    c.commit()
    c.close()


def test_current_view_merges_instead_of_evicting():
    reset_db()
    _seed_multisource()
    c = db.get_connection()
    r = c.execute("SELECT views, impressions, reach, likes, saves, captured_at "
                  "FROM v_post_metrics_current WHERE post_id='p1'").fetchone()
    n = c.execute("SELECT COUNT(*) FROM v_post_metrics_current WHERE post_id='p1'").fetchone()[0]
    c.close()
    assert n == 1, "one row per post"
    assert (r["views"], r["impressions"], r["reach"]) == (100, 200, 150), dict(r)
    assert (r["likes"], r["saves"]) == (9, 4), dict(r)
    assert r["captured_at"] == "2026-07-09", dict(r)
    print("  ok: v_post_metrics_current merges sources (older sprout numbers survive)")


def test_velocity_ignores_meta_rows():
    reset_db()
    _seed_multisource()
    c = db.get_connection()
    # a second sprout snapshot -> velocity pairs the two SPROUT rows, never the meta row
    c.execute("INSERT INTO post_metrics(post_id, captured_at, source_system, views, impressions) "
              "VALUES('p1','2026-06-03','sprout',160,260)")
    c.commit()
    r = c.execute("SELECT d_views, prev_captured_at, captured_at "
                  "FROM v_post_metrics_velocity WHERE post_id='p1'").fetchone()
    c.close()
    assert r is not None and r["d_views"] == 60, dict(r) if r else None
    assert r["captured_at"] == "2026-06-03" and r["prev_captured_at"] == "2026-06-01", dict(r)
    print("  ok: velocity is sprout-scoped — meta rows never NULL the deltas")


def main() -> int:
    tests = [
        test_fresh_db_has_new_views,
        test_stale_view_detected_and_recreated,
        test_current_view_merges_instead_of_evicting,
        test_velocity_ignores_meta_rows,
    ]
    failed = 0
    for t in tests:
        print(f"\n{t.__name__}:")
        try:
            t()
        except AssertionError as exc:
            failed += 1
            print(f"  FAIL: {exc}")
        except Exception as exc:  # noqa: BLE001
            failed += 1
            print(f"  ERROR: {type(exc).__name__}: {exc}")
    print("\n" + "=" * 50)
    print("ALL PASSED" if not failed else f"{failed} TEST(S) FAILED")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())

"""Tests for /api/filters — the date-picker bounds (date_min / date_max / published_min).

No network, no pytest. Run directly:
    ./.venv/bin/python tests/web/test_filters.py

Seeds a temp DB where one post has a metric snapshot and an OLDER post does not, then
asserts /api/filters reports:
  • date_min       = earliest published_at WITH a metric (the coverage floor)
  • published_min  = earliest published_at over ALL posts (the picker floor)
so published_min <= date_min and the gap between them is exactly the "content but no
metrics" window the UI flags as "no data that far back".
"""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

_TMP = tempfile.mkdtemp(prefix="filters_test_")
os.environ["ATTRIBUTION_DB_PATH"] = str(Path(_TMP) / "test.db")

from db import db  # noqa: E402
from web import api  # noqa: E402

CAP = "2026-06-08T00:00:00+00:00"


def seed():
    path = Path(os.environ["ATTRIBUTION_DB_PATH"])
    for sfx in ("", "-wal", "-shm"):
        p = Path(str(path) + sfx)
        if p.exists():
            p.unlink()
    db.init_db()
    conn = db.get_connection()

    def post(pid, pub, *, with_metric):
        conn.execute(
            "INSERT INTO posts(post_id, content_id, platform, handle, handle_type, post_format, source) "
            "VALUES(?, NULL, 'tiktok', '@x', 'alt', 'TIKTOK_VIDEO', 'sprout')", (pid,))
        conn.execute("UPDATE posts SET published_at=? WHERE post_id=?", (pub + "T12:00:00Z", pid))
        if with_metric:
            conn.execute("INSERT INTO post_metrics(post_id, captured_at, source_system, views, impressions) "
                         "VALUES(?, ?, 'sprout', 100, 200)", (pid, CAP))

    # Metric-bearing post (inside coverage) + an OLDER post with no metric (content only).
    post("p_cov", "2026-03-10", with_metric=True)
    post("p_old", "2026-02-11", with_metric=False)
    post("p_new", "2026-06-08", with_metric=True)
    conn.commit()
    conn.close()


# --------------------------------------------------------------------------- #
def test_bounds_fields_present():
    seed()
    f = api.filters()
    for k in ("date_min", "date_max", "published_min"):
        assert k in f and f[k], f
    print("  ok: date_min / date_max / published_min all present")


def test_coverage_floor_vs_picker_floor():
    seed()
    f = api.filters()
    assert f["date_min"] == "2026-03-10", f["date_min"]      # earliest WITH metric
    assert f["published_min"] == "2026-02-11", f["published_min"]  # earliest of ALL posts
    assert f["date_max"] == "2026-06-08", f["date_max"]
    print("  ok: date_min=2026-03-10 (coverage), published_min=2026-02-11 (content)")


def test_picker_floor_not_after_coverage():
    seed()
    f = api.filters()
    # The picker floor must never be AFTER the coverage floor, or the predating window
    # the UI flags ("no data that far back") would be unreachable.
    assert f["published_min"] <= f["date_min"], (f["published_min"], f["date_min"])
    print("  ok: published_min <= date_min (predating window is reachable)")


def test_analyze_capabilities_block():
    seed()
    # Force the token absent so the IG=False assertion is deterministic whether or
    # not this process happened to load a real .env.
    saved = os.environ.pop("META_SYSTEM_USER_TOKEN", None)
    try:
        f = api.filters()
    finally:
        if saved is not None:
            os.environ["META_SYSTEM_USER_TOKEN"] = saved
    assert "analyze" in f, f
    caps = f["analyze"]
    assert set(caps) == {"vertex", "youtube", "instagram", "facebook"}, caps
    assert all(isinstance(v, bool) for v in caps.values()), caps
    assert caps["instagram"] is False, caps  # no Meta token -> IG reformat unavailable here
    assert caps["facebook"] is False, caps   # FB shares the IG token gate -> also unavailable
    print("  ok: /api/filters carries analyze caps (booleans; IG+FB False without the token)")


def main() -> int:
    tests = [
        test_bounds_fields_present,
        test_coverage_floor_vs_picker_floor,
        test_picker_floor_not_after_coverage,
        test_analyze_capabilities_block,
    ]
    failed = 0
    for fn in tests:
        print(f"\n{fn.__name__}:")
        try:
            fn()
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

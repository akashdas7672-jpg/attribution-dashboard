"""Tests for date_done-ongoing: ingest/clickup.py now writes content.date_done on every
normal sync (previously only the one-time backfill_content.py did, so it froze at the
backfill date and ANY week-windowed view stalled there).

No network, no pytest. Run directly:
    ./.venv/bin/python tests/ingest/test_clickup_date_done.py

Covers the SAFETY contract the build is gated on:
  1. build_plan carries content.date_done = day-precise (YYYY-MM-DD) of the ticket's
     ClickUp date_done; absent/zero date_done -> None.
  2. _upsert_content is COALESCE-safe: a null on a later sync NEVER clobbers an existing
     value; a present value WINS (so a freshly-completed ticket advances past a stale
     backfill date — the whole point of the fix).
  3. _upsert_content tolerates a content dict that omits the date_done key entirely
     (hand-built rows in other tests / future callers) without raising — and still
     preserves any existing value.
  4. End-to-end real-world shape: a row backfilled at 2026-06-09 advances to 2026-06-20
     on the next sync, but a co-resident row whose ticket is not yet done keeps its date.
"""

from __future__ import annotations

import os
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

# Hermetic: throwaway DB + dummy creds, set BEFORE importing clickup/db.
_TMP = tempfile.mkdtemp(prefix="date_done_test_")
os.environ["ATTRIBUTION_DB_PATH"] = str(Path(_TMP) / "test.db")
os.environ.setdefault("CLICKUP_API_TOKEN", "test-token")
os.environ.setdefault("CLICKUP_WORKSPACE_ID", "9999")
os.environ.setdefault("CLICKUP_PLATFORMS_FOLDER_ID", "8888")

from db import db  # noqa: E402
from ingest import clickup  # noqa: E402

NOW = "2026-06-20T00:00:00+00:00"


def dd_ms(iso_date: str) -> str:
    """A YYYY-MM-DD -> ClickUp epoch-millis string (noon UTC, so [:10] can't roll over)."""
    dt = datetime.fromisoformat(iso_date + "T12:00:00+00:00")
    return str(int(dt.timestamp() * 1000))


def task(task_id, status="complete", *, date_done_ms=None):
    t = {"id": task_id, "name": f"t{task_id}", "url": "https://app.clickup.com/t/" + task_id,
         "status": {"status": status}, "custom_fields": []}
    if date_done_ms is not None:
        t["date_done"] = date_done_ms
    return t


def reset_db():
    path = Path(os.environ["ATTRIBUTION_DB_PATH"])
    for suffix in ("", "-wal", "-shm"):
        p = Path(str(path) + suffix)
        if p.exists():
            p.unlink()
    db.init_db()


def _date_done(conn, task_id):
    row = conn.execute(
        "SELECT date_done FROM content WHERE clickup_task_id = ?", (task_id,)
    ).fetchone()
    return row["date_done"] if row else None


# --------------------------------------------------------------------------- #
def test_build_plan_sets_day_precise_date_done():
    plan = clickup.build_plan(task("1", date_done_ms=dd_ms("2026-06-20")), ["instagram"], NOW)
    assert plan["content"]["date_done"] == "2026-06-20", plan["content"]["date_done"]
    # absent / zero date_done -> None (ms_to_iso abstains), never a crash or empty string.
    assert clickup.build_plan(task("2"), ["x"], NOW)["content"]["date_done"] is None
    assert clickup.build_plan(task("3", date_done_ms="0"), ["x"], NOW)["content"]["date_done"] is None
    print("  ok: build_plan carries day-precise date_done; absent/zero -> None")


def test_upsert_coalesce_preserves_then_advances():
    reset_db()
    conn = db.get_connection()
    try:
        # sync 1 — ticket completes on 2026-06-12.
        clickup.write_plan(conn, clickup.build_plan(task("100", date_done_ms=dd_ms("2026-06-12")), ["instagram"], NOW), NOW)
        conn.commit()
        assert _date_done(conn, "100") == "2026-06-12", _date_done(conn, "100")

        # sync 2 — the SAME ticket re-synced with NO date_done (e.g. status churn): a null
        # must NOT clobber the stored value.
        clickup.write_plan(conn, clickup.build_plan(task("100", status="in progress"), ["instagram"], NOW), NOW)
        conn.commit()
        assert _date_done(conn, "100") == "2026-06-12", \
            f"null date_done must NOT clobber: {_date_done(conn, '100')}"

        # sync 3 — the ticket's date_done advances (re-completed later): the present value wins.
        clickup.write_plan(conn, clickup.build_plan(task("100", date_done_ms=dd_ms("2026-06-19")), ["instagram"], NOW), NOW)
        conn.commit()
        assert _date_done(conn, "100") == "2026-06-19", \
            f"present date_done must advance the value: {_date_done(conn, '100')}"
    finally:
        conn.close()
    print("  ok: COALESCE — null preserves, present advances (idempotent + current)")


def test_upsert_tolerates_missing_date_done_key():
    reset_db()
    conn = db.get_connection()
    try:
        # seed a row WITH a date_done via the real writer.
        clickup.write_plan(conn, clickup.build_plan(task("200", date_done_ms=dd_ms("2026-06-10")), ["x"], NOW), NOW)
        conn.commit()
        # a hand-built content dict that omits the date_done key entirely (the shape other
        # tests / future callers use) must NOT raise on the named param, and must preserve.
        clickup._upsert_content(conn, {
            "content_id": "clickup:200", "title": "t200", "sub_type": None,
            "permalink_missing": 1, "drive_link_source": None, "parent_event": None,
            "clickup_status": "complete", "pipeline": "main", "origin": "clickup",
            "source_drive_file_id": None, "source_drive_url": None,
            "clickup_task_id": "200", "clickup_url": "https://app.clickup.com/t/200",
            "went_live_at": None, "created_at": NOW})
        conn.commit()
        assert _date_done(conn, "200") == "2026-06-10", \
            f"omitted date_done key must default to None and preserve: {_date_done(conn, '200')}"
    finally:
        conn.close()
    print("  ok: _upsert_content tolerates a missing date_done key (defaults None, preserves)")


def test_advances_past_stale_backfill():
    # The real-world scenario: a row backfilled at the stale 2026-06-09 max advances when its
    # ticket completes later; a co-resident not-yet-done ticket keeps its backfilled date.
    reset_db()
    conn = db.get_connection()
    try:
        # Two rows look like the post-backfill DB: both stamped 2026-06-09.
        for tid in ("301", "302"):
            clickup.write_plan(conn, clickup.build_plan(task(tid, date_done_ms=dd_ms("2026-06-09")), ["instagram"], NOW), NOW)
        conn.commit()
        # 301's ticket completes on 2026-06-20 (post-backfill); 302 is re-synced still-working.
        clickup.write_plan(conn, clickup.build_plan(task("301", date_done_ms=dd_ms("2026-06-20")), ["instagram"], NOW), NOW)
        clickup.write_plan(conn, clickup.build_plan(task("302", status="in progress"), ["instagram"], NOW), NOW)
        conn.commit()
        assert _date_done(conn, "301") == "2026-06-20", _date_done(conn, "301")
        assert _date_done(conn, "302") == "2026-06-09", _date_done(conn, "302")
        mx = conn.execute("SELECT MAX(date_done) m FROM content").fetchone()["m"]
        assert mx == "2026-06-20", f"the global max must advance past the stale backfill: {mx}"
    finally:
        conn.close()
    print("  ok: a synced completion advances past 2026-06-09; unfinished tickets keep theirs")


def main() -> int:
    tests = [
        test_build_plan_sets_day_precise_date_done,
        test_upsert_coalesce_preserves_then_advances,
        test_upsert_tolerates_missing_date_done_key,
        test_advances_past_stale_backfill,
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

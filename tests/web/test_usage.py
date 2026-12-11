"""Tests for web/usage.py + GET /api/usage — lightweight usage visibility.

Proves: login/touch/bump populate one row per email with min/max seen times
and additive counters; the touch heartbeat throttles to one write per email
per window; 'anonymous'/empty emails never land (local dev stays out); the
endpoint returns rows sorted by last_seen; and a fresh usage.db BACKFILLS
from the audit trails (accept stamps, dismissal stamps, sync state).

No network, no pytest. Run directly:
    ./.venv/bin/python tests/web/test_usage.py
"""

from __future__ import annotations

import json
import os
import sqlite3
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

_TMP = Path(tempfile.mkdtemp(prefix="usage_test_"))
os.environ["ATTRIBUTION_DB_PATH"] = str(_TMP / "t.db")
os.environ["USAGE_DB_PATH"] = str(_TMP / "usage.db")
os.environ["REVIEW_MEDIA_DIR"] = str(_TMP / "media")
os.environ["SYNC_STATE_PATH"] = str(_TMP / "sync_state.json")
for var in ("SESSION_SECRET", "GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_SECRET",
            "GOOGLE_REDIRECT_URI", "RAILWAY_ENVIRONMENT"):
    os.environ.pop(var, None)

from fastapi.testclient import TestClient  # noqa: E402

from db import db  # noqa: E402
from web import usage  # noqa: E402
from web.api import app  # noqa: E402

db.init_db()
client = TestClient(app)


def _reset():
    p = Path(os.environ["USAGE_DB_PATH"])
    if p.exists():
        p.unlink()
    usage._last_touch.clear()


def test_login_touch_bump_lifecycle():
    _reset()
    assert usage.record_login("Rafael.Hart@agency.com") is True  # normalized lower
    assert usage.bump("rafael.hart@agency.com", "accepts") is True
    assert usage.bump("rafael.hart@agency.com", "tickets_created") is True
    rows = usage.rows()
    assert len(rows) == 1, rows
    r = rows[0]
    assert r["email"] == "rafael.hart@agency.com"
    assert r["login_count"] == 1 and r["accepts"] == 1 and r["tickets_created"] == 1
    assert r["first_seen"] and r["last_seen"] >= r["first_seen"]
    # junk action names are refused, anonymous/empty emails never land
    assert usage.bump("rafael.hart@agency.com", "nonsense") is False
    assert usage.record_login("anonymous") is False
    assert usage.touch(None) is False
    assert len(usage.rows()) == 1
    print("  ok: login + bumps accumulate on one row; junk/anonymous never lands")


def test_touch_throttles_per_email():
    _reset()
    assert usage.touch("a@agency.com") is True, "first touch writes"
    assert usage.touch("a@agency.com") is False, "second touch inside the window is dropped"
    assert usage.touch("b@agency.com") is True, "the throttle is per-email"
    # a real action resets the heartbeat slot too (it just wrote)
    assert usage.bump("a@agency.com", "syncs") is True
    assert usage.touch("a@agency.com") is False
    # backdate the slot past the window -> the next touch writes again
    import time
    usage._last_touch["a@agency.com"] = time.monotonic() - usage.TOUCH_THROTTLE_S - 1
    assert usage.touch("a@agency.com") is True
    print("  ok: heartbeat throttled per email per window; actions always write")


def test_endpoint_sorted_by_last_seen():
    _reset()
    usage.record_login("older@agency.com")
    # force an older last_seen for determinism
    conn = sqlite3.connect(os.environ["USAGE_DB_PATH"])
    conn.execute("UPDATE user_activity SET last_seen='2026-06-01T00:00:00Z', "
                 "first_seen='2026-06-01T00:00:00Z' WHERE email='older@agency.com'")
    conn.commit()
    conn.close()
    usage.record_login("newer@agency.com")
    out = client.get("/api/usage").json()
    assert out["count"] == 2
    assert [r["email"] for r in out["rows"]] == ["newer@agency.com", "older@agency.com"]
    print("  ok: GET /api/usage -> rows sorted by last_seen desc")


def test_backfill_from_audit_trails():
    _reset()
    # accept stamps in attribution.db
    conn = db.get_connection()
    from scripts.run_orphans import SCHEMA
    conn.execute("DROP TABLE IF EXISTS match_proposals")
    conn.execute(SCHEMA)
    for col in ("accepted_by_user TEXT", "accepted_at TEXT"):
        conn.execute(f"ALTER TABLE match_proposals ADD COLUMN {col}")
    conn.execute(
        "INSERT INTO match_proposals (orphan_content_id, candidate_media_id, rank, decision, "
        "tau, generated_at, accepted_by_user, accepted_at) "
        "VALUES ('o1','111',0,'match',10,'2026-06-10','rafael.hart@agency.com','2026-06-11T10:00:00Z')")
    conn.execute(
        "INSERT INTO match_proposals (orphan_content_id, candidate_media_id, rank, decision, "
        "tau, generated_at, accepted_by_user, accepted_at) "
        "VALUES ('o2','222',0,'match',10,'2026-06-10','anonymous','2026-06-11T11:00:00Z')")
    conn.commit()
    conn.close()
    # dismissal stamps in review_state.db
    rs = Path(os.environ["REVIEW_MEDIA_DIR"]) / "review_state.db"
    rs.parent.mkdir(parents=True, exist_ok=True)
    rconn = sqlite3.connect(rs)
    rconn.execute("CREATE TABLE dismissals (orphan_content_id TEXT, candidate_media_id TEXT,"
                  " dismissed_at TEXT, dismissed_by TEXT,"
                  " PRIMARY KEY (orphan_content_id, candidate_media_id))")
    rconn.execute("INSERT INTO dismissals VALUES ('o3','333','2026-06-11T09:00:00Z',"
                  "'akash.das@agency.com')")
    rconn.commit()
    rconn.close()
    # the last sync's starter
    Path(os.environ["SYNC_STATE_PATH"]).write_text(json.dumps({
        "state": "done", "started_by": "akash.das@agency.com",
        "started_at": "2026-06-11T08:00:00Z", "finished_at": "2026-06-11T08:05:00Z"}))

    rows = {r["email"]: r for r in usage.rows()}  # fresh usage.db -> backfill runs
    assert "anonymous" not in rows, "local-dev stamps never become colleagues"
    rh = rows["rafael.hart@agency.com"]
    assert rh["accepts"] == 1 and rh["login_count"] == 0, rh
    ad = rows["akash.das@agency.com"]
    assert ad["dismissals"] == 1 and ad["syncs"] == 1, ad
    assert ad["first_seen"] == "2026-06-11T08:00:00Z", "earliest trail = first_seen"
    assert ad["last_seen"] == "2026-06-11T09:00:00Z", "latest trail = last_seen"
    print("  ok: fresh usage.db backfills accepts/dismissals/sync starter, skips anonymous")


def main() -> int:
    tests = [
        test_login_touch_bump_lifecycle,
        test_touch_throttles_per_email,
        test_endpoint_sorted_by_last_seen,
        test_backfill_from_audit_trails,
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

"""Tests for the Daily Trend Report upload surface (web/api.py /api/trend-reports/*).

Proves the browser upload path end to end against a temp DB + temp drop dir:
the real 2026-07-10 payload lands with an honest receipt, a same-day re-upload
supersedes (file AND rows), the landed filename derives from report_date (no
client filename to escape with), unknown schema_versions get an honest 422,
junk never touches the drop dir, the 2 MB cap holds, day-over-day continuity
shows in the receipt, and the status endpoint reflects the store. Same policy
as the X CSV drop: NOT WRITE_ENABLED-gated (writes only OUR drop dir + OUR
SQLite). No pytest. Run directly:
    ./.venv/bin/python tests/web/test_trend_upload.py
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

_TMP = Path(tempfile.mkdtemp(prefix="trend_upload_test_"))
DROP = _TMP / "drop"
os.environ["ATTRIBUTION_DB_PATH"] = str(_TMP / "t.db")
os.environ["TREND_REPORTS_DIR"] = str(DROP)
os.environ.pop("WRITE_ENABLED", None)  # prove the surface is NOT behind the flag
for var in ("SESSION_SECRET", "GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_SECRET",
            "GOOGLE_REDIRECT_URI", "RAILWAY_ENVIRONMENT"):
    os.environ.pop(var, None)  # auth unconfigured-open, like the rest of the suite

from fastapi.testclient import TestClient  # noqa: E402

from db import db  # noqa: E402
from web.api import app  # noqa: E402

db.init_db()
client = TestClient(app)

FIXTURE = ROOT / "tests" / "fixtures" / "trend_report_2026-07-10.json"
PAYLOAD_BYTES = FIXTURE.read_bytes()


def payload(**over) -> dict:
    obj = json.loads(FIXTURE.read_text(encoding="utf-8"))
    obj.update(over)
    return obj


def upload(content: bytes):
    return client.post("/api/trend-reports/upload", content=content,
                       headers={"Content-Type": "application/json"})


def upload_json(obj) -> "object":
    return upload(json.dumps(obj, ensure_ascii=False).encode("utf-8"))


def store_days() -> dict[str, int]:
    conn = db.get_connection()
    try:
        return dict(conn.execute(
            "SELECT report_date, COUNT(*) FROM trend_report_items "
            "WHERE kind='trend' GROUP BY report_date").fetchall())
    finally:
        conn.close()


def test_happy_upload_lands_the_real_payload():
    r = upload(PAYLOAD_BYTES)
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["ok"] is True and out["report_date"] == "2026-07-10"
    assert out["saved_as"] == "trend_report_2026-07-10.json" and out["replaced"] is False
    assert out["quiet_day"] is False
    assert out["report"] == {"trends": 9, "briefs": 0, "continuing": 0}
    assert (DROP / "trend_report_2026-07-10.json").exists(), (
        "the report must land in the drop dir for future sync sweeps")
    assert store_days() == {"2026-07-10": 9}
    assert out["store"]["reports"] == 1 and out["store"]["trend_rows"] == 9
    assert out["store"]["latest_report_date"] == "2026-07-10"
    assert out["store"]["latest"] == {"trends": 9, "briefs": 0, "quiet_day": False}


def test_same_day_reupload_supersedes():
    smaller = payload()
    smaller["unmatched_trends"] = smaller["unmatched_trends"][:2]
    r = upload_json(smaller)
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["replaced"] is True, "the derived filename makes a same-day re-upload overwrite"
    assert store_days() == {"2026-07-10": 2}, "rows must be replaced, not merged"
    files = sorted(p.name for p in DROP.glob("*.json"))
    assert files == ["trend_report_2026-07-10.json"], "one file per report day"
    # restore the full fixture for later tests
    assert upload(PAYLOAD_BYTES).status_code == 200
    assert store_days() == {"2026-07-10": 9}


def test_next_day_report_shows_continuity():
    nextday = payload(report_date="2026-07-11")
    nextday["unmatched_trends"] = [
        t for t in nextday["unmatched_trends"]
        if t["id"] in ("world-cup-soccer-2026", "bb28-big-brother")
    ] + [{"id": "fresh-thing", "trend_name": "Fresh thing", "platforms": ["x"],
          "momentum": "spiking"}]
    r = upload_json(nextday)
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["report"] == {"trends": 3, "briefs": 0, "continuing": 2}, (
        "two ids recur from 07-10 — the receipt must say so")
    assert store_days() == {"2026-07-10": 9, "2026-07-11": 3}, "days accumulate"
    assert out["store"]["reports"] == 2 and out["store"]["latest_report_date"] == "2026-07-11"
    # distinct trends: 9 + fresh-thing (the 2 continuing ids are the same trends)
    assert out["store"]["distinct_trends"] == 10 and out["store"]["trend_rows"] == 12


def test_unknown_schema_version_is_an_honest_422():
    r = upload_json(payload(schema_version=2))
    assert r.status_code == 422, r.text
    d = r.json()["detail"]
    assert "nothing stored" in d["message"]
    assert any("schema_version" in e and "version(s) 1" in e for e in d["errors"]), d


def test_rejects_junk_without_touching_the_drop_dir():
    before = sorted(p.name for p in DROP.glob("*"))
    days_before = store_days()
    for content, why in (
        (b"\x00\x01 not json", "binary junk"),
        (b"", "empty body"),
        (b'"just a string"', "JSON but not an object"),
        (b"[1,2,3]", "JSON array, not a report"),
        (json.dumps(payload(report_date="10 July 2026")).encode(), "bad report_date"),
        (json.dumps(payload(unmatched_trends=[{"trend_name": "no id"}])).encode(), "id-less trend"),
    ):
        r = upload(content)
        assert r.status_code == 422, f"{why}: expected 422, got {r.status_code}"
    assert sorted(p.name for p in DROP.glob("*")) == before, (
        "a refused upload must not stage anything")
    assert store_days() == days_before
    assert not list(DROP.glob(".staging_*")), "staging residue left in the drop dir"


def test_size_cap_holds():
    r = upload(b"x" * (2 * 1024 * 1024 + 1))
    assert r.status_code == 413, r.status_code


def test_status_reflects_store_and_drop_dir():
    r = client.get("/api/trend-reports/status")
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["reports"] == 2 and out["trend_rows"] == 12 and out["distinct_trends"] == 10
    assert out["latest_report_date"] == "2026-07-11"
    assert out["drop_dir"] == str(DROP)
    assert set(out["files"]) == {"trend_report_2026-07-10.json", "trend_report_2026-07-11.json"}
    assert out["last_ingested_at"], "ingest stamps must surface"


def main() -> int:
    tests = [
        test_happy_upload_lands_the_real_payload,
        test_same_day_reupload_supersedes,
        test_next_day_report_shows_continuity,
        test_unknown_schema_version_is_an_honest_422,
        test_rejects_junk_without_touching_the_drop_dir,
        test_size_cap_holds,
        test_status_reflects_store_and_drop_dir,
    ]
    failed = 0
    for fn in tests:
        try:
            fn()
            print(f"  PASS: {fn.__name__}")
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

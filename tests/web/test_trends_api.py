"""Tests for the /trends read surface (web/api.py /api/trends/* + the redirect).

Proves against a temp DB + temp thumb dir: the reports index (newest first,
server-computed staleness so the banner can't do its own date math), the
per-day payload endpoint (verbatim stored payload, thumb URLs already
rewritten), the authed thumb route (strict date + <sha16>.<ext> validation —
no traversal is expressible; 404 feeds the component's onError fallback), and
the literal /trends URL redirecting onto the hash route. Read-only: these
routes never write. No pytest. Run directly:
    ./.venv/bin/python tests/web/test_trends_api.py
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

_TMP = Path(tempfile.mkdtemp(prefix="trends_api_test_"))
DROP = _TMP / "drop"
THUMBS = _TMP / "thumbs"
os.environ["ATTRIBUTION_DB_PATH"] = str(_TMP / "t.db")
os.environ["TREND_REPORTS_DIR"] = str(DROP)
os.environ["TREND_MIRROR_DIR"] = str(_TMP / "mirror")
os.environ["TREND_THUMBS_DIR"] = str(THUMBS)
for var in ("SESSION_SECRET", "GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_SECRET",
            "GOOGLE_REDIRECT_URI", "RAILWAY_ENVIRONMENT"):
    os.environ.pop(var, None)  # auth unconfigured-open, like the rest of the suite

from fastapi.testclient import TestClient  # noqa: E402

from db import db  # noqa: E402
from ingest import trend_mirror as tm  # noqa: E402
from web.api import app  # noqa: E402

db.init_db()
client = TestClient(app)

SAMPLE_BYTES = (ROOT / "pulse" / "report-2026-07-13.json").read_bytes()
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16


def test_empty_store_is_an_honest_empty_index():
    before = datetime.now(timezone.utc).date().isoformat()
    r = client.get("/api/trends/reports")
    after = datetime.now(timezone.utc).date().isoformat()
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["count"] == 0 and body["reports"] == []
    assert body["latest"] is None and body["days_old"] is None
    assert body["stale"] is False  # an empty store is a setup state, not staleness
    assert body["today_utc"] in (before, after)  # tolerate a UTC-midnight run


def test_staleness_verdict_respects_the_pull_schedule():
    # Pure helper — the banner's cry-wolf guard. Yesterday-as-newest is HEALTHY
    # until today's report is due; 2+ days is always stale. The threshold is
    # DERIVED from the pull schedule (PULL_AT_UTC + grace) so a schedule move
    # can never orphan it — pinned here.
    from ingest.trend_pull import EXPECTED_BY_UTC, PULL_AT_UTC
    from web.api import _trend_staleness
    pull_min = PULL_AT_UTC[0] * 60 + PULL_AT_UTC[1]
    exp_min = EXPECTED_BY_UTC[0] * 60 + EXPECTED_BY_UTC[1]
    assert pull_min < exp_min <= pull_min + 60, (PULL_AT_UTC, EXPECTED_BY_UTC)

    at = lambda d, h, m=30: datetime(2026, 7, d, h, m, tzinfo=timezone.utc)  # noqa: E731
    assert _trend_staleness("2026-07-16", now=at(16, 9)) == (0, False)    # today's landed
    assert _trend_staleness("2026-07-15", now=at(16, 9)) == (1, False)    # healthy morning
    assert _trend_staleness("2026-07-15", now=at(16, 14)) == (1, True)    # today's overdue
    # the boundary is minute-precise at EXPECTED_BY_UTC
    eh, em = EXPECTED_BY_UTC
    just_before = at(16, eh, em - 1) if em else at(16, eh - 1, 59)
    assert _trend_staleness("2026-07-15", now=just_before) == (1, False)
    assert _trend_staleness("2026-07-15", now=at(16, eh, em)) == (1, True)
    assert _trend_staleness("2026-07-14", now=at(16, 9)) == (2, True)     # always stale
    assert _trend_staleness(None, now=at(16, 9)) == (None, False)
    assert _trend_staleness("garbage", now=at(16, 9)) == (None, False)


def test_index_names_the_pull_schedule():
    # The banner renders the SERVER's pull_utc — this pins the middle link of
    # the PULL_AT_UTC -> pull_utc -> banner chain (the JSX pin covers the end).
    from ingest.trend_pull import PULL_AT_UTC
    body = client.get("/api/trends/reports").json()
    assert body["pull_utc"] == f"{PULL_AT_UTC[0]:02d}:{PULL_AT_UTC[1]:02d}"


def test_missing_report_is_404():
    assert client.get("/api/trends/report/2026-07-13").status_code == 404
    assert client.get("/api/trends/report/not-a-date").status_code == 404


def _seed():
    conn = db.get_connection()
    try:
        r = tm.ingest_bytes(SAMPLE_BYTES, "report-2026-07-13.json", conn,
                            source_modified_time="2026-07-13T13:09:49Z",
                            thumbs_dir=THUMBS, drop_dir=DROP,
                            fetch=lambda url: (PNG, "image/png"))
        assert r["ok"], r
    finally:
        conn.close()


def test_index_reflects_the_store_with_staleness():
    _seed()
    r = client.get("/api/trends/reports")
    assert r.status_code == 200
    body = r.json()
    assert body["count"] == 1 and body["latest"] == "2026-07-13"
    row = body["reports"][0]
    assert row["report_date"] == "2026-07-13" and row["quiet_day"] is False
    assert row["thumbs_cached"] == 12 and row["thumbs_missed"] == 0
    assert row["adapter_outcome"] == "written"
    # compare against the response's OWN clock — immune to a midnight straddle
    today = datetime.strptime(body["today_utc"], "%Y-%m-%d").date()
    expect = (today - datetime.strptime("2026-07-13", "%Y-%m-%d").date()).days
    assert body["days_old"] == expect, (body["days_old"], expect)
    assert body["stale"] is True  # a 3+-day-old newest report is stale at any hour


def test_report_payload_is_served_verbatim_with_rewritten_thumbs():
    r = client.get("/api/trends/report/2026-07-13")
    assert r.status_code == 200
    body = r.json()
    p = body["payload"]
    assert p["report_date"] == "2026-07-13"
    assert p["big_one"]["lead_preview"]["image_url"].startswith("/api/trends/thumb/2026-07-13/")
    # non-image links untouched; unknown top-level fields survive verbatim
    assert p["tiktok_sounds"][0]["video_url"].startswith("https://www.tiktok.com/")
    assert p["preview_note"] == json.loads(SAMPLE_BYTES)["preview_note"]
    assert body["source_file"] == "report-2026-07-13.json"
    assert body["adapter_outcome"] == "written"


def test_thumb_route_serves_cached_bytes_and_404s_everything_else():
    p = json.loads(client.get("/api/trends/report/2026-07-13").text)["payload"]
    thumb_path = p["big_one"]["lead_preview"]["image_url"]
    r = client.get(thumb_path)
    assert r.status_code == 200 and r.headers["content-type"] == "image/png"
    assert r.content == PNG
    assert r.headers["cache-control"] == "private, max-age=86400"

    # strict validation: absent file, non-hex name, wrong ext, bad date -> 404
    assert client.get("/api/trends/thumb/2026-07-13/aaaaaaaaaaaaaaaa.png").status_code == 404
    assert client.get("/api/trends/thumb/2026-07-13/evil.png").status_code == 404
    assert client.get("/api/trends/thumb/2026-07-13/aaaaaaaaaaaaaaaa.svg").status_code == 404
    assert client.get("/api/trends/thumb/not-a-date/aaaaaaaaaaaaaaaa.png").status_code == 404


def test_trends_redirects_to_the_hash_route():
    r = client.get("/trends", follow_redirects=False)
    assert r.status_code in (302, 307), r.status_code
    assert r.headers["location"] == "/#s=trends"


def main() -> int:
    tests = [
        test_empty_store_is_an_honest_empty_index,
        test_staleness_verdict_respects_the_pull_schedule,
        test_index_names_the_pull_schedule,
        test_missing_report_is_404,
        test_index_reflects_the_store_with_staleness,
        test_report_payload_is_served_verbatim_with_rewritten_thumbs,
        test_thumb_route_serves_cached_bytes_and_404s_everything_else,
        test_trends_redirects_to_the_hash_route,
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

"""Tests for /api/plays — the weekly brief, act-now feed, and status writes.

Pins:
  1. HONEST EMPTY STATES — a week with nothing reports how many trends were
     tracked; a deployment with no trend tables says so (tables_present=false),
     never zeros-as-facts.
  2. ACT-NOW is literal — only fresh plays whose momentum string is exactly
     spiking/building; unknown momentum never reads as urgent.
  3. ONE CARD PER TREND — the latest report's play wins the render.
  4. STATUS WRITES are manual-only, session-stamped, and can never create a
     play (404 on unknown key, 422 on unknown status).

No network, no pytest. Run directly:
    ./.venv/bin/python tests/web/test_plays_api.py
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

_TMP = tempfile.mkdtemp(prefix="plays_api_test_")
os.environ["ATTRIBUTION_DB_PATH"] = str(Path(_TMP) / "test.db")
os.environ.pop("PLAY_FRESHNESS_CHECK_ENABLED", None)

from fastapi.testclient import TestClient  # noqa: E402

from db import db  # noqa: E402
from ingest import plays as ingest_plays  # noqa: E402
from web.api import app  # noqa: E402

client = TestClient(app)


def reset_db():
    path = Path(os.environ["ATTRIBUTION_DB_PATH"])
    for suffix in ("", "-wal", "-shm"):
        p = Path(str(path) + suffix)
        if p.exists():
            p.unlink()
    db.init_db()


def _seed_play(report_date: str, trend_id: str, momentum: str = "building",
               status: str = "fresh", score: float = 2.0, tier: str = "B") -> None:
    conn = db.get_connection()
    d = datetime.strptime(report_date, "%Y-%m-%d").date()
    wk = ingest_plays.week_start(d).isoformat()
    conn.execute(
        """INSERT OR REPLACE INTO plays
           (trend_id, report_date, week_start, created_at, tier, trend_name,
            platforms, momentum, why_now, evidence_links, claim, evidence,
            coverage_through, asset_watch_url, score, status, freshness)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (trend_id, report_date, wk, "2026-07-14T00:00:00Z", tier,
         trend_id.replace("-", " ").title(), json.dumps(["x"]), momentum, "why",
         json.dumps(["https://x.com/search?q=t"]),
         f'On Founder\'s channel, "{trend_id}" comes up across 5 videos.',
         json.dumps({"channel_material": [], "published_packaging": [],
                     "archival_only": True}),
         "2026-03-31", "https://www.youtube.com/watch?v=abc&t=1s",
         score, status, "unchecked"))
    conn.execute("INSERT OR IGNORE INTO trend_reports (report_date, schema_version,"
                 " quiet_day, briefs_count, trends_count) VALUES (?,1,0,0,1)",
                 (report_date,))
    conn.execute("INSERT OR REPLACE INTO trend_report_items (report_date, trend_id,"
                 " kind, trend_name, platforms, momentum, raw) VALUES (?,?,?,?,?,?,?)",
                 (report_date, trend_id, "trend", trend_id, json.dumps(["x"]),
                  momentum, "{}"))
    conn.commit()
    conn.close()


def _today() -> str:
    return datetime.now(timezone.utc).date().isoformat()


def _last_week() -> str:
    return (datetime.now(timezone.utc).date() - timedelta(days=9)).isoformat()


def test_abstain_week_reports_tracked_count_never_pads():
    reset_db()
    conn = db.get_connection()
    conn.execute("INSERT INTO trend_reports (report_date, schema_version, quiet_day,"
                 " briefs_count, trends_count) VALUES (?,1,0,0,2)", (_today(),))
    for tid in ("t1", "t2"):
        conn.execute("INSERT INTO trend_report_items (report_date, trend_id, kind,"
                     " trend_name, raw) VALUES (?,?,?,?,?)",
                     (_today(), tid, "trend", tid, "{}"))
    conn.commit()
    conn.close()
    r = client.get("/api/plays").json()
    assert r["tables_present"] is True
    assert r["plays"] == [] and r["tracked"] == 2, r
    print("  ok: an abstain week reports its tracked count — never padded")


def test_act_now_is_literal_and_fresh_only():
    reset_db()
    _seed_play(_today(), "spikes", momentum="spiking")
    _seed_play(_today(), "builds", momentum="building")
    _seed_play(_today(), "sustains", momentum="sustained")
    _seed_play(_today(), "weird", momentum="meteoric?!")
    _seed_play(_today(), "acted-on", momentum="spiking", status="acted")
    _seed_play(_today(), "aged", momentum="spiking", status="aged_out")
    r = client.get("/api/plays").json()
    assert {p["trend_id"] for p in r["act_now"]} == {"spikes", "builds"}, r["act_now"]
    assert len(r["plays"]) == 6, "the brief still shows every play this week"
    print("  ok: act-now = fresh ∧ literal spiking/building, nothing else")


def test_one_card_per_trend_latest_report_wins():
    reset_db()
    today = datetime.now(timezone.utc).date()
    d1, d2 = (today - timedelta(days=1)).isoformat(), today.isoformat()
    if ingest_plays.week_start(today - timedelta(days=1)) != ingest_plays.week_start(today):
        d1 = d2  # week boundary edge: keep both in the same week for this test
    _seed_play(d1, "t", momentum="building", score=2.0)
    _seed_play(d2, "t", momentum="spiking", score=3.0)
    r = client.get("/api/plays").json()
    cards = [p for p in r["plays"] if p["trend_id"] == "t"]
    assert len(cards) == 1 and cards[0]["report_date"] == d2, cards
    print("  ok: one card per trend — the latest report's play wins the render")


def test_status_write_is_stamped_and_bounded():
    reset_db()
    _seed_play(_today(), "t", momentum="building")
    r = client.post("/api/plays/status", json={
        "trend_id": "t", "report_date": _today(), "status": "acted"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["status"] == "acted" and body["status_reason"] == "manual"
    # undo returns to fresh with the undo recorded
    r2 = client.post("/api/plays/status", json={
        "trend_id": "t", "report_date": _today(), "status": "fresh"})
    assert r2.json()["status_reason"] == "manual_undo"
    # bounded: unknown status 422, unknown play 404 (writes can't create plays)
    assert client.post("/api/plays/status", json={
        "trend_id": "t", "report_date": _today(), "status": "bogus"}).status_code == 422
    assert client.post("/api/plays/status", json={
        "trend_id": "nope", "report_date": _today(), "status": "acted"}).status_code == 404
    print("  ok: status writes are manual, bounded, and can never create a play")


def test_undo_cannot_resurrect_an_auto_aged_play():
    """'fresh' is strictly the undo of a MANUAL mark — resurrecting an
    auto-aged play would flicker (the composer re-ages it next sync)."""
    reset_db()
    _seed_play(_today(), "t", momentum="building", status="aged_out")
    r = client.post("/api/plays/status", json={
        "trend_id": "t", "report_date": _today(), "status": "fresh"})
    assert r.status_code == 409, r.text
    print("  ok: undo cannot resurrect an auto-aged play (409)")


def test_stale_freshness_is_vetoed_out_of_act_now():
    """A Grok 'stale' verdict must DEMOTE — a play it vetoed can't keep its
    ACT NOW badge, or the gate would be decoration."""
    reset_db()
    _seed_play(_today(), "live-one", momentum="spiking")
    _seed_play(_today(), "peaked", momentum="spiking")
    conn = db.get_connection()
    conn.execute("UPDATE plays SET freshness='stale' WHERE trend_id='peaked'")
    conn.commit(); conn.close()
    r = client.get("/api/plays").json()
    assert {p["trend_id"] for p in r["act_now"]} == {"live-one"}, r["act_now"]
    slim = client.get("/api/plays?scope=act_now").json()
    assert {p["trend_id"] for p in slim["act_now"]} == {"live-one"}
    assert "archive" not in slim, "scope=act_now must not carry the full brief"
    print("  ok: a stale verdict vetoes act-now (full + scoped payloads agree)")


def test_brief_week_anchors_to_the_latest_landed_report():
    """T+1 feed: on the first day(s) of a Sun–Sat week the newest report is
    LAST week's — the brief must show that report's plays, not an abstain over
    an empty wall-clock week."""
    reset_db()
    d = _last_week()   # 9 days ago: in a prior Sun–Sat week, latest landed report
    _seed_play(d, "t", momentum="building")
    r = client.get("/api/plays").json()
    assert r["week"]["start"] == ingest_plays.week_start(
        datetime.strptime(d, "%Y-%m-%d").date()).isoformat(), r["week"]
    assert [p["trend_id"] for p in r["plays"]] == ["t"], (
        "the latest report's plays are THE brief, never hidden behind an abstain")
    assert r["tracked"] == 1, r
    print("  ok: the brief week anchors to the latest landed report, not the wall clock")


def test_archive_and_accountability_from_past_weeks_only():
    reset_db()
    _seed_play(_last_week(), "old-play", momentum="building", status="aged_out")
    _seed_play(_today(), "new-play", momentum="building")
    r = client.get("/api/plays").json()
    assert len(r["archive"]) == 1 and r["archive"][0]["plays"][0]["trend_id"] == "old-play"
    acc = r["accountability"]
    assert [a["trend_id"] for a in acc] == ["old-play"], acc
    assert all(a["trend_id"] != "new-play" for a in acc), (
        "a live week's play must not get an accountability line yet")
    print("  ok: archive + accountability render from past weeks only")


def main() -> int:
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    failed = 0
    print(f"running {len(tests)} plays-API tests\n")
    for t in tests:
        try:
            t()
        except AssertionError as exc:
            failed += 1
            print(f"  FAIL: {t.__name__}: {exc}")
        except Exception as exc:  # noqa: BLE001
            failed += 1
            print(f"  ERROR: {t.__name__}: {type(exc).__name__}: {exc}")
    print("\n" + "=" * 50)
    print("ALL PASSED" if not failed else f"{failed} TEST(S) FAILED")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())

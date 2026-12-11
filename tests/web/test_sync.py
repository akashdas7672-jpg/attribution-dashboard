"""Tests for the on-demand sync job (web/syncjob.py + /api/sync*).

Fake source runners — no network, no real ingest. Proves: async start +
completion with audit, single-flight join, the 10-minute cooldown (and that
FAILURES don't cool down), honest error surfacing, restart-interrupted
honesty, freshness stamps, and that the endpoints are NOT WRITE_ENABLED-gated.

Run: ./.venv/bin/python tests/web/test_sync.py
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

_TMP = Path(tempfile.mkdtemp(prefix="sync_test_"))
os.environ["ATTRIBUTION_DB_PATH"] = str(_TMP / "t.db")
os.environ["SYNC_STATE_PATH"] = str(_TMP / "sync_state.json")
for var in ("SESSION_SECRET", "GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_SECRET",
            "GOOGLE_REDIRECT_URI", "RAILWAY_ENVIRONMENT", "WRITE_ENABLED"):
    os.environ.pop(var, None)

from fastapi.testclient import TestClient  # noqa: E402

from db import db  # noqa: E402
from web import syncjob  # noqa: E402
from web.api import app  # noqa: E402

db.init_db()
client = TestClient(app)

# These tests predate Path A (#3), which added "air_meta" to syncjob.SOURCES.
# air_meta was REMOVED 2026-09-26 — superseded by air_replica, which reads the
# same A.I.R. table without Path A's guarded subset. Its freshness stamp now
# reads source_system='air', the actual spine.
# Every test here mocks RUNNERS = {clickup, sprout}; pin SOURCES to that pair so a
# default-source run doesn't KeyError on the unmocked runners. REFRESH_SOURCES —
# what a dashboard click asks for — is pinned to the same pair for the same
# reason; its REAL contents are asserted separately in
# test_button_never_reaches_a_vendor below, against the unpatched module.
_REAL_SOURCES = syncjob.SOURCES
_REAL_REFRESH = syncjob.REFRESH_SOURCES
syncjob.SOURCES = ("clickup", "sprout")
syncjob.REFRESH_SOURCES = ("clickup", "sprout")


def test_button_never_reaches_a_vendor():
    """A dashboard click must not fan out to Sprout, Publer, Meta or Drive.

    Pulse sits downstream of A.I.R.; a manual pull from a platform is done in
    A.I.R., which owns the post dataset (operator, 2026-09-24). The button used
    to request every source, so one click hit five vendors on behalf of whoever
    pressed it. This asserts the real constant, not the patched one.
    """
    VENDOR = {"sprout", "sprout_profiles", "publer", "graph_weekly",
              "xcsv_sweep", "trend_mirror", "transcript_sweep", "drive_durations"}
    leaked = VENDOR & set(_REAL_REFRESH)
    assert not leaked, f"the Sync button would reach these vendors: {sorted(leaked)}"
    assert set(_REAL_REFRESH) <= set(_REAL_SOURCES), "REFRESH_SOURCES names a source that does not exist"
    # It must still do something useful: A.I.R.'s state and the ticket side.
    for required in ("clickup", "air_replica"):
        assert required in _REAL_REFRESH, required
    print("  ok: the Sync button pulls A.I.R. + tickets only, never a vendor API")


def _reset(state=None):
    """Fresh module state between tests (and optionally a pre-seeded file)."""
    syncjob._loaded = False
    syncjob._state = {"state": "idle"}
    p = Path(os.environ["SYNC_STATE_PATH"])
    if state is None:
        p.unlink(missing_ok=True)
    else:
        p.write_text(json.dumps(state))


def _wait_done(timeout=3.0):
    t0 = time.time()
    while time.time() - t0 < timeout:
        s = syncjob.status()
        if s["state"] in ("done", "failed"):
            return s
        time.sleep(0.02)
    raise AssertionError(f"job never finished: {syncjob.status()}")


def test_happy_path_async_with_audit_and_freshness():
    _reset()
    calls = []
    syncjob.RUNNERS = {"clickup": lambda: calls.append("clickup"),
                       "sprout": lambda: calls.append("sprout")}
    r = client.post("/api/sync", json={})
    assert r.status_code == 200 and r.json()["state"] == "running", r.text
    assert r.json()["started_by"] == "anonymous"  # local open mode; hosted = session email
    s = _wait_done()
    assert s["state"] == "done" and calls == ["clickup", "sprout"], (s, calls)
    assert s["summary"]["clickup"]["ok"] and s["summary"]["sprout"]["ok"]
    st = client.get("/api/sync/status").json()
    assert st["state"] == "done" and "freshness" in st
    # freshness() reports a stamp per real source (clickup/sprout/meta), independent
    # of which sources this run exercised — `air` is present with a None stamp.
    assert set(st["freshness"].keys()) == {"clickup", "sprout", "air"}
    print("  ok: POST starts async, completes with per-source summary + audit + freshness")


def test_cooldown_after_done_but_not_after_failure():
    _reset()
    syncjob.RUNNERS = {"clickup": lambda: None, "sprout": lambda: None}
    client.post("/api/sync", json={})
    _wait_done()
    r = client.post("/api/sync", json={}).json()
    assert r["state"] == "cooldown" and 0 < r["cooldown_remaining_s"] <= 600, r
    st = client.get("/api/sync/status").json()
    assert st["cooldown_remaining_s"] > 0
    # Failures must NOT cool down — you fix the cause and retry immediately.
    _reset()
    syncjob.RUNNERS = {"clickup": lambda: (_ for _ in ()).throw(RuntimeError("token expired")),
                       "sprout": lambda: None}
    client.post("/api/sync", json={})
    s = _wait_done()
    assert s["state"] == "failed" and "token expired" in s["error"], s
    assert s["summary"]["sprout"]["ok"] is True  # partial outcomes stay visible
    r = client.post("/api/sync", json={}).json()
    assert r["state"] == "running", "a failed sync must be retryable instantly"
    _wait_done()
    print("  ok: 10-min cooldown after done; failures surface honestly and retry instantly")


def test_single_flight_joins_the_running_job():
    _reset()
    syncjob.RUNNERS = {"clickup": lambda: time.sleep(0.4), "sprout": lambda: None}
    first = client.post("/api/sync", json={"sources": ["clickup"]}).json()
    assert first["state"] == "running" and first["sources"] == ["clickup"]
    second = client.post("/api/sync", json={}).json()
    assert second.get("joined") is True and second["state"] == "running", second
    assert second["started_by"] == first["started_by"]
    _wait_done()
    print("  ok: concurrent clicks JOIN the running job (single-flight, starter preserved)")


def test_restart_marks_stale_running_as_interrupted():
    _reset(state={"state": "running", "sources": ["clickup"], "started_by": "ghost@agency.com",
                  "started_at": "2026-06-10T00:00:00+00:00", "summary": {}})
    s = syncjob.status()
    assert s["state"] == "failed" and "interrupted" in s["error"], s
    print("  ok: a stale 'running' from a dead container reads as failed/interrupted")


def test_unknown_sources_fall_back_and_writes_flag_irrelevant():
    _reset()
    assert "WRITE_ENABLED" not in os.environ  # the whole file runs with writes OFF
    ran = []
    syncjob.RUNNERS = {"clickup": lambda: ran.append("clickup"),
                       "sprout": lambda: ran.append("sprout")}
    r = client.post("/api/sync", json={"sources": ["nonsense"]}).json()
    # Falls back to REFRESH_SOURCES (the safe set), never to every source — a
    # typo must not be the thing that fans a click out to five vendor APIs.
    assert r["state"] == "running" and set(r["sources"]) == set(syncjob.REFRESH_SOURCES), r
    _wait_done()
    assert ran == ["clickup", "sprout"]
    print("  ok: junk sources fall back to the refresh set; endpoint independent of WRITE_ENABLED")


def main() -> int:
    tests = [test_button_never_reaches_a_vendor,
             test_happy_path_async_with_audit_and_freshness,
             test_cooldown_after_done_but_not_after_failure,
             test_single_flight_joins_the_running_job,
             test_restart_marks_stale_running_as_interrupted,
             test_unknown_sources_fall_back_and_writes_flag_irrelevant]
    failed = 0
    for fn in tests:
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

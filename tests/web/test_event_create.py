"""Tests for /api/events/create/* (web/event_create.py) — the Events screen's
confirm-before-create Parent Event write.

Covers: route registration (incl. no shadowing of /api/events/{task_id}), the
WRITE_ENABLED gate, the pure resolver (date/era/name/footage validation, the
detector round-trip, the duplicate guard incl. pre-migration honesty), the
create happy path (top-level task, footage custom field, read-back verify,
registry write-through mirror -> /api/events shows the new event immediately),
the not-ready 422 (nothing written), and the read-back-failure honesty
(created:true, verified:false — never papered over). No network, no pytest:
    ./.venv/bin/python tests/web/test_event_create.py
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

os.environ["ATTRIBUTION_DB_PATH"] = str(Path(tempfile.mkdtemp(prefix="evcreate_test_")) / "t.db")
os.environ["USAGE_DB_PATH"] = str(Path(tempfile.mkdtemp(prefix="usage_iso_")) / "usage.db")
for var in ("SESSION_SECRET", "GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_SECRET",
            "GOOGLE_REDIRECT_URI", "RAILWAY_ENVIRONMENT", "WRITE_ENABLED"):
    os.environ.pop(var, None)

import requests  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from db import db  # noqa: E402
from web import api  # noqa: E402
from web import event_create as ec  # noqa: E402
from ingest import clickup_write as cw  # noqa: E402
from ingest.clickup import PARENT_EVENTS_LIST_ID  # noqa: E402

client = TestClient(api.app)
db.init_db()


def _seed_registry():
    conn = db.get_connection()
    try:
        conn.execute("DELETE FROM parent_events")
        conn.execute(
            "INSERT INTO parent_events (task_id, name, event_name, event_date, era, "
            "status, clickup_url, first_seen, last_seen) VALUES "
            "('EX1', '2026-09-01 | Ed Mylett', 'Ed Mylett', '2026-09-01', 'live', "
            "'standby', 'https://app.clickup.com/t/EX1', "
            "'2026-07-01T00:00:00+00:00', '2026-07-01T00:00:00+00:00')")
        conn.commit()
    finally:
        conn.close()


class FakeEventClient:
    """WriteClient stand-in: serves the live-duplicate LIST scan, records the
    create POST, serves the read-back GET. `readback_name` overrides what
    GET /task returns (drift simulation); `fail_readback` raises a TRANSPORT
    error (ConnectionError — deliberately NOT HTTPError, proving the broadened
    catch); `list_tasks` seeds the live exact-name duplicate scan; `drop_footage`
    simulates ClickUp silently dropping the custom field; `post_exc` raises on
    the create POST itself (the ambiguous-outcome path)."""

    def __init__(self, readback_name=None, fail_readback=False, list_tasks=None,
                 drop_footage=False, post_exc=None):
        self.readback_name = readback_name
        self.fail_readback = fail_readback
        self.list_tasks = list_tasks or []
        self.drop_footage = drop_footage
        self.post_exc = post_exc
        self.posts: list[tuple] = []
        self._body: dict = {}

    def post(self, path, body):
        if self.post_exc:
            raise self.post_exc
        self.posts.append((path, body))
        self._body = body
        return {"id": "evt123", "url": "https://app.clickup.com/t/evt123"}

    def get(self, path, params=None):
        if path.startswith("/list/"):  # the live duplicate scan
            return {"tasks": self.list_tasks, "last_page": True}
        if self.fail_readback:
            raise requests.ConnectionError("read timed out")
        fields = [] if self.drop_footage else [
            {"id": f["id"], "value": f["value"]}
            for f in self._body.get("custom_fields") or []]
        return {"id": "evt123", "name": self.readback_name or self._body.get("name"),
                "status": {"status": "standby"},
                "url": "https://app.clickup.com/t/evt123", "custom_fields": fields}


def _patch(**kw):
    fc = FakeEventClient(**kw)
    api._write_client = lambda: (cw, fc, "9399999001")
    return fc


GOOD = {"event_date": "2026-10-05", "event_name": "Future Summit",
        "footage_url": "https://drive.google.com/drive/folders/1Hvhapsf"}


# --------------------------------------------------------------------------- #
def test_routes_and_write_flag():
    by_path = {}
    for r in api.app.routes:
        p = getattr(r, "path", "")
        if p.startswith("/api/events"):
            by_path.setdefault(p, set()).update(m for m in (getattr(r, "methods", None) or ())
                                                if m != "HEAD")
    assert by_path.get("/api/events/create") == {"POST"}, by_path
    assert by_path.get("/api/events/create/preview") == {"POST"}
    assert by_path.get("/api/events/create/context") == {"GET"}
    # WRITE_ENABLED is off (popped at module top): the whole surface 403s...
    assert client.get("/api/events/create/context").status_code == 403
    assert client.post("/api/events/create/preview", json=GOOD).status_code == 403
    assert client.post("/api/events/create", json=GOOD).status_code == 403
    # ...and the read-only events surface is untouched by the new routes
    # (no shadowing: /api/events/{task_id} still 404s an unknown id).
    assert client.get("/api/events").status_code == 200
    assert client.get("/api/events/NOPE").status_code == 404
    print("  ok: routes registered, WRITE_ENABLED gate, no route shadowing")


def test_resolver_pure():
    live = [{"task_id": "EX1", "name": "2026-09-01 | Ed Mylett",
             "event_name": "Ed Mylett", "event_date": "2026-09-01",
             "clickup_url": None}]
    # happy path: composed + detector-valid + ready
    r = ec.resolve_event(dict(GOOD), live)
    assert r["ready"] and r["name"] == "2026-10-05 | Future Summit", r
    assert r["detector_valid"] and r["era"] == "live" and not r["duplicates"]
    assert r["list"]["id"] == PARENT_EVENTS_LIST_ID
    # date validation
    assert not ec.resolve_event({**GOOD, "event_date": ""}, live)["ready"]
    assert not ec.resolve_event({**GOOD, "event_date": "2026-13-45"}, live)["ready"]
    assert not ec.resolve_event({**GOOD, "event_date": "10/05/2026"}, live)["ready"]
    r = ec.resolve_event({**GOOD, "event_date": "2025-12-31"}, live)
    assert not r["ready"] and "archive-era" in r["errors"][0]
    # name validation
    assert not ec.resolve_event({**GOOD, "event_name": "  "}, live)["ready"]
    assert not ec.resolve_event({**GOOD, "event_name": "TBD"}, live)["ready"]
    r = ec.resolve_event({**GOOD, "event_name": "2026-10-05 | Future Summit"}, live)
    assert not r["ready"] and "composes" in r["errors"][0]
    # footage validation (optional, but Drive-only when present)
    assert not ec.resolve_event({**GOOD, "footage_url": "https://dropbox.com/x"}, live)["ready"]
    assert ec.resolve_event({**GOOD, "footage_url": ""}, live)["ready"]
    # duplicate guard: exact + containment on the SAME date block...
    for dup in ("Ed Mylett", "ed  mylett!", "Ed Mylett podcast recording"):
        r = ec.resolve_event({"event_date": "2026-09-01", "event_name": dup}, live)
        assert not r["ready"] and r["duplicates"], (dup, r)
    # ...a different date with the same name is fine
    assert ec.resolve_event({"event_date": "2026-09-02", "event_name": "Ed Mylett"},
                            live)["ready"]
    # ingest skip markers: a "TESTING"/"DO NOT USE" name would create an event
    # every future sync permanently ignores — blocked
    for skip in ("TESTING summit", "do not use — draft"):
        r = ec.resolve_event({**GOOD, "event_name": skip}, live)
        assert not r["ready"] and "skip marker" in r["errors"][0], (skip, r)
    # pre-migration (existing=None): loud warning, NOT a silent pass or a block
    r = ec.resolve_event(dict(GOOD), None)
    assert r["ready"] and any("Duplicate guard unavailable" in w for w in r["warnings"])
    print("  ok: pure resolver (date/era/name/footage/duplicates/skip-markers/pre-migration)")


def test_agc_episode_parent_convention():
    """The AGC forward path (org decision 2026-07-16): new Ask FounderHQ episodes
    get DATED event parents through this very form — "YYYY-MM-DD | Ask FounderHQ
    Ep NNN", dated by the CLIPPING RUN (an original 2016-18 air date would be
    archive-era and invisible to the live registry). Pin that the convention
    resolves ready + detector-valid so no future name guard quietly breaks it."""
    live = []
    r = ec.resolve_event({"event_date": "2026-07-20", "event_name": "Ask FounderHQ Ep 250"}, live)
    assert r["ready"], r["errors"]
    assert r["name"] == "2026-07-20 | Ask FounderHQ Ep 250"
    assert r["detector_valid"] and r["era"] == "live"
    # Same-day sibling episodes are distinct events, not duplicates.
    live = [{"task_id": "AGC250", "name": "2026-07-20 | Ask FounderHQ Ep 250",
             "event_name": "Ask FounderHQ Ep 250", "event_date": "2026-07-20",
             "clickup_url": None}]
    r2 = ec.resolve_event({"event_date": "2026-07-20", "event_name": "Ask FounderHQ Ep 251"}, live)
    assert r2["ready"], (r2["errors"], r2["duplicates"])
    # The same episode re-entered IS a duplicate.
    r3 = ec.resolve_event({"event_date": "2026-07-20", "event_name": "Ask FounderHQ Ep 250"}, live)
    assert not r3["ready"] and r3["duplicates"]
    print("  ok: AGC dated-parent convention resolves ready; sibling episodes distinct")


def test_preview_endpoint():
    os.environ["WRITE_ENABLED"] = "1"
    _seed_registry()
    r = client.post("/api/events/create/preview", json=GOOD)
    assert r.status_code == 200, r.text
    assert r.json()["ready"] is True
    dup = client.post("/api/events/create/preview", json={
        "event_date": "2026-09-01", "event_name": "Ed Mylett"}).json()
    assert dup["ready"] is False and dup["duplicates"][0]["task_id"] == "EX1"
    ctx = client.get("/api/events/create/context")
    assert ctx.status_code == 200 and ctx.json()["list"]["id"] == PARENT_EVENTS_LIST_ID
    print("  ok: preview endpoint (ready plan + duplicate block), context")


def test_create_happy_path():
    os.environ["WRITE_ENABLED"] = "1"
    _seed_registry()
    fc = _patch()
    r = client.post("/api/events/create", json=GOOD)
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["created"] is True and d["task_id"] == "evt123"
    # ONE create POST, to the Parent Events list, TOP-LEVEL (no parent key),
    # composed name + the footage custom field.
    assert len(fc.posts) == 1
    path, body = fc.posts[0]
    assert path == f"/list/{PARENT_EVENTS_LIST_ID}/task"
    assert body["name"] == "2026-10-05 | Future Summit"
    assert "parent" not in body, "event parents are TOP-LEVEL tasks"
    assert body["custom_fields"] == [{"id": cw.FIELD_PARENT_EVENT,
                                      "value": GOOD["footage_url"]}]
    # read-back verified (name + detector + footage), status from the read
    v = d["verification"]
    assert v["verified"] is True and v["checks"] == {
        "name": True, "detector": True, "footage_link": True}, v
    assert v["status"] == "standby"
    # write-through mirror: the registry row exists NOW, era live, footage cached
    assert d["mirrored"] is True
    conn = db.get_connection()
    try:
        row = conn.execute("SELECT * FROM parent_events WHERE task_id='evt123'").fetchone()
    finally:
        conn.close()
    assert row and row["era"] == "live" and row["event_name"] == "Future Summit"
    assert row["event_date"] == "2026-10-05" and row["status"] == "standby"
    assert row["footage_link"] == GOOD["footage_url"]
    assert row["footage_link_source"] == "field"
    # ...and /api/events serves it immediately as an upcoming zero-clip event
    ev = {e["task_id"]: e for e in client.get("/api/events").json()["events"]}
    assert "evt123" in ev and ev["evt123"]["clips"]["total"] == 0
    assert ev["evt123"]["metrics"]["views"] is None
    print("  ok: create happy path (top-level + field + verify + instant mirror)")


def test_create_not_ready_writes_nothing():
    os.environ["WRITE_ENABLED"] = "1"
    _seed_registry()
    fc = _patch()
    r = client.post("/api/events/create", json={
        "event_date": "2026-09-01", "event_name": "Ed Mylett"})
    assert r.status_code == 422, r.text
    assert fc.posts == [], "a blocked plan must write NOTHING"
    detail = r.json()["detail"]
    assert detail["errors"] and detail["resolution"]["duplicates"]
    print("  ok: not-ready create 422s and writes nothing")


def test_create_no_footage_omits_field():
    os.environ["WRITE_ENABLED"] = "1"
    _seed_registry()
    fc = _patch()
    r = client.post("/api/events/create", json={
        "event_date": "2026-11-20", "event_name": "No Footage Yet"})
    assert r.status_code == 200, r.text
    _, body = fc.posts[0]
    assert "custom_fields" not in body
    assert r.json()["verification"]["checks"] == {"name": True, "detector": True}
    print("  ok: footage omitted -> no custom_fields, no footage check")


def test_readback_failure_is_loud():
    os.environ["WRITE_ENABLED"] = "1"
    _seed_registry()
    # (a) the read-back GET dies with a TRANSPORT error (ConnectionError, not
    # HTTPError): the task exists in ClickUp, so the response must still be
    # created:true + verified:false — a 500 here would invite a double-create.
    _patch(fail_readback=True)
    r = client.post("/api/events/create", json=GOOD)
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["created"] is True and d["verification"]["verified"] is False
    assert "read-back failed" in d["verification"]["error"]
    assert d["mirrored"] is True, "mirror still lands from the plan (sync heals drift)"
    # (b) the read-back returns a DIFFERENT name (automation rename): loud too
    _seed_registry()
    _patch(readback_name="RENAMED BY AUTOMATION")
    d = client.post("/api/events/create", json=GOOD).json()
    assert d["created"] is True and d["verification"]["verified"] is False
    assert d["verification"]["checks"]["name"] is False
    assert d["verification"]["checks"]["detector"] is False
    print("  ok: read-back failure / drift returns created:true + verified:false")


def test_live_duplicate_blocks_before_write():
    os.environ["WRITE_ENABLED"] = "1"
    _seed_registry()  # registry has NO row for this name — only ClickUp does
    fc = _patch(list_tasks=[{"id": "OLD1", "name": "2026-10-05 | Future Summit"}])
    r = client.post("/api/events/create", json=GOOD)
    assert r.status_code == 422, r.text
    assert "already exists" in r.json()["detail"]["message"]
    assert fc.posts == [], "a live duplicate must block BEFORE the write"
    print("  ok: live ClickUp exact-name duplicate blocks the create (registry was blind)")


def test_footage_dropped_by_clickup_not_mirrored():
    os.environ["WRITE_ENABLED"] = "1"
    _seed_registry()
    # ClickUp accepts the task but silently drops the custom field: the read-back
    # proves it, and the mirror must NOT record footage the ingest could then
    # never heal (footage_link IS NOT NULL rows are cached, never re-resolved).
    _patch(drop_footage=True)
    d = client.post("/api/events/create", json=GOOD).json()
    assert d["created"] is True
    assert d["verification"]["checks"]["footage_link"] is False
    assert d["verification"]["verified"] is False
    assert d["mirrored"] is True
    conn = db.get_connection()
    try:
        row = conn.execute("SELECT footage_link, footage_link_source FROM parent_events "
                           "WHERE task_id='evt123'").fetchone()
    finally:
        conn.close()
    assert row["footage_link"] is None and row["footage_link_source"] is None, dict(row)
    print("  ok: read-back-disproven footage never mirrored (source stays NULL)")


def test_create_timeout_is_honest_about_ambiguity():
    os.environ["WRITE_ENABLED"] = "1"
    _seed_registry()
    _patch(post_exc=requests.ConnectionError("connection dropped"))
    r = client.post("/api/events/create", json=GOOD)
    assert r.status_code == 502, r.text
    assert "may or may not" in r.json()["detail"], r.json()
    print("  ok: create-POST transport failure says the outcome is unknown")


def main() -> int:
    tests = [
        test_routes_and_write_flag,
        test_resolver_pure,
        test_agc_episode_parent_convention,
        test_preview_endpoint,
        test_create_happy_path,
        test_create_not_ready_writes_nothing,
        test_create_no_footage_omits_field,
        test_readback_failure_is_loud,
        test_live_duplicate_blocks_before_write,
        test_footage_dropped_by_clickup_not_mirrored,
        test_create_timeout_is_honest_about_ambiguity,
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

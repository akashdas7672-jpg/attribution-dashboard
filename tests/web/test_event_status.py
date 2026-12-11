"""Tests for /api/events/{task_id}/status (web/event_status.py) — the Events
screen's status write.

Covers: route registration (and that it does NOT shadow /api/events/{task_id}),
the WRITE_ENABLED gate, the pure transition resolver, the stale-confirmation 409
(nothing written), invalid-target 422, the no-op path (no PUT at all), the happy
path with read-back + registry mirror, and the two honesty paths — a read-back
that DISAGREES and a read-back that FAILS both return verified:false and must
NOT mirror a status ClickUp never confirmed. No network, no pytest:
    ./.venv/bin/python tests/web/test_event_status.py
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

os.environ["ATTRIBUTION_DB_PATH"] = str(Path(tempfile.mkdtemp(prefix="evstatus_test_")) / "t.db")
os.environ["USAGE_DB_PATH"] = str(Path(tempfile.mkdtemp(prefix="usage_iso_")) / "usage.db")
for var in ("SESSION_SECRET", "GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_SECRET",
            "GOOGLE_REDIRECT_URI", "RAILWAY_ENVIRONMENT", "WRITE_ENABLED"):
    os.environ.pop(var, None)

import requests  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from db import db  # noqa: E402
from web import api  # noqa: E402
from web import event_status as es  # noqa: E402
from ingest import clickup_write as cw  # noqa: E402
from ingest.clickup import PARENT_EVENTS_LIST_ID  # noqa: E402

client = TestClient(api.app)
db.init_db()

# The REAL status set on list 929999999012, fetched live 2026-07-22.
STATUSES = [
    {"status": "standby", "color": "#e5484d", "type": "open", "orderindex": 0},
    {"status": "in progress", "color": "#5f55ee", "type": "custom", "orderindex": 1},
    {"status": "ready to post", "color": "#ffc53d", "type": "done", "orderindex": 2},
    {"status": "complete", "color": "#008844", "type": "closed", "orderindex": 3},
]

EV_ID = "EVSTAT1"


def _seed(status="standby"):
    conn = db.get_connection()
    try:
        conn.execute("DELETE FROM parent_events")
        conn.execute(
            "INSERT INTO parent_events (task_id, name, event_name, event_date, era, "
            "status, clickup_url, first_seen, last_seen) VALUES "
            "(?, '2026-09-01 | Ed Mylett', 'Ed Mylett', '2026-09-01', 'live', ?, "
            "'https://app.clickup.com/t/EVSTAT1', '2026-07-01T00:00:00+00:00', "
            "'2026-07-01T00:00:00+00:00')", (EV_ID, status))
        conn.commit()
    finally:
        conn.close()


def _registry_status():
    conn = db.get_connection()
    try:
        row = conn.execute("SELECT status FROM parent_events WHERE task_id = ?",
                           (EV_ID,)).fetchone()
        return row[0] if row else None
    finally:
        conn.close()


class FakeStatusClient:
    """WriteClient stand-in. `current` is what GET /task reports before the write;
    `readback` overrides what it reports AFTER (drift simulation); `fail_readback`
    raises a TRANSPORT error; `put_exc` raises on the PUT itself."""

    def __init__(self, current="standby", readback=None, fail_readback=False,
                 put_exc=None, archived=False, parent=None, list_id=None):
        self.current = current
        self.readback = readback
        self.fail_readback = fail_readback
        self.put_exc = put_exc
        self.archived = archived
        self.parent = parent
        self.list_id = list_id or PARENT_EVENTS_LIST_ID
        self.puts: list[tuple] = []
        self._written = None

    def get(self, path, params=None):
        if path.startswith("/list/") and not path.endswith("/task"):
            return {"statuses": STATUSES}
        if path.startswith("/list/"):
            return {"tasks": [], "last_page": True}
        if path.startswith("/task/"):
            if self._written is not None and self.fail_readback:
                raise requests.ConnectionError("read timed out")
            shown = self.current if self._written is None else (
                self.readback if self.readback is not None else self._written)
            body = {"id": path.split("/")[2], "name": "2026-09-01 | Ed Mylett",
                    "status": {"status": shown}, "list": {"id": self.list_id},
                    "url": "https://app.clickup.com/t/EVSTAT1"}
            if self.archived:
                body["archived"] = True
            if self.parent:
                body["parent"] = self.parent
            return body
        return {}

    def put(self, path, body):
        if self.put_exc:
            raise self.put_exc
        self.puts.append((path, body))
        self._written = body.get("status")
        return {}


def _patch(**kw):
    fc = FakeStatusClient(**kw)
    api._write_client = lambda: (cw, fc, "9399999001")
    return fc


# --------------------------------------------------------------------------- #
def test_routes_and_write_flag():
    by_path = {}
    for r in api.app.routes:
        p = getattr(r, "path", "")
        if p.startswith("/api/events"):
            by_path.setdefault(p, set()).update(
                m for m in (getattr(r, "methods", None) or ()) if m != "HEAD")
    assert by_path.get("/api/events/{task_id}/status") == {"POST"}, by_path
    assert by_path.get("/api/events/status/options") == {"GET"}, by_path
    # The read-only detail route must still exist and be untouched.
    assert by_path.get("/api/events/{task_id}") == {"GET"}, by_path
    # There is NO bulk endpoint — by design.
    assert not any("status" in p and "bulk" in p for p in by_path), by_path
    # WRITE_ENABLED is off: the whole surface 403s.
    assert client.get("/api/events/status/options").status_code == 403
    assert client.post(f"/api/events/{EV_ID}/status",
                       json={"to_status": "complete", "from_status": "standby"}).status_code == 403
    print("  ok: routes registered, no bulk route, no shadowing, WRITE_ENABLED gate")


def test_resolve_status_change_pure():
    allowed = [s["status"] for s in STATUSES]
    ok = es.resolve_status_change("standby", "in progress", "standby", allowed)
    assert ok["action"] == "write" and ok["to_status"] == "in progress"
    # Canonical casing comes from the LIST, not from the caller.
    assert es.resolve_status_change("standby", "IN PROGRESS", "standby",
                                    allowed)["to_status"] == "in progress"
    assert es.resolve_status_change("standby", "shipped", "standby",
                                    allowed)["action"] == "invalid"
    assert es.resolve_status_change("standby", "complete", "",
                                    allowed)["action"] == "invalid"
    assert es.resolve_status_change("complete", "standby", "in progress",
                                    allowed)["action"] == "stale"
    assert es.resolve_status_change("complete", "complete", "complete",
                                    allowed)["action"] == "noop"
    print("  ok: pure resolver — write / invalid / stale / noop, canonical casing")


def test_happy_path_reads_back_and_mirrors():
    os.environ["WRITE_ENABLED"] = "1"
    _seed("standby")
    fc = _patch(current="standby")
    r = client.post(f"/api/events/{EV_ID}/status",
                    json={"to_status": "in progress", "from_status": "standby"})
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["changed"] is True and d["verified"] is True
    assert d["from"] == "standby" and d["persisted"] == "in progress"
    assert d["name"] == "2026-09-01 | Ed Mylett"     # confirm names the EVENT
    assert fc.puts == [(f"/task/{EV_ID}", {"status": "in progress"})], fc.puts
    assert d["mirrored"] is True and _registry_status() == "in progress"
    print("  ok: write -> read-back -> persisted returned + registry mirrored")


def test_stale_confirmation_409_writes_nothing():
    os.environ["WRITE_ENABLED"] = "1"
    _seed("standby")
    # ClickUp says 'complete'; the card the human approved said 'standby'.
    fc = _patch(current="complete")
    r = client.post(f"/api/events/{EV_ID}/status",
                    json={"to_status": "in progress", "from_status": "standby"})
    assert r.status_code == 409, r.text
    detail = r.json()["detail"]
    assert detail["current"] == "complete"
    assert fc.puts == [], "a stale confirmation must write NOTHING"
    assert _registry_status() == "standby", "the registry must not be touched either"
    print("  ok: racing change -> 409, zero writes, real current status handed back")


def test_invalid_target_422_writes_nothing():
    os.environ["WRITE_ENABLED"] = "1"
    _seed("standby")
    fc = _patch(current="standby")
    r = client.post(f"/api/events/{EV_ID}/status",
                    json={"to_status": "shipped", "from_status": "standby"})
    assert r.status_code == 422 and fc.puts == []
    assert "shipped" in str(r.json()["detail"]["errors"])
    print("  ok: a status the list doesn't have -> 422, zero writes")


def test_noop_does_not_write():
    os.environ["WRITE_ENABLED"] = "1"
    _seed("complete")
    fc = _patch(current="complete")
    r = client.post(f"/api/events/{EV_ID}/status",
                    json={"to_status": "complete", "from_status": "complete"})
    assert r.status_code == 200
    d = r.json()
    assert d["changed"] is False and d["verified"] is True and d["persisted"] == "complete"
    assert fc.puts == [], "already-there must not issue a PUT"
    print("  ok: already-there -> no PUT, reported honestly as unchanged")


def test_readback_disagreement_is_loud_and_does_not_mirror():
    os.environ["WRITE_ENABLED"] = "1"
    _seed("standby")
    # The PUT is accepted but ClickUp still reports 'standby' (an automation
    # bounced it, or the write silently failed).
    fc = _patch(current="standby", readback="standby")
    r = client.post(f"/api/events/{EV_ID}/status",
                    json={"to_status": "complete", "from_status": "standby"})
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["changed"] is True and d["verified"] is False, d
    assert d["persisted"] == "standby" and d["to"] == "complete"
    assert d["mirrored"] is False
    assert _registry_status() == "standby", \
        "a status ClickUp never confirmed must NOT be mirrored as fact"
    print("  ok: read-back disagreement -> verified False, nothing mirrored")


def test_readback_transport_failure_is_loud_and_does_not_mirror():
    os.environ["WRITE_ENABLED"] = "1"
    _seed("standby")
    fc = _patch(current="standby", fail_readback=True)
    r = client.post(f"/api/events/{EV_ID}/status",
                    json={"to_status": "complete", "from_status": "standby"})
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["verified"] is False and d["persisted"] is None
    assert "read-back failed" in (d["read_error"] or "")
    assert d["mirrored"] is False and _registry_status() == "standby"
    assert fc.puts, "the PUT did happen — we just can't confirm it"
    print("  ok: unreadable read-back -> verified False + read_error, never mirrored")


def test_non_parent_targets_are_refused():
    os.environ["WRITE_ENABLED"] = "1"
    _seed("standby")
    for kw, why in ((dict(parent="SOMEPARENT"), "subtask"),
                    (dict(list_id="9999999"), "wrong list"),
                    (dict(archived=True), "archived")):
        fc = _patch(current="standby", **kw)
        r = client.post(f"/api/events/{EV_ID}/status",
                        json={"to_status": "complete", "from_status": "standby"})
        assert r.status_code == 422, f"{why}: {r.status_code} {r.text}"
        assert fc.puts == [], f"{why}: must write nothing"
    print("  ok: subtask / wrong-list / archived targets refused, zero writes")


def test_put_transport_failure_reports_unknown_outcome():
    os.environ["WRITE_ENABLED"] = "1"
    _seed("standby")
    _patch(current="standby", put_exc=requests.ConnectionError("connection reset"))
    r = client.post(f"/api/events/{EV_ID}/status",
                    json={"to_status": "complete", "from_status": "standby"})
    assert r.status_code == 502
    assert "may or may not" in str(r.json()["detail"])
    assert _registry_status() == "standby"
    print("  ok: ambiguous PUT outcome said out loud, never implied as failure")


def test_persisted_keeps_clickups_own_casing():
    """`persisted` is the value-of-record — it goes to the UI AND into the
    registry. ingest.verify_status lowercases to make a boolean verdict; reusing
    its string here would store a casing ClickUp doesn't use."""
    os.environ["WRITE_ENABLED"] = "1"
    _seed("standby")
    mixed = [{"status": "Standby", "orderindex": 0},
             {"status": "In Progress", "orderindex": 1},
             {"status": "Complete", "orderindex": 2}]
    fc = FakeStatusClient(current="Standby")
    fc_get = fc.get

    def get(path, params=None):
        if path.startswith("/list/") and not path.endswith("/task"):
            return {"statuses": mixed}
        return fc_get(path, params)

    fc.get = get
    api._write_client = lambda: (cw, fc, "9399999001")
    r = client.post(f"/api/events/{EV_ID}/status",
                    json={"to_status": "complete", "from_status": "Standby"})
    assert r.status_code == 200, r.text
    d = r.json()
    # Canonical casing from the LIST goes out on the wire...
    assert fc.puts == [(f"/task/{EV_ID}", {"status": "Complete"})], fc.puts
    # ...and ClickUp's own spelling is what's returned and stored.
    assert d["persisted"] == "Complete" and d["verified"] is True
    assert _registry_status() == "Complete"
    print("  ok: persisted/mirrored status keeps ClickUp's exact casing")


def test_noop_does_not_touch_the_registry():
    os.environ["WRITE_ENABLED"] = "1"
    _seed("complete")
    fc = _patch(current="complete")
    r = client.post(f"/api/events/{EV_ID}/status",
                    json={"to_status": "complete", "from_status": "complete"})
    d = r.json()
    # Nothing was written to ClickUp, so nothing may be written locally either —
    # mirroring would bump last_seen ("last seen in a ClickUp sync") for a
    # call that changed nothing.
    assert d["mirrored"] is False and fc.puts == []
    print("  ok: a no-op writes to neither ClickUp nor the registry")


def test_stale_409_hands_back_everything_needed_to_recover():
    """The UI's only route out of a stale confirmation: the response must name
    the REAL current status, or the operator re-sends the same from_status
    forever and nothing but a sync heals it."""
    os.environ["WRITE_ENABLED"] = "1"
    _seed("standby")
    _patch(current="in progress")
    r = client.post(f"/api/events/{EV_ID}/status",
                    json={"to_status": "complete", "from_status": "standby"})
    assert r.status_code == 409
    d = r.json()["detail"]
    assert d["current"] == "in progress", d
    assert d["errors"] and "in progress" in d["errors"][0]
    assert d["name"] == "2026-09-01 | Ed Mylett" and d["allowed"]
    print("  ok: 409 carries current + errors + name + allowed (the recovery path)")


def test_status_options_are_cached():
    os.environ["WRITE_ENABLED"] = "1"
    es._status_opts_cache.clear()
    fc = _patch(current="standby")
    calls = []
    fc_get = fc.get

    def counting(path, params=None):
        if path.startswith("/list/") and not path.endswith("/task"):
            calls.append(path)
        return fc_get(path, params)

    fc.get = counting
    for _ in range(3):
        assert client.get("/api/events/status/options").status_code == 200
    assert len(calls) == 1, f"the drawer mounts this on every open: {calls}"
    es._status_opts_cache.clear()
    print("  ok: status options cached — one ClickUp call, not one per drawer open")


def test_status_options_are_the_lists_real_statuses():
    os.environ["WRITE_ENABLED"] = "1"
    _patch(current="standby")
    r = client.get("/api/events/status/options")
    assert r.status_code == 200
    d = r.json()
    assert [s["status"] for s in d["statuses"]] == \
        ["standby", "in progress", "ready to post", "complete"]
    assert d["list_id"] == PARENT_EVENTS_LIST_ID
    print("  ok: picker vocabulary comes from the list, never hardcoded")


def main() -> int:
    tests = [
        test_routes_and_write_flag,
        test_resolve_status_change_pure,
        test_happy_path_reads_back_and_mirrors,
        test_stale_confirmation_409_writes_nothing,
        test_invalid_target_422_writes_nothing,
        test_noop_does_not_write,
        test_readback_disagreement_is_loud_and_does_not_mirror,
        test_readback_transport_failure_is_loud_and_does_not_mirror,
        test_non_parent_targets_are_refused,
        test_put_transport_failure_reports_unknown_outcome,
        test_persisted_keeps_clickups_own_casing,
        test_noop_does_not_touch_the_registry,
        test_stale_409_hands_back_everything_needed_to_recover,
        test_status_options_are_cached,
        test_status_options_are_the_lists_real_statuses,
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
    print("\n" + "=" * 56)
    print("ALL PASSED" if not failed else f"{failed} TEST(S) FAILED")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())

"""Events-v1 slice 2: the parent_events registry (ingest/clickup.py).

The `YYYY-MM-DD | Name` naming convention on top-level Parent-Events tasks IS the
event detector (the agency-event tag is dead). Covers:
  1. parse_event_name: convention matrix, calendar-invalid dates, era split
  2. footage preference: footage-label > folder > file; field-by-name tier;
     rich-description fetch only when allowed
  3. run() integration: live era registers by default, archive only behind
     --include-archive, footage cached across runs (no refetch), renames/status
     advance, first_seen immutable
  4. upsert idempotency + footage never regressing to NULL

No network, no pytest. Run directly:
    ./.venv/bin/python tests/ingest/test_parent_events.py
"""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

_TMP = tempfile.mkdtemp(prefix="parent_events_test_")
os.environ["ATTRIBUTION_DB_PATH"] = str(Path(_TMP) / "test_attribution.db")
os.environ.setdefault("CLICKUP_API_TOKEN", "test-token")
os.environ.setdefault("CLICKUP_WORKSPACE_ID", "9999")
os.environ.setdefault("CLICKUP_PLATFORMS_FOLDER_ID", "8888")

from db import db  # noqa: E402
from ingest import clickup  # noqa: E402

PE = clickup.PARENT_EVENTS_LIST_ID
FOLDER = "https://drive.google.com/drive/folders/1NbVcYrSzKkWlTpSzOcCipwvc"
FILE_URL = "https://drive.google.com/file/d/1AbCdEfGhIjKlMnOpQrStUvWxYz0123456/view"


def ev_task(tid, name, *, status="standby", desc="", fields=None, parent=None):
    return {
        "id": tid, "name": name, "parent": parent,
        "url": f"https://app.clickup.com/t/{tid}",
        "status": {"status": status},
        "list": {"id": PE, "name": "Parent Events"},
        "locations": [], "custom_fields": fields or [],
        "description": desc, "creator": {},
    }


class FakeClient:
    def __init__(self, tasks, rich=None):
        self._tasks = tasks
        self._rich = rich or {}          # task_id -> markdown_description
        self.get_task_calls = 0

    def list_lists(self, folder_id):
        return [{"id": "600", "name": "Instagram"}]

    def iter_team_tasks(self, workspace_id, list_ids):
        yield from self._tasks

    def get_task(self, task_id):
        self.get_task_calls += 1
        return {"markdown_description": self._rich.get(str(task_id), "")}

    def get_task_comments(self, task_id):
        return []


def _fresh_db():
    for suffix in ("", "-wal", "-shm"):
        Path(os.environ["ATTRIBUTION_DB_PATH"] + suffix).unlink(missing_ok=True)
    db.init_db()


def _run_with(tasks, rich=None, **kwargs):
    client = FakeClient(tasks, rich)
    orig = clickup.ClickUpClient
    clickup.ClickUpClient = lambda token: client
    try:
        rc = clickup.run(limit=None, dry_run=kwargs.pop("dry_run", False),
                         list_filter=kwargs.pop("list_filter", None),
                         skip_drive_resolve=kwargs.pop("skip_drive_resolve", True),
                         include_archive=kwargs.pop("include_archive", False))
    finally:
        clickup.ClickUpClient = orig
    assert rc == 0
    return client


def _events():
    conn = db.get_connection()
    try:
        return {r["task_id"]: dict(r) for r in conn.execute("SELECT * FROM parent_events")}
    finally:
        conn.close()


def test_parse_event_name():
    p = clickup.parse_event_name
    live = p("2026-06-30 | Ed Mylett")
    assert live == {"event_date": "2026-06-30", "event_name": "Ed Mylett", "era": "live"}, live
    assert p("2015-03-04|SXSW keynote")["era"] == "archive"
    assert p("  2026-07-15  |  Future Event  ")["event_name"] == "Future Event"
    for bad in ("June 2026", "[Podcast] Ed Mylett", "2026-13-01 | bad month",
                "2026-02-30 | bad day", "2026-06-30 no pipe", "", None,
                "prefix 2026-06-30 | not anchored"):
        assert p(bad) is None, f"{bad!r} must not parse"
    print("  ok: parse_event_name (convention matrix, calendar-validated, era split)")


def test_footage_preference_and_tiers():
    # footage label > folder kind > file (labels attach to the NEAREST preceding
    # keyword, so give each URL its own label zone)
    cands = clickup.extract_drive_candidates(
        f"Alt asset: {FOLDER}\nFootage: {FILE_URL}")
    assert clickup._best_footage_candidate(cands) == FILE_URL, \
        "the footage-LABELED link wins even as a file (over an alt folder)"
    cands2 = clickup.extract_drive_candidates(f"links: {FILE_URL} {FOLDER}")
    assert clickup._best_footage_candidate(cands2) == FOLDER, \
        "unlabeled: the FOLDER wins (raw archive is a folder tree)"

    # field tier: any URL in a field NAMED "Parent Event Link"
    t = ev_task("e1", "2026-06-30 | X", fields=[
        {"id": "zz", "name": "Parent Event Link", "type": "url", "value": FOLDER}])
    url, src, fetched = clickup.resolve_footage_link(t, FakeClient([]))
    assert (url, src, fetched) == (FOLDER, "field", False)

    # description tier: payload text, no fetch needed
    t2 = ev_task("e2", "2026-06-30 | Y", desc=f"footage {FOLDER}")
    url, src, fetched = clickup.resolve_footage_link(t2, FakeClient([]))
    assert (url, src, fetched) == (FOLDER, "description", False)

    # rich tier: empty payload -> ONE get_task; honored only when allowed
    t3 = ev_task("e3", "2026-06-30 | Z")
    c = FakeClient([], rich={"e3": f"[Google Drive Folder]({FOLDER})"})
    url, src, fetched = clickup.resolve_footage_link(t3, c)
    assert (url, src, fetched) == (FOLDER, "description", True) and c.get_task_calls == 1
    c2 = FakeClient([], rich={"e3": f"{FOLDER}"})
    url, src, fetched = clickup.resolve_footage_link(t3, c2, allow_fetch=False)
    assert (url, src) == (None, None) and c2.get_task_calls == 0
    print("  ok: footage preference (label>folder>file) + field/description/rich tiers")


STREAM = [
    ev_task("live1", "2026-06-30 | Ed Mylett", status="in progress",
            fields=[{"id": "zz", "name": "Parent Event Link", "type": "url",
                     "value": FOLDER}]),
    ev_task("live2", "2026-07-20 | Future Summit"),          # pre-created, no footage yet
    ev_task("arch1", "2019-05-11 | Old Keynote"),            # archive era
    ev_task("plain1", "[Ask FounderHQ Clipping]"),             # top-level, no convention
    ev_task("month1", "June 2026"),                          # monthly bucket, no convention
    ev_task("sub1", "2026-06-29 | nested?!", parent="live1"),  # SUBTASK: not a parent
]


def test_run_registers_live_era_by_default():
    _fresh_db()
    client = _run_with(STREAM, rich={"live2": f"see {FOLDER}"})
    ev = _events()
    assert set(ev) == {"live1", "live2"}, set(ev)
    assert ev["live1"]["era"] == "live" and ev["live1"]["event_name"] == "Ed Mylett"
    assert ev["live1"]["event_date"] == "2026-06-30"
    assert ev["live1"]["status"] == "in progress"
    assert ev["live1"]["footage_link"] == FOLDER and ev["live1"]["footage_link_source"] == "field"
    # live2 had nothing payload-local -> exactly one rich fetch resolved it
    assert ev["live2"]["footage_link"] == FOLDER
    assert ev["live2"]["footage_link_source"] == "description"
    assert client.get_task_calls == 1, client.get_task_calls
    assert ev["live1"]["first_seen"] and ev["live1"]["first_seen"] == ev["live1"]["last_seen"]
    print("  ok: live era registers (dated top-level only); archive/plain/monthly/subtasks don't")


def test_second_run_uses_footage_cache_and_advances():
    # Rename + status advance; footage must NOT refetch (cached in parent_events).
    renamed = [dict(t) for t in STREAM]
    renamed[0] = {**renamed[0], "name": "2026-06-30 | Ed Mylett Podcast",
                  "status": {"status": "complete"}}
    client = _run_with(renamed, rich={"live2": f"see {FOLDER}"})
    ev = _events()
    assert ev["live1"]["name"] == "2026-06-30 | Ed Mylett Podcast"
    assert ev["live1"]["event_name"] == "Ed Mylett Podcast"
    assert ev["live1"]["status"] == "complete"
    assert client.get_task_calls == 0, "footage links are cached — no refetch"
    assert ev["live1"]["footage_link"] == FOLDER, "cache must not blank the stored link"
    assert ev["live1"]["first_seen"] < ev["live1"]["last_seen"], "first_seen immutable"
    print("  ok: renames/status advance; footage cache prevents refetch; first_seen stable")


def test_include_archive_flag():
    client = _run_with(STREAM, include_archive=True, rich={})
    ev = _events()
    assert "arch1" in ev and ev["arch1"]["era"] == "archive"
    assert ev["arch1"]["footage_link"] is None, "archive is read-and-flag: no footage work"
    assert client.get_task_calls == 0, "archive rows must never trigger rich fetches"
    print("  ok: --include-archive imports archive rows flagged era='archive', footage-less")


def test_list_filter_skips_registry():
    _fresh_db()
    _run_with(STREAM, list_filter="instagram")
    assert _events() == {}, "a platform-scoped run must not touch the registry"
    print("  ok: --list runs never write the registry")


def main() -> int:
    tests = [
        test_parse_event_name,
        test_footage_preference_and_tiers,
        test_run_registers_live_era_by_default,
        test_second_run_uses_footage_cache_and_advances,
        test_include_archive_flag,
        test_list_filter_skips_registry,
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

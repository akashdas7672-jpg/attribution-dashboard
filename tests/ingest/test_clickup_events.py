"""Events-v1 ingest fix (ingest/clickup.py): platform-less Parent-Events subtasks
reach `content`, and the parent-chain post-pass resolves top_level_parent.

The v1 rollup blocker was run()'s platform gate: `if not platforms: continue`
dropped every [Larry Clip] / standby event clip (Ed Mylett: 0/15 in the DB), and
parent_event stored raw task ids whenever a clip streamed before its parent.
Covers:
  1. is_event_clip gate: PE-homed subtask in, top-level / other-list / platform out
  2. walk_top_level_parent: 2-hop stub chains, top-level None, out-of-map, cycles
  3. build_plan(event_clip=True): pipeline='event', ticket-keyed content_id,
     created_by captured
  4. run() end-to-end (fake client): event clips land in content, funnel excludes
     them, post-pass heals raw-id parent_event -> name + writes top_level_parent
     (incl. a pre-existing row from an "earlier run")
  5. --list runs keep the old skip (no event clips)
  6. boot migration adds created_by/top_level_parent + idx_content_top_parent to a
     pre-migration DB

No network, no pytest. Run directly:
    ./.venv/bin/python tests/ingest/test_clickup_events.py
"""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

# Env BEFORE importing clickup/db (load_dotenv never overrides pre-set vars):
# hermetic DB + fake ClickUp credentials so load_config() passes offline.
_TMP = tempfile.mkdtemp(prefix="clickup_events_test_")
os.environ["ATTRIBUTION_DB_PATH"] = str(Path(_TMP) / "test_attribution.db")
os.environ.setdefault("CLICKUP_API_TOKEN", "test-token")
os.environ.setdefault("CLICKUP_WORKSPACE_ID", "9999")
os.environ.setdefault("CLICKUP_PLATFORMS_FOLDER_ID", "8888")

from db import db  # noqa: E402
from ingest import clickup  # noqa: E402

PE = clickup.PARENT_EVENTS_LIST_ID
IG_LIST = {"id": "600", "name": "Instagram"}
NOW = "2026-07-07T00:00:00+00:00"
DRIVE_FILE = "https://drive.google.com/file/d/1AbCdEfGhIjKlMnOpQrStUvWxYz0123456/view"
LIVE = "https://www.instagram.com/p/AbCdEfGhIjk/"


def task(tid, name, *, parent=None, home=PE, locations=(), status="standby",
         creator=None, live=None, final_asset=None):
    """A team-endpoint-shaped ClickUp task fixture."""
    t = {
        "id": tid, "name": name, "parent": parent,
        "url": f"https://app.clickup.com/t/{tid}",
        "status": {"status": status},
        "list": {"id": home, "name": "Parent Events" if home == PE else "Other"},
        "locations": list(locations),
        "custom_fields": [],
        "creator": creator or {},
        "date_created": "1750000000000",
    }
    if live:
        t["custom_fields"].append(
            {"id": clickup.FIELD_LIVE_LINK, "type": "url", "value": live})
    if final_asset:
        t["custom_fields"].append(
            {"id": clickup.FIELD_FINAL_ASSET, "type": "text", "value": final_asset})
    return t


class FakeClient:
    """Offline ClickUpClient stand-in for run(): fixed lists + task stream."""

    def __init__(self, tasks):
        self._tasks = tasks

    def list_lists(self, folder_id):
        return [IG_LIST]

    def iter_team_tasks(self, workspace_id, list_ids):
        yield from self._tasks

    def get_task(self, task_id):
        return {}

    def get_task_comments(self, task_id):
        return []


def _fresh_db():
    Path(os.environ["ATTRIBUTION_DB_PATH"]).unlink(missing_ok=True)
    for suffix in ("-wal", "-shm"):
        Path(os.environ["ATTRIBUTION_DB_PATH"] + suffix).unlink(missing_ok=True)
    db.init_db()


def _run_with(tasks, **kwargs):
    orig = clickup.ClickUpClient
    clickup.ClickUpClient = lambda token: FakeClient(tasks)
    try:
        rc = clickup.run(limit=kwargs.pop("limit", None),
                         dry_run=kwargs.pop("dry_run", False),
                         list_filter=kwargs.pop("list_filter", None),
                         skip_drive_resolve=kwargs.pop("skip_drive_resolve", False))
    finally:
        clickup.ClickUpClient = orig
    assert rc == 0, f"run() exited {rc}"


def _content_rows():
    conn = db.get_connection()
    try:
        return {r["clickup_task_id"]: dict(r) for r in conn.execute(
            "SELECT * FROM content WHERE clickup_task_id IS NOT NULL")}
    finally:
        conn.close()


# --------------------------------------------------------------------------- #
# 1+2+3: pure functions
# --------------------------------------------------------------------------- #
def test_is_event_clip_gate():
    pe_sub = task("c1", "[Larry Clip] hook", parent="ev1")
    assert clickup.is_event_clip(pe_sub, []) is True
    top_level = task("ev1", "2026-06-30 | Ed Mylett")
    assert clickup.is_event_clip(top_level, []) is False, "event PARENTS are not clips"
    other_home = task("c2", "clip", parent="ev1", home="777")
    assert clickup.is_event_clip(other_home, []) is False
    via_locations = task("c3", "clip", parent="ev1", home="777",
                         locations=[{"id": PE, "name": "Parent Events"}])
    assert clickup.is_event_clip(via_locations, []) is True
    platformed = task("c4", "clip", parent="ev1")
    assert clickup.is_event_clip(platformed, ["instagram"]) is False
    print("  ok: is_event_clip = platform-less PE subtask (home or locations), never parents")


def test_walk_top_level_parent():
    parents = {"clip": "stub", "stub": "event", "event": None, "solo": None,
               "lost": "outside", "loopa": "loopb", "loopb": "loopa"}
    walk = clickup.walk_top_level_parent
    assert walk("clip", parents) == "event", "2-hop stub chain resolves to the EVENT"
    assert walk("stub", parents) == "event"
    assert walk("event", parents) is None, "top-level ticket has no top_level_parent"
    assert walk("solo", parents) is None
    assert walk("lost", parents) == "outside", "chain leaving the map stops at last known"
    assert walk("loopa", parents) in ("loopa", "loopb"), "cycles terminate"
    print("  ok: walk_top_level_parent (2-hop, top-level, out-of-map, cycle-guard)")


def test_event_clip_plan():
    t = task("EC1", "[Larry Clip] the hook text", parent="stub9",
             creator={"id": 55, "username": "LarryAlt", "email": "Minilab@founderprime.com"},
             final_asset=DRIVE_FILE)
    plan = clickup.build_plan(t, [], NOW, DRIVE_FILE, "field", "stub9", event_clip=True)
    c = plan["content"]
    assert c["pipeline"] == "event", c["pipeline"]
    assert c["content_id"] == "clickup:EC1", (
        "event clips must key on the ticket, never the Drive file id "
        f"(got {c['content_id']!r})")
    assert c["created_by"] == "minilab@founderprime.com"
    assert c["source_drive_url"] == DRIVE_FILE and c["source_drive_file_id"]
    assert plan["posts"] == [], "no platform -> no posts"
    # The same task as a PLATFORM ticket keeps the drive-file content key + 'main'.
    plan2 = clickup.build_plan(t, ["instagram"], NOW, DRIVE_FILE, "field", "stub9")
    assert plan2["content"]["pipeline"] == "main"
    assert plan2["content"]["content_id"] != "clickup:EC1"
    # Username-only creator (bots often carry no email).
    bot = task("EC2", "[Podcast] pack", parent="ev", creator={"id": 1, "username": "ClickBot"})
    assert clickup.build_plan(bot, [], NOW, event_clip=True)["content"]["created_by"] == "ClickBot"
    print("  ok: event-clip plans are ticket-keyed pipeline='event' with created_by")


# --------------------------------------------------------------------------- #
# 4: run() end-to-end against the fake stream
# --------------------------------------------------------------------------- #
STREAM = [
    # Larry clip streams FIRST (before its stub parent is ever seen) — the inline
    # resolve stores the raw stub id; the post-pass must heal it to the stub NAME.
    task("larry1", "[Larry Clip] nobody watches the whole thing", parent="stub1",
         creator={"id": 2, "username": "LarryAlt", "email": "larry@bot.local"}),
    task("ev1", "2026-06-30 | Ed Mylett", status="in progress"),
    task("stub1", "[Podcast] Ed Mylett", parent="ev1",
         creator={"id": 1, "username": "ClickBot"}),
    # Human standby clip directly under the event, with a Final Asset field link.
    task("hum1", "[Shorts] Ed Mylett on patience", parent="ev1",
         creator={"id": 3, "username": "nell", "email": "nell@agency.com"},
         final_asset=DRIVE_FILE),
    # A real PLATFORM ticket under the same event (published) — normal main-pipeline
    # ingest, and the post-pass must give IT a top_level_parent too.
    task("plat1", "[IG] Ed Mylett reel", parent="ev1", status="complete", live=LIVE,
         locations=[IG_LIST], creator={"id": 3, "username": "nell",
                                       "email": "nell@agency.com"}),
    # Platform-less subtask homed in ANOTHER list -> still skipped.
    task("other1", "stray clip", parent="ev1", home="777"),
    # Monthly-bucket chain: platform-less clip under a monthly parent ingests too
    # (top_level_parent = the bucket -> joins no event; documented behavior).
    task("month", "June 2026"),
    task("mclip1", "daily clip", parent="month",
         creator={"id": 4, "username": "someone", "email": "someone@agency.com"}),
    # TESTING marker still skipped, even as an event clip.
    task("test1", "TESTING larry harness", parent="ev1"),
]


def test_run_ingests_event_clips_and_resolves_chains():
    _fresh_db()
    # A row from an "EARLIER run": raw-id parent_event, no top_level_parent. Its
    # ticket (hum1) streams again this run, so the post-pass must heal it in place.
    conn = db.get_connection()
    try:
        conn.execute(
            "INSERT INTO content (content_id, title, pipeline, origin, clickup_task_id, "
            "parent_event) VALUES ('clickup:hum1', '[Shorts] Ed Mylett on patience', "
            "'event', 'clickup', 'hum1', 'ev1')")
        conn.commit()
    finally:
        conn.close()

    _run_with(STREAM)
    rows = _content_rows()

    # The three PE event clips + the monthly clip landed; strays/parents/TESTING didn't.
    for tid in ("larry1", "stub1", "hum1", "mclip1"):
        assert tid in rows, f"{tid} missing from content"
        assert rows[tid]["pipeline"] == "event", (tid, rows[tid]["pipeline"])
    for tid in ("ev1", "month", "other1", "test1"):
        assert tid not in rows or rows[tid]["pipeline"] != "event" or tid == "hum1", None
    assert "other1" not in rows, "other-list platform-less subtask must stay skipped"
    assert "test1" not in rows, "TESTING marker must stay skipped"
    assert "ev1" not in rows, "event parents are registry material, not content"

    # Post-pass: 2-hop Larry chain -> event id; parent_event healed to the stub NAME
    # (it streamed before the stub, so the inline pass could only store the raw id).
    assert rows["larry1"]["top_level_parent"] == "ev1", rows["larry1"]["top_level_parent"]
    assert rows["larry1"]["parent_event"] == "[Podcast] Ed Mylett", rows["larry1"]["parent_event"]
    assert rows["stub1"]["top_level_parent"] == "ev1"
    assert rows["stub1"]["parent_event"] == "2026-06-30 | Ed Mylett"
    # The pre-existing "earlier run" row healed too: raw id 'ev1' -> event name.
    assert rows["hum1"]["parent_event"] == "2026-06-30 | Ed Mylett", rows["hum1"]["parent_event"]
    assert rows["hum1"]["top_level_parent"] == "ev1"
    # The PLATFORM ticket under the event carries the join key as well.
    assert rows["plat1"]["top_level_parent"] == "ev1"
    assert rows["plat1"]["pipeline"] == "main"
    # Monthly chain resolves to the bucket (which the registry will never contain).
    assert rows["mclip1"]["top_level_parent"] == "month"

    # created_by captured (email preferred, lowered).
    assert rows["larry1"]["created_by"] == "larry@bot.local"
    assert rows["stub1"]["created_by"] == "ClickBot"
    # Field-only drive resolution on event clips: url + file id, source 'field'...
    assert rows["hum1"]["source_drive_url"] == DRIVE_FILE
    assert rows["hum1"]["drive_link_source"] == "field"
    # ...but the content key stays the ticket.
    assert rows["hum1"]["content_id"] == "clickup:hum1"

    conn = db.get_connection()
    try:
        # Funnel counts PLATFORM tickets only (plat1) — event clips must not shift it.
        funnel = {r["status"]: r["tickets"] for r in conn.execute("SELECT * FROM pipeline_funnel")}
        assert funnel == {"complete": 1}, funnel
        # Posts: only the platform ticket published one.
        posts = [dict(r) for r in conn.execute("SELECT * FROM posts")]
        assert len(posts) == 1 and posts[0]["platform"] == "instagram", posts
        # No credits were written for anything (attribution stays attribute.py's).
        assert conn.execute("SELECT COUNT(*) FROM credits").fetchone()[0] == 0
    finally:
        conn.close()
    print("  ok: run() ingests PE event clips, funnel/posts untouched, chains resolved")


def test_run_list_filter_keeps_old_skip():
    _fresh_db()
    _run_with(STREAM, list_filter="instagram")
    rows = _content_rows()
    assert "plat1" in rows and rows["plat1"]["pipeline"] == "main"
    for tid in ("larry1", "stub1", "hum1", "mclip1"):
        assert tid not in rows, f"--list run must not ingest event clip {tid}"
    # Post-pass is full-sync-only: a --list run leaves top_level_parent alone.
    assert rows["plat1"]["top_level_parent"] is None
    print("  ok: --list runs keep the platform-scoped skip (no event clips, no post-pass)")


def test_run_limit_skips_post_pass():
    _fresh_db()
    _run_with(STREAM, limit=3)
    conn = db.get_connection()
    try:
        n_top = conn.execute(
            "SELECT COUNT(*) FROM content WHERE top_level_parent IS NOT NULL").fetchone()[0]
    finally:
        conn.close()
    assert n_top == 0, "a --limit run has half-collected maps — it must not write chains"
    print("  ok: --limit runs skip the parent-chain post-pass")


# --------------------------------------------------------------------------- #
# 6: boot migration on a pre-migration DB
# --------------------------------------------------------------------------- #
def test_migration_adds_columns_and_index():
    old = Path(_TMP) / "old_shape.db"
    old.unlink(missing_ok=True)
    import sqlite3
    conn = sqlite3.connect(old)
    conn.execute("CREATE TABLE content (content_id TEXT PRIMARY KEY, title TEXT, "
                 "pipeline TEXT, origin TEXT, clickup_task_id TEXT)")
    conn.execute("INSERT INTO content (content_id, title) VALUES ('x', 'pre-migration row')")
    conn.commit()
    conn.close()
    db.init_db(old)
    conn = sqlite3.connect(old)
    conn.row_factory = sqlite3.Row
    try:
        cols = {r["name"] for r in conn.execute("PRAGMA table_info(content)")}
        assert {"top_level_parent", "created_by"} <= cols, cols
        idx = {r["name"] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='index'")}
        assert "idx_content_top_parent" in idx, idx
        assert conn.execute("SELECT title FROM content WHERE content_id='x'").fetchone()[0] \
            == "pre-migration row"
    finally:
        conn.close()
    print("  ok: init_db migrates created_by/top_level_parent + idx_content_top_parent")


def main() -> int:
    tests = [
        test_is_event_clip_gate,
        test_walk_top_level_parent,
        test_event_clip_plan,
        test_run_ingests_event_clips_and_resolves_chains,
        test_run_list_filter_keeps_old_skip,
        test_run_limit_skips_post_pass,
        test_migration_adds_columns_and_index,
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

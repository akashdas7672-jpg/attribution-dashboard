"""Tests for the pluggable publish-state resolver + scheduled-post banking in
ingest/clickup.py (View B / A-B Overview grid).

No network, no pytest. Run directly:
    ./.venv/bin/python tests/ingest/test_post_state.py

Covers:
  1. resolve_post_state maps the real ClickUp workflow (complete/ready to post ->
     published/scheduled; in progress/standby/unknown -> None).
  2. build_plan PUBLISHED branch: Live Link -> post_state='published', permalink-keyed
     id, and supersede ids emitted for the scheduled->published transition.
  3. build_plan SCHEDULED branch: ready-to-post + no link -> metric-less, permalink-less
     posts, task-keyed id, post_state='scheduled', published_at=None.
  4. build_plan pre-production (in progress/standby) -> no posts.
  5. write_plan supersede: a ticket that moves ready-to-post -> complete drops its stale
     scheduled placeholder so it is counted once (published), never twice.
"""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

# Hermetic: throwaway DB + dummy creds, set BEFORE importing clickup/db.
_TMP = tempfile.mkdtemp(prefix="post_state_test_")
os.environ["ATTRIBUTION_DB_PATH"] = str(Path(_TMP) / "test.db")
os.environ.setdefault("CLICKUP_API_TOKEN", "test-token")
os.environ.setdefault("CLICKUP_WORKSPACE_ID", "9999")
os.environ.setdefault("CLICKUP_PLATFORMS_FOLDER_ID", "8888")

from db import db  # noqa: E402
from ingest import clickup  # noqa: E402

NOW = "2026-06-07T00:00:00+00:00"
LIVE = "https://www.instagram.com/p/ABC123/"


def task(task_id, status, *, live=None):
    cf = [{"id": clickup.FIELD_LIVE_LINK, "value": live}] if live else []
    return {"id": task_id, "name": f"t{task_id}", "url": "https://app.clickup.com/t/" + task_id,
            "status": {"status": status}, "custom_fields": cf}


def reset_db():
    path = Path(os.environ["ATTRIBUTION_DB_PATH"])
    if path.exists():
        path.unlink()
    db.init_db()


# --------------------------------------------------------------------------- #
def test_resolver_maps_real_workflow():
    r = clickup.resolve_post_state
    assert r(task("1", "complete")) == "published"
    assert r(task("1", "ready to post")) == "scheduled"
    assert r(task("1", "in progress")) is None
    assert r(task("1", "standby")) is None
    assert r(task("1", "some new status")) is None
    assert r({}) is None, "no status object -> None"
    # case-insensitive on the status string
    assert r(task("1", "COMPLETE")) == "published"
    print("  ok: resolver maps complete/ready-to-post; abstains on pre-production/unknown")


def test_build_plan_published():
    plan = clickup.build_plan(task("111", "complete", live=LIVE), ["instagram"], NOW)
    assert len(plan["posts"]) == 1
    p = plan["posts"][0]
    assert p["post_state"] == "published"
    assert p["permalink"] == LIVE
    assert p["post_id"] == clickup.make_post_id("instagram", LIVE, "111")  # permalink-keyed
    assert plan["supersede_scheduled_ids"] == ["instagram:task:111"]
    print("  ok: published branch -> post_state='published', permalink-keyed id, supersede emitted")


def test_ready_to_post_banks_no_post():
    # 'ready to post' still RESOLVES to 'scheduled' (resolver retained) but no longer banks
    # a placeholder post — scheduled rows are retired (View B reads pipeline_funnel).
    plan = clickup.build_plan(task("222", "ready to post"), ["tiktok", "youtube"], NOW)
    assert plan["post_state"] == "scheduled", "resolver still classifies ready-to-post as scheduled"
    assert plan["posts"] == [], "ready-to-post no longer banks any post (scheduled rows retired)"
    assert plan["supersede_scheduled_ids"] == []
    print("  ok: ready-to-post resolves 'scheduled' but banks NO post (retired)")


def test_build_plan_preproduction_no_post():
    for st in ("in progress", "standby"):
        plan = clickup.build_plan(task("333", st), ["x"], NOW)
        assert plan["posts"] == [], f"{st} must not produce a post"
        assert plan["post_state"] is None
    print("  ok: in progress / standby -> no post")


def test_build_plan_content_captures_clickup_status():
    # Part B: status is captured on CONTENT for EVERY ticket — including non-published ones
    # (standby/in progress/ready to post) that bank NO post — so the editor work-table can
    # show it. (Previously content carried no status at all.)
    for st in ("standby", "in progress", "ready to post", "complete"):
        plan = clickup.build_plan(task("44", st), ["instagram"], NOW)
        assert plan["content"]["clickup_status"] == st, (st, plan["content"].get("clickup_status"))
    none_plan = clickup.build_plan({"id": "45", "name": "x", "status": None, "custom_fields": []}, ["x"], NOW)
    assert none_plan["content"]["clickup_status"] is None  # graceful: no status object -> None
    print("  ok: build_plan captures clickup_status on content for every ticket (standby..complete)")


def test_content_clickup_status_persists():
    reset_db()
    conn = db.get_connection()
    plan = clickup.build_plan(task("55", "in progress"), ["instagram"], NOW)  # non-published -> no post
    clickup.write_plan(conn, plan, NOW)
    conn.commit()
    row = conn.execute("SELECT clickup_status FROM content WHERE clickup_task_id='55'").fetchone()
    conn.close()
    assert row is not None and row["clickup_status"] == "in progress", dict(row) if row else None
    print("  ok: write_plan persists content.clickup_status (DB round-trip — schema/migration covered)")


def test_publish_purges_legacy_scheduled_row():
    # Scheduled rows are retired, but a pre-retirement DB may still hold one. When the
    # ticket publishes, write_plan must PURGE that legacy placeholder (counted once) —
    # the supersede path is retained as a cleaner.
    reset_db()
    conn = db.get_connection()
    # Simulate a legacy scheduled placeholder banked by an older build.
    conn.execute("INSERT INTO content(content_id, origin, clickup_task_id) VALUES('clickup:900','clickup','900')")
    conn.execute(
        "INSERT INTO posts(post_id, content_id, platform, handle_type, status, post_state, source) "
        "VALUES('instagram:task:900','clickup:900','instagram','main','ready to post','scheduled','clickup')")
    conn.commit()

    # Ticket moves to 'complete' with a Live Link -> publish + purge the legacy row.
    pub = clickup.build_plan(task("900", "complete", live=LIVE), ["instagram"], NOW)
    clickup.write_plan(conn, pub, NOW)
    states = {r["post_id"]: r["post_state"]
              for r in conn.execute("SELECT post_id, post_state FROM posts WHERE content_id='clickup:900'")}
    conn.close()
    assert "instagram:task:900" not in states, "legacy scheduled placeholder must be purged"
    assert states == {clickup.make_post_id("instagram", LIVE, "900"): "published"}, "counted once, as published"
    print("  ok: publishing purges a legacy scheduled placeholder (counted once)")


def test_write_pipeline_funnel_snapshot():
    reset_db()
    conn = db.get_connection()
    # Snapshot with known + unknown + None statuses.
    counts = {"complete": 802, "ready to post": 461, "standby": 258, "brand new stage": 5, None: 3}
    links = {"complete": 145, "ready to post": 0}
    clickup.write_pipeline_funnel(conn, counts, links, "2026-06-07T00:00:00+00:00")
    conn.commit()
    rows = {r["status"]: (r["ord"], r["tickets"], r["with_link"])
            for r in conn.execute("SELECT status, ord, tickets, with_link FROM pipeline_funnel")}
    assert rows["complete"] == (3, 802, 145), rows
    assert rows["ready to post"] == (2, 461, 0), rows
    assert rows["standby"] == (0, 258, 0), rows
    assert rows["brand new stage"][0] == 4, "unknown status sorts after the 4 known stages"
    assert rows[""] == (4, 3, 0), "None status -> '' key, sorts last"

    # Re-writing REPLACES wholesale — a status that empties out must not linger.
    clickup.write_pipeline_funnel(conn, {"complete": 800}, {"complete": 150}, "2026-06-08T00:00:00+00:00")
    conn.commit()
    after = {r["status"]: r["tickets"] for r in conn.execute("SELECT status, tickets FROM pipeline_funnel")}
    conn.close()
    assert after == {"complete": 800}, "snapshot replaced wholesale, not merged"
    print("  ok: write_pipeline_funnel orders known/unknown statuses + replaces wholesale")


class _FakeRunClient:
    """Minimal offline ClickUp client for run(): one platform list, a fixed task stream, and
    call-counters on the EXTRA per-ticket endpoints so we can prove they're never called."""

    def __init__(self, tasks):
        self._tasks = tasks
        self.get_task_calls = 0
        self.get_task_comments_calls = 0

    def list_lists(self, folder_id):
        return [{"id": "L1", "name": "instagram"}]

    def iter_team_tasks(self, workspace_id, list_ids):
        for t in self._tasks:
            yield t

    def get_task(self, task_id):
        self.get_task_calls += 1
        return {}

    def get_task_comments(self, task_id):
        self.get_task_comments_calls += 1
        return []


def test_skip_drive_resolve_skips_calls_but_writes_status():
    # A non-published ticket (no Live Link, no Drive URL in its streamed fields) homed on the
    # 'instagram' list. --skip-drive-resolve must make ZERO get_task / get_task_comments calls
    # (and never call resolve_drive_link), yet still write the content row with clickup_status
    # taken straight from the streamed task object.
    reset_db()
    fake = _FakeRunClient([{
        "id": "T1", "name": "Some ticket", "status": {"status": "in progress"},
        "custom_fields": [], "locations": [{"id": "L1", "name": "instagram"}],
    }])
    resolve_calls = {"n": 0}
    orig_cfg, orig_cls, orig_resolve = clickup.load_config, clickup.ClickUpClient, clickup.resolve_drive_link

    def spy_resolve(task, client):  # would bump if run() ever called it under the flag
        resolve_calls["n"] += 1
        return orig_resolve(task, client)

    clickup.load_config = lambda: {"token": "t", "workspace_id": "9", "folder_id": "8"}
    clickup.ClickUpClient = lambda token, **kw: fake
    clickup.resolve_drive_link = spy_resolve
    try:
        rc = clickup.run(limit=None, dry_run=False, list_filter=None, skip_drive_resolve=True)
    finally:
        clickup.load_config, clickup.ClickUpClient, clickup.resolve_drive_link = orig_cfg, orig_cls, orig_resolve

    assert rc == 0, rc
    assert resolve_calls["n"] == 0, "resolve_drive_link must NOT be called under --skip-drive-resolve"
    assert fake.get_task_calls == 0 and fake.get_task_comments_calls == 0, "no extra per-ticket ClickUp calls"
    conn = db.get_connection()
    row = conn.execute(
        "SELECT clickup_status, source_drive_url FROM content WHERE clickup_task_id='T1'"
    ).fetchone()
    conn.close()
    assert row is not None, "content row still written"
    assert row["clickup_status"] == "in progress", row["clickup_status"]
    assert row["source_drive_url"] is None, "no drive link resolved in skip mode (expected)"
    print("  ok: --skip-drive-resolve makes no extra calls yet still writes clickup_status")


def main() -> int:
    tests = [
        test_resolver_maps_real_workflow,
        test_build_plan_published,
        test_ready_to_post_banks_no_post,
        test_build_plan_preproduction_no_post,
        test_build_plan_content_captures_clickup_status,
        test_content_clickup_status_persists,
        test_publish_purges_legacy_scheduled_row,
        test_write_pipeline_funnel_snapshot,
        test_skip_drive_resolve_skips_calls_but_writes_status,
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

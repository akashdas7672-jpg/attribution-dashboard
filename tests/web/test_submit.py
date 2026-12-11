"""Tests for the /api/submit/* endpoints (web/api.py) — the write surface.

No network, no pytest. Run directly:
    ./.venv/bin/python tests/web/test_submit.py

Exercises the FastAPI endpoint functions directly with _write_client monkeypatched
to inject the REAL clickup_write module backed by a FakeWriteClient — so context /
preview / create run end-to-end offline. Asserts the route table (GET context, POST
preview, POST create), the confirm-before-create contract (preview never writes), and
that a blocked create raises 422 and writes nothing.
"""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

os.environ["ATTRIBUTION_DB_PATH"] = str(Path(tempfile.mkdtemp(prefix="submit_test_")) / "t.db")
os.environ["USAGE_DB_PATH"] = str(Path(tempfile.mkdtemp(prefix="usage_iso_")) / "usage.db")  # keep test logins/actions out of var/usage.db

os.environ["CLICKUP_API_TOKEN"] = "test-token"
os.environ["CLICKUP_WORKSPACE_ID"] = "9399999001"
# Pin Drive auth to a deterministic UNCONFIGURED state so drive_configured is False
# regardless of the dev machine's token.json (OAuth is the default mode and would read it).
os.environ["DRIVE_AUTH_MODE"] = "oauth"
os.environ["GOOGLE_OAUTH_CLIENT_PATH"] = "/nonexistent/oauth-client-under-test.json"
os.environ["GOOGLE_OAUTH_TOKEN_PATH"] = "/nonexistent/token-under-test.json"
os.environ["GOOGLE_DRIVE_CREDENTIALS_PATH"] = "/nonexistent/drive-creds-under-test.json"
# This file tests the write surface itself; the flag's default-off behavior is covered by test_write_flag.py.
os.environ["WRITE_ENABLED"] = "true"

from fastapi import HTTPException  # noqa: E402

from db import db  # noqa: E402
from web import api  # noqa: E402
from ingest import clickup_write as cw  # noqa: E402

db.init_db()  # the write-through mirror needs the real schema in the temp DB

FILE_URL = "https://drive.google.com/file/d/1AbCdEfGhIjKlMnOpQrStUv012345/view"
# Parent Event Link is REQUIRED (2026-06-11): the ready-path tests carry it.
PE_URL = "https://drive.google.com/drive/folders/1OyvZrmmmmDpumbGcgofd"
MEMBERS = [
    {"id": 1, "username": "Alice", "email": "alice@example.com"},
    {"id": 2, "username": "Bob", "email": "bob@example.com"},
    # agency member — the ingest keys these people on the email LOCAL-PART
    # ('isaac.bell'), which the credit mirror must reproduce exactly.
    {"id": 3, "username": "Isaac Bell", "email": "isaac.bell@agency.com"},
]
STATUSES = [
    {"status": "standby", "orderindex": 0, "color": "#e5484d"},
    {"status": "in progress", "orderindex": 1, "color": "#5f55ee"},
    {"status": "ready to post", "orderindex": 2, "color": "#ffc53d"},
    {"status": "complete", "orderindex": 3, "color": "#008844"},
]


class FakeWriteClient:
    def __init__(self, *, monthly=None, ideator_persists=True, status_persists=True,
                 status_flips_once=False):
        # The current month's parent (the code derives the label from today via
        # cw.month_label(), so the fixture must too or the suite breaks at month roll).
        self.monthly = monthly if monthly is not None else [{"id": "86e1nwm8b", "name": cw.month_label()}]
        self.ideator_persists = ideator_persists
        self.status_persists = status_persists
        # Simulates the workspace automation that bit 86e1tybku: the created ticket
        # reads back "in progress" until a corrective PUT moves it.
        self.status_flips_once = status_flips_once
        self.posts: list[tuple] = []
        self.puts: list[tuple] = []
        self._ideator_uid = None
        self._created_status = None
        self._created_parent = None

    def get(self, path, params=None):
        if path == "/team":
            return {"teams": [{"id": "9399999001", "members": [{"user": m} for m in MEMBERS]}]}
        if path.endswith("/field"):
            return {"fields": [{"id": cw.FIELD_PLATFORM, "type_config": {"options": [
                {"id": "opt-ig", "name": "Instagram"}, {"id": "opt-tt", "name": "TikTok"},
                {"id": "junk", "name": "https://instagram.com/p/x"},
            ]}}]}
        if path.startswith("/list/") and path.endswith("/task"):
            return {"tasks": self.monthly, "last_page": True}
        if path.startswith("/list/"):  # GET /list/{id} -> statuses
            return {"statuses": STATUSES}
        if path.startswith("/task/"):
            val = [{"id": self._ideator_uid}] if (self.ideator_persists and self._ideator_uid is not None) else []
            if self.status_flips_once:
                st = "in progress"  # the automation's flip, until a corrective PUT
            else:
                st = self._created_status if self.status_persists else "complete"
            return {"id": path.split("/")[2], "status": {"status": st},
                    "parent": self._created_parent,
                    "custom_fields": [{"id": cw.FIELD_IDEATOR, "value": val}]}
        return {}

    def put(self, path, body):
        self.puts.append((path, body))
        if path.startswith("/task/") and "status" in body:
            self._created_status = body["status"]
            self.status_flips_once = False  # the corrective update sticks
        return {}

    def post(self, path, body):
        self.posts.append((path, body))
        if path.startswith("/list/") and path.endswith("/task"):
            if "parent" in body:
                self._created_status = body.get("status")
                self._created_parent = body.get("parent")
                return {"id": "spbpivd37", "url": "https://app.clickup.com/t/spbpivd37"}
            return {"id": "monthlyNew", "url": "https://app.clickup.com/t/monthlyNew"}
        if "/field/" in path:
            add = (body.get("value") or {}).get("add") or []
            self._ideator_uid = add[0] if add else None
            return {}
        return {}


_LAST = {"client": None}


def _patch(**kw):
    """Point api._write_client at a fresh FakeWriteClient; remember it for assertions."""
    fc = FakeWriteClient(**kw)
    _LAST["client"] = fc
    api._write_client = lambda: (cw, fc, "9399999001")
    return fc


# --------------------------------------------------------------------------- #
def test_routes_registered():
    by_path = {}
    for r in api.app.routes:
        p = getattr(r, "path", "")
        if p.startswith("/api/submit"):
            by_path[p] = {m for m in r.methods if m != "HEAD"}
    assert by_path.get("/api/submit/context") == {"GET"}, by_path
    assert by_path.get("/api/submit/preview") == {"POST"}, by_path
    assert by_path.get("/api/submit/create") == {"POST"}, by_path
    print("  ok: GET context, POST preview, POST create registered")


def test_context_shape():
    _patch()
    ctx = api.submit_context()
    assert [o["label"] for o in ctx["platform_options"]] == ["Instagram", "TikTok"]  # junk dropped
    assert len(ctx["members"]) == 3 and ctx["drive_configured"] is False
    assert ctx["monthly_parent"]["label"] == cw.month_label() and ctx["monthly_parent"]["exists"] is True
    assert [s["status"] for s in ctx["statuses"]] == ["standby", "in progress", "ready to post", "complete"]
    assert ctx["default_status"] == "standby"  # pipeline entry, fetched live
    print("  ok: context — options, members, drive off, monthly parent, statuses, standby default")


def test_preview_ready_no_write():
    fc = _patch()
    out = api.submit_preview(api.SubmitInputs(
        drive_url=FILE_URL, parent_event_url=PE_URL, task_name="[IG] Named | June - 2026",
        platform_id="opt-ig", assignee_user_id=1, submission_type="standard"))
    assert out["ready"] is True and out["errors"] == []
    assert out["assignee"]["id"] == 1
    # No session (direct call): Ideator is UNSET with a loud warning, never silent.
    assert out["ideator"] is None
    assert any("Ideator" in w for w in out["warnings"]), out["warnings"]
    assert out["live_link"] is None and out["status"] == "standby"  # default pipeline entry
    assert fc.posts == [], "preview must never write"
    print("  ok: preview resolves a ready plan, no-session Ideator unset+warned, writes NOTHING")


def _request_as(email):
    """Stub of the gate-decorated request: request.state.user = session user."""
    from types import SimpleNamespace
    return SimpleNamespace(state=SimpleNamespace(user={"email": email, "is_admin": False}))


def test_ideator_is_the_signed_in_creator():
    fc = _patch()
    # Session email resolves to a workspace member -> Ideator = the creator.
    out = api.submit_preview(api.SubmitInputs(
        drive_url=FILE_URL, parent_event_url=PE_URL, task_name="[IG] Named | June - 2026",
        platform_id="opt-ig", assignee_user_id=2),
        request=_request_as("alice@example.com"))
    assert out["ideator"] == {"id": 1, "username": "Alice", "email": "alice@example.com",
                              "source": "session"}, out["ideator"]
    assert out["assignee"]["id"] == 2, "assignee stays independent of the session"
    # Manual override still wins over the session.
    out = api.submit_preview(api.SubmitInputs(
        drive_url=FILE_URL, parent_event_url=PE_URL, task_name="[IG] Named | June - 2026",
        platform_id="opt-ig", assignee_user_id=2, ideator_user_id=2),
        request=_request_as("alice@example.com"))
    assert out["ideator"]["id"] == 2 and out["ideator"]["source"] == "manual"
    # Unknown session email -> unset + warning naming the account, ready stays True.
    out = api.submit_preview(api.SubmitInputs(
        drive_url=FILE_URL, parent_event_url=PE_URL, task_name="[IG] Named | June - 2026",
        platform_id="opt-ig", assignee_user_id=2),
        request=_request_as("stranger@agency.com"))
    assert out["ideator"] is None and out["ready"] is True
    assert any("stranger@agency.com" in w for w in out["warnings"]), out["warnings"]
    # Create with a session: the Ideator write + read-back verify against the creator.
    out = api.submit_create(api.SubmitInputs(
        drive_url=FILE_URL, parent_event_url=PE_URL, task_name="[IG] Named | June - 2026",
        platform_id="opt-ig", assignee_user_id=2),
        request=_request_as("alice@example.com"))
    assert out["created"] is True and out["ideator"]["id"] == 1
    assert out["ideator_verification"]["verified"] is True
    assert any("/field/" in p[0] for p in fc.posts), "ideator set must go via the field endpoint"
    print("  ok: Ideator = signed-in creator (manual wins; no-match warns; create verifies)")


def test_preview_blocked_lists_errors():
    _patch()
    out = api.submit_preview(api.SubmitInputs(drive_url=FILE_URL, submission_type="repurposed"))
    assert out["ready"] is False
    assert any("Platform" in e for e in out["errors"])
    assert any("assignee" in e.lower() for e in out["errors"])
    assert any("OG owner" in e or "Ideator" in e for e in out["errors"])
    print("  ok: blocked preview lists every blocking error")


def test_create_ready_writes_and_verifies():
    fc = _patch()
    out = api.submit_create(api.SubmitInputs(
        drive_url=FILE_URL, parent_event_url=PE_URL, task_name="[IG] Named | June - 2026",
        platform_id="opt-ig", assignee_user_id=1, submission_type="standard",
        ideator_user_id=1))
    assert out["created"] is True and out["task_id"] == "spbpivd37"
    assert out["ideator_verification"]["verified"] is True
    assert out["status"] == "standby" and out["status_verification"]["verified"] is True
    assert out["status_verification"]["corrected"] is False and fc.puts == []
    assert out["task_url"].endswith("spbpivd37")
    assert any(p[0].endswith("/task") and "parent" in p[1] for p in fc.posts)
    print("  ok: create writes the subtask, sets+verifies Ideator + status, returns the task link")


def test_status_automation_flip_is_corrected():
    # The 86e1tybku case: payload says standby, an automation flips the fresh ticket
    # to "in progress" — create() must move it BACK and re-verify.
    fc = _patch(status_flips_once=True)
    out = api.submit_create(api.SubmitInputs(
        drive_url=FILE_URL, parent_event_url=PE_URL, task_name="[IG] Named | June - 2026",
        platform_id="opt-ig", assignee_user_id=1, submission_type="standard"))
    sv = out["status_verification"]
    assert sv["corrected"] is True and sv["initial_persisted"] == "in progress", sv
    assert sv["verified"] is True and sv["persisted"] == "standby", sv
    assert fc.puts and fc.puts[0][1] == {"status": "standby"}, fc.puts
    print("  ok: automation flip detected -> corrective PUT -> re-verified standby")


def test_status_stubborn_failure_reported():
    # Even the corrective PUT doesn't stick -> verified stays False, loudly.
    fc = _patch(status_persists=False)
    out = api.submit_create(api.SubmitInputs(
        drive_url=FILE_URL, parent_event_url=PE_URL, task_name="[IG] Named | June - 2026",
        platform_id="opt-ig", assignee_user_id=1, submission_type="standard"))
    sv = out["status_verification"]
    assert sv["verified"] is False and sv["corrected"] is True and sv["persisted"] == "complete", sv
    assert fc.puts, "a corrective PUT must have been attempted"
    print("  ok: stubborn status failure stays verified=False after the corrective attempt")


def test_drive_links_optional_zero_link_flow():
    fc = _patch()
    # BOTH links absent + typed name + assignee: ready, with the gentle nudge.
    out = api.submit_preview(api.SubmitInputs(
        task_name="[IG] No Links Yet | June - 2026",
        platform_id="opt-ig", assignee_user_id=1))
    assert out["ready"] is True, out["errors"]
    assert out["final_asset_link"] is None and out["parent_event_link"] is None
    assert any("No Drive link yet" in w for w in out["warnings"]), out["warnings"]
    # Junk (non-Drive) parent URL still blocks when present.
    out = api.submit_preview(api.SubmitInputs(
        drive_url=FILE_URL, task_name="[IG] Named | June - 2026",
        parent_event_url="https://example.com/x", platform_id="opt-ig",
        assignee_user_id=1))
    assert out["ready"] is False and any("Parent Event" in e for e in out["errors"])
    # Both present + valid -> both previewed AND written as custom fields.
    out = api.submit_preview(api.SubmitInputs(
        drive_url=FILE_URL, task_name="[IG] Named | June - 2026",
        parent_event_url=PE_URL, platform_id="opt-ig", assignee_user_id=1))
    assert out["parent_event_link"] == PE_URL and out["ready"] is True
    api.submit_create(api.SubmitInputs(
        drive_url=FILE_URL, task_name="[IG] Named | June - 2026",
        parent_event_url=PE_URL, platform_id="opt-ig", assignee_user_id=1))
    create_body = next(p[1] for p in fc.posts if p[0].endswith("/task") and "parent" in p[1])
    fields = {f["id"]: f["value"] for f in create_body["custom_fields"]}
    assert fields.get(cw.FIELD_PARENT_EVENT) == PE_URL, fields
    assert fields.get(cw.FIELD_FINAL_ASSET) == FILE_URL.strip(), fields
    print("  ok: links optional (zero-link previews ready + nudged); present links still written")


def test_zero_link_create_end_to_end_with_session_assignee():
    """The new shape end-to-end: no links, a typed name, and the assignee
    defaulting to the SIGNED-IN user — created, mirrored, fields omitted.
    This is also exactly the Analyze panel's "Draft reformat ticket" shape, so
    the optional description rides along and must land on the ClickUp body."""
    fc = _patch()
    out = api.submit_create(api.SubmitInputs(
        task_name="[IG] Zero Link | June - 2026", platform_id="opt-ig",
        description="Reformat proposal — EDL:\n- 0:00 → 0:06 — cold open"),
        request=_request_as("alice@example.com"))
    assert out["created"] is True, out
    assert out["assignee"]["id"] == 1 and out["assignee"]["source"] == "session", out["assignee"]
    create_body = next(p[1] for p in fc.posts if p[0].endswith("/task") and "parent" in p[1])
    fields = {f["id"] for f in create_body["custom_fields"]}
    assert cw.FIELD_FINAL_ASSET not in fields and cw.FIELD_PARENT_EVENT not in fields, \
        "zero-link creates must omit the empty link fields"
    assert create_body["assignees"] == [1]
    # Sent as markdown_content (not plain description) so Markdown — incl. the
    # team's [1:13:17](url) timestamp links — renders clickable on the ticket.
    assert create_body["markdown_content"] == "Reformat proposal — EDL:\n- 0:00 → 0:06 — cold open"
    assert "description" not in create_body, "description must go out as markdown_content"
    conn = db.get_connection()
    try:
        row = conn.execute("SELECT * FROM content WHERE content_id='clickup:spbpivd37'").fetchone()
        assert row is not None and row["source_drive_url"] is None
        # the session assignee's editor credit mirrors instantly too
        cr = conn.execute("SELECT 1 FROM credits WHERE content_id='clickup:spbpivd37' "
                          "AND person_id='alice@example.com' AND role='editor'").fetchone()
        assert cr is not None, "session-default assignee must still mirror the editor credit"
    finally:
        conn.close()
    print("  ok: zero-link create succeeds end-to-end — session assignee, omitted fields, mirrored")


def test_zero_link_missing_assignee_blocks():
    fc = _patch()
    try:
        api.submit_create(api.SubmitInputs(
            task_name="[IG] Orphan To Be | June - 2026", platform_id="opt-ig"))
        raised = None
    except HTTPException as exc:
        raised = exc
    assert raised is not None and raised.status_code == 422, raised
    assert any("Every ticket needs an assignee" in e for e in raised.detail["errors"]), raised.detail
    assert fc.posts == [], "a born-orphan ticket must never be written"
    print("  ok: zero-link, zero-assignee, zero-session create blocks with the floor copy")


def test_create_without_asset_link_succeeds():
    # The asset sometimes doesn't exist yet at ticket time: parent link alone creates.
    fc = _patch()
    out = api.submit_create(api.SubmitInputs(
        parent_event_url=PE_URL, task_name="[IG] No Asset Yet | June - 2026",
        platform_id="opt-ig", assignee_user_id=1))
    assert out["created"] is True, out
    create_body = next(p[1] for p in fc.posts if p[0].endswith("/task") and "parent" in p[1])
    fields = {f["id"]: f["value"] for f in create_body["custom_fields"]}
    assert cw.FIELD_FINAL_ASSET not in fields, "no asset link -> no empty field written"
    assert fields.get(cw.FIELD_PARENT_EVENT) == PE_URL
    conn = db.get_connection()
    try:
        # Without a Drive file id the mirror keys the content row on the ticket.
        row = conn.execute("SELECT * FROM content WHERE content_id = 'clickup:spbpivd37'").fetchone()
        assert row is not None and row["clickup_task_id"] == "spbpivd37"
        assert row["source_drive_url"] is None
    finally:
        conn.close()
    print("  ok: no-asset-link create succeeds with the parent link; field omitted; mirror keyed on ticket")


def test_create_write_through_mirrors_instantly():
    _patch()
    out = api.submit_create(api.SubmitInputs(
        drive_url=FILE_URL, parent_event_url=PE_URL, task_name="[IG] Mirrored | June - 2026",
        platform_id="opt-ig", assignee_user_id=1, ideator_user_id=1))
    assert out["created"] is True and out["mirrored"] is True, out
    conn = db.get_connection()
    try:
        # Content id follows the INGEST's derivation: the Drive FILE id, not the task id.
        row = conn.execute("SELECT * FROM content WHERE content_id = ?",
                           ("1AbCdEfGhIjKlMnOpQrStUv012345",)).fetchone()
        assert row is not None, "created ticket must reflect in our DB instantly"
        assert row["clickup_task_id"] == "spbpivd37" and row["clickup_status"] == "standby"
        assert row["title"] == "[IG] Mirrored | June - 2026"
        assert row["permalink_missing"] == 1 and row["pipeline"] == "main"
        assert row["platform"] == "instagram"  # seeded non-clobberingly for instant filters
        # The credit-mirror also writes attribute.py's reference row keyed on the
        # ticket — the SAME two-row shape (drive-keyed + clickup:<id>) the real
        # pipeline produces, bridged by clickup_task_id.
        n, = conn.execute("SELECT COUNT(*) FROM content WHERE clickup_task_id='spbpivd37'").fetchone()
        assert n == 2, f"expected drive-keyed row + clickup:<id> reference row, got {n}"
        # Idempotent against the later real ingest: same keys, COALESCE keeps values.
        from web import writethrough
        assert writethrough.record_created_ticket(
            "spbpivd37", row["clickup_url"], None, None, FILE_URL, "Instagram") is True
        n, = conn.execute("SELECT COUNT(*) FROM content WHERE clickup_task_id='spbpivd37'").fetchone()
        assert n == 2
        title, = conn.execute("SELECT title FROM content WHERE content_id = ?",
                              ("1AbCdEfGhIjKlMnOpQrStUv012345",)).fetchone()
        assert title == "[IG] Mirrored | June - 2026", "a null re-mirror must not clobber"
    finally:
        conn.close()
    print("  ok: create mirrors a content row instantly (ingest-keyed, idempotent, non-clobbering)")


def test_mirror_credits_editor_appears_instantly():
    """THE acceptance: creating a ticket as a never-before-seen editor makes their
    card appear on the Editors page immediately — and the next real ingest lands
    on the SAME rows (no duplicate person, no duplicate credit)."""
    _patch()
    out = api.submit_create(api.SubmitInputs(
        parent_event_url=PE_URL, task_name="[IG] Credited | June - 2026",
        platform_id="opt-ig", assignee_user_id=3, ideator_user_id=1))
    assert out["created"] is True and out["mirrored"] is True, out
    assert out["assignee"]["email"] == "isaac.bell@agency.com"

    # The editor card is visible NOW — before any ingest.
    rows = api.editors(platform=None, format=None, start=None, end=None,
                       include_replies=False, limit=200)["rows"]
    ish = next((r for r in rows if r["person_id"] == "isaac.bell"), None)
    assert ish is not None, f"new editor must appear instantly: {[r['person_id'] for r in rows]}"
    assert ish["display_name"] == "Isaac Bell" and ish["content_count"] >= 1, ish

    conn = db.get_connection()
    try:
        # person_id is the ingest's derivation: agency email LOCAL-PART.
        ed = conn.execute("SELECT role, attribution_method FROM credits "
                          "WHERE content_id='clickup:spbpivd37' AND person_id='isaac.bell'").fetchall()
        assert [(r["role"], r["attribution_method"]) for r in ed] == [("editor", "assignee")], \
            [tuple(r) for r in ed]
        # (alice may also carry an editor credit from earlier tests reusing the
        # fake task id — assert HER Ideator credit specifically.)
        roles = {r["role"] for r in conn.execute(
            "SELECT role FROM credits WHERE content_id='clickup:spbpivd37' "
            "AND person_id='alice@example.com'")}
        assert "Ideator" in roles, roles

        # "Next real ingest lands on the same rows": run attribute.py's own
        # derivation + writers over the same task — counts must NOT change.
        from ingest import attribute
        task = {"id": "spbpivd37",
                "assignees": [{"id": 3, "username": "Isaac Bell",
                               "email": "isaac.bell@agency.com"}]}
        plan = attribute.resolve_plan("clickup:spbpivd37",
                                      attribute.ticket_identities(task), {}, {})
        attribute.write_attribution(conn, {"content_id": "clickup:spbpivd37", "title": None,
                                           "clickup_task_id": "spbpivd37", "clickup_url": None},
                                    plan, "2026-06-11T00:00:00Z")
        conn.commit()
        np, = conn.execute("SELECT COUNT(*) FROM people WHERE person_id='isaac.bell'").fetchone()
        nc, = conn.execute("SELECT COUNT(*) FROM credits WHERE content_id='clickup:spbpivd37' "
                           "AND person_id='isaac.bell' AND role='editor'").fetchone()
        assert (np, nc) == (1, 1), f"the real ingest must land on the mirrored rows: {(np, nc)}"
    finally:
        conn.close()
    print("  ok: assignee's editor card live instantly; Ideator credited; ingest re-lands on same rows")


def test_name_guard_enforces_at_create_only():
    fc = _patch()
    # PREVIEW + empty name + a Drive link present: succeeds (this is where the
    # prefill fires — blocking here made it unreachable, the empty-name-preview bug).
    out = api.submit_preview(api.SubmitInputs(
        drive_url=FILE_URL, parent_event_url=PE_URL, platform_id="opt-ig", assignee_user_id=1))
    assert out["ready"] is True, out["errors"]
    assert fc.posts == [], "preview must never write"
    # Placeholder at PREVIEW: warns, doesn't block.
    out = api.submit_preview(api.SubmitInputs(
        drive_url=FILE_URL, parent_event_url=PE_URL, task_name="TICKET NAME",
        platform_id="opt-ig", assignee_user_id=1))
    assert out["ready"] is True and any("placeholder" in w for w in out["warnings"]), out
    # CREATE: empty AND placeholder names still block with zero writes.
    for bad_name in (None, "TICKET NAME"):
        try:
            api.submit_create(api.SubmitInputs(
                drive_url=FILE_URL, parent_event_url=PE_URL, task_name=bad_name,
                platform_id="opt-ig", assignee_user_id=1))
            raised = None
        except HTTPException as exc:
            raised = exc
        assert raised is not None and raised.status_code == 422, bad_name
    assert fc.posts == [], "a bad-named create must write nothing"
    print("  ok: empty/placeholder names pass preview (prefill runs); CREATE blocks, zero writes")


def test_create_blocked_raises_422_no_write():
    fc = _patch()
    try:
        api.submit_create(api.SubmitInputs(drive_url=FILE_URL))  # missing platform + assignee
        raised = None
    except HTTPException as exc:
        raised = exc
    assert raised is not None and raised.status_code == 422, raised
    assert "errors" in raised.detail and raised.detail["errors"]
    assert fc.posts == [], "a 422 (not-ready) create must write nothing"
    print("  ok: blocked create -> HTTP 422 with errors, zero writes")


def _seed_live_event(task_id="ev-mylett", name="2026-07-10 | The Ed Mylett Show"):
    """A live registry row in the temp DB + a cleared routing cache, so the
    endpoints exercise the real _routing_context() path end-to-end."""
    from datetime import date as _date

    ev_date = _date.today().isoformat()
    conn = db.get_connection()
    try:
        conn.execute(
            "INSERT OR REPLACE INTO parent_events (task_id, name, event_name, event_date, era) "
            "VALUES (?, ?, ?, ?, 'live')",
            (task_id, f"{ev_date} | The Ed Mylett Show", "The Ed Mylett Show", ev_date))
        conn.commit()
    finally:
        conn.close()
    api._routing_ctx_cache.clear()


def test_event_routing_preview_proposes_and_create_routes():
    """End-to-end through the endpoints: a live event in the registry + a
    referencing name -> preview proposes the event parent (with why + the
    monthly alternative), and a confirmed event choice creates the subtask
    UNDER THE EVENT with the parent read back and mirrored."""
    _seed_live_event()
    fc = _patch()
    plan = api.submit_preview(api.SubmitInputs(
        task_name="[IG] Ed Mylett Clips | July - 2026", platform_id="opt-ig",
        assignee_user_id=1), request=_request_as("alice@example.com"))["parent_plan"]
    assert plan["mode"] == "event" and plan["event"]["task_id"] == "ev-mylett", plan
    assert "ed mylett" in plan["event"]["why"] and plan["monthly"]["label"] == cw.month_label()

    out = api.submit_create(api.SubmitInputs(
        task_name="[IG] Ed Mylett Clips | July - 2026", platform_id="opt-ig",
        assignee_user_id=1,
        parent_choice=api.ParentChoice(type="event", task_id="ev-mylett")),
        request=_request_as("alice@example.com"))
    assert out["created"] is True and out["parent"]["mode"] == "event", out
    assert out["parent"]["id"] == "ev-mylett"
    assert out["parent_verification"]["verified"] is True
    create_body = next(p[1] for p in fc.posts if p[0].endswith("/task") and "parent" in p[1])
    assert create_body["parent"] == "ev-mylett"
    conn = db.get_connection()
    try:
        row = conn.execute("SELECT parent_event, top_level_parent FROM content "
                           "WHERE content_id='clickup:spbpivd37'").fetchone()
        assert row["top_level_parent"] == "ev-mylett", dict(row)
        assert row["parent_event"] and "Ed Mylett" in row["parent_event"], dict(row)
    finally:
        conn.close()
    print("  ok: preview proposes the event w/ why; confirmed create routes + mirrors under it")


def test_event_routing_monthly_choice_and_no_match():
    _seed_live_event()
    fc = _patch()
    # Explicit monthly choice beats the match.
    out = api.submit_create(api.SubmitInputs(
        task_name="[IG] Ed Mylett Clips 2 | July - 2026", platform_id="opt-ig",
        assignee_user_id=1, parent_choice=api.ParentChoice(type="monthly")),
        request=_request_as("alice@example.com"))
    assert out["parent"]["mode"] == "monthly", out["parent"]
    # A non-referencing name proposes nothing — monthly default unchanged.
    plan = api.submit_preview(api.SubmitInputs(
        task_name="[IG] Totally unrelated | July - 2026", platform_id="opt-ig",
        assignee_user_id=1), request=_request_as("alice@example.com"))["parent_plan"]
    assert plan["mode"] == "monthly" and plan["candidates"] == []
    print("  ok: explicit monthly wins; non-referencing name keeps the monthly default")


def main() -> int:
    tests = [
        test_routes_registered, test_context_shape, test_preview_ready_no_write,
        test_preview_blocked_lists_errors, test_create_ready_writes_and_verifies,
        test_ideator_is_the_signed_in_creator,
        test_status_automation_flip_is_corrected, test_status_stubborn_failure_reported,
        test_drive_links_optional_zero_link_flow, test_zero_link_create_end_to_end_with_session_assignee,
        test_zero_link_missing_assignee_blocks, test_create_without_asset_link_succeeds,
        test_create_write_through_mirrors_instantly, test_mirror_credits_editor_appears_instantly,
        test_name_guard_enforces_at_create_only,
        test_create_blocked_raises_422_no_write,
        test_event_routing_preview_proposes_and_create_routes,
        test_event_routing_monthly_choice_and_no_match,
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

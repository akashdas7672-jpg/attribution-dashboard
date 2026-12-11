"""Tests for ingest/clickup_write.py — Drive -> ClickUp ticket creation.

No network, no pytest. Run directly:
    ./.venv/bin/python tests/ingest/test_clickup_write.py

Pure-function tests (month label, date conversions, junk-option filter, the
resolve_submission plan, the create payload) plus orchestration tests driven by a
FakeWriteClient that records every POST — so we can assert:
  • a blocked plan writes NOTHING (never a silent/partial write),
  • the Ideator is set via the dedicated field endpoint and VERIFIED by read-back,
  • a non-persisting Ideator surfaces as verified=False (loud), not swallowed,
  • the monthly parent is created only when missing,
  • Live Link is never set and Ideator is never in the create payload.
"""

from __future__ import annotations

import os
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

# Hermetic env: override the real .env so no live token / Drive creds are in scope.
os.environ["CLICKUP_API_TOKEN"] = "test-token"
os.environ["CLICKUP_WORKSPACE_ID"] = "9399999001"
# Pin Drive auth UNCONFIGURED so preview/create never touch the network via the dev
# machine's token.json (OAuth default mode would otherwise read it).
os.environ["DRIVE_AUTH_MODE"] = "oauth"
os.environ["GOOGLE_OAUTH_CLIENT_PATH"] = "/nonexistent/oauth-client-under-test.json"
os.environ["GOOGLE_OAUTH_TOKEN_PATH"] = "/nonexistent/token-under-test.json"
os.environ["GOOGLE_DRIVE_CREDENTIALS_PATH"] = "/nonexistent/drive-creds-under-test.json"

import requests  # noqa: E402  — transient-failure simulation in the override tests

from ingest import clickup_write as cw  # noqa: E402

FILE_URL = "https://drive.google.com/file/d/1AbCdEfGhIjKlMnOpQrStUv012345/view"
# Both Drive links are FULLY OPTIONAL (team feedback 2026-06-11 — tickets are
# often created before the final asset exists); the ASSIGNEE is the requirement.
PE_URL = "https://drive.google.com/drive/folders/1OyvZrmmmmDpumbGcgofd"

OPTIONS = [{"id": "opt-ig", "label": "Instagram"}, {"id": "opt-tt", "label": "TikTok"}]
MEMBERS = [
    {"id": 1, "username": "Alice", "email": "alice@example.com"},
    {"id": 2, "username": "Bob", "email": "bob@example.com"},
]
BY_ID, BY_EMAIL = cw.member_maps(MEMBERS)
STATUSES = [
    {"status": "standby", "orderindex": 0, "color": "#e5484d"},
    {"status": "in progress", "orderindex": 1, "color": "#5f55ee"},
    {"status": "ready to post", "orderindex": 2, "color": "#ffc53d"},
    {"status": "complete", "orderindex": 3, "color": "#008844"},
]
# The Platforms-folder set (live shape 2026-08-11): NO "ready to post" — that
# status exists only on Parent Events, and a payload carrying it into a
# platform list is what ClickUp 400'd wholesale ("Status not found"). The
# first entry deliberately DIFFERS from STATUSES[0] so the default-sourcing
# pin below can prove which set a default came from.
PLATFORM_STATUSES = [
    {"status": "queued", "orderindex": 0, "color": "#e5484d"},
    {"status": "in progress", "orderindex": 1, "color": "#5f55ee"},
    {"status": "complete", "orderindex": 2, "color": "#008844"},
]


def drive_meta(*, configured=False, owner=None, created=None, name=None):
    return {
        "configured": configured, "url": FILE_URL, "file_id": "1AbCdEfGhIjKlMnOpQrStUv012345",
        "kind": "file", "owner_email": owner, "owner_name": ("Owner" if owner else None),
        "last_modifier_email": None, "created_time": created, "name": name, "error": None,
    }


def resolve(inputs, *, dmeta=None, pmeta=None, parent={"id": "86e1nwm8b"},
            session_email=None, stage="create", options=None, sc_statuses=None):
    return cw.resolve_submission(
        inputs,
        options=options if options is not None else OPTIONS,
        members_by_id=BY_ID, members_by_email=BY_EMAIL,
        drive_meta=dmeta if dmeta is not None else drive_meta(),
        parent_meta=pmeta, monthly_parent=parent, monthly_label="June - 2026",
        statuses=STATUSES, sc_statuses=sc_statuses,
        session_email=session_email, stage=stage,
    )


# --------------------------------------------------------------------------- #
# Pure helpers
# --------------------------------------------------------------------------- #
def test_second_chance_draft_resolution_and_payload():
    """The Second Chances draft (2026-07-31, operator amendments): inputs carry
    second_chance_of -> resolved.second_chance; the payload is STANDALONE (no
    'parent' key — never a subtask) and writes the provenance pointer to the
    resolved field id; a channel with no platform list blocks with a loud
    error; normal tickets are byte-identically unaffected."""
    # channel matches the chosen Platform (the consistency gate blocks a
    # contradiction — pinned below)
    base = {"drive_url": FILE_URL, "platform_id": "opt-ig", "assignee_user_id": 1,
            "task_name": "Keller Williams — the room decides", "submission_type": "standard",
            "second_chance_of": "instagram:igmed:abc12345678",
            "second_chance_channel": "instagram",
            "second_chance_format": "INSTAGRAM_REEL"}
    r = resolve(base)
    assert r["ready"], r["errors"]
    assert r["second_chance"] == {"post_id": "instagram:igmed:abc12345678",
                                  "channel": "instagram",
                                  "post_format": "INSTAGRAM_REEL",
                                  "list_name": "Instagram"}
    pay = cw.build_create_payload(r, None, second_chance_field_id="f-sc-1")
    assert "parent" not in pay, (
        "a second-chance draft must be a STANDALONE task — never a subtask "
        "(operator amendment: findability as an individual ticket)")
    sc_fields = [f for f in pay["custom_fields"] if f["id"] == "f-sc-1"]
    assert sc_fields == [{"id": "f-sc-1", "value": "instagram:igmed:abc12345678"}]
    # normal path unchanged: parent present, no second-chance field
    rn = resolve({"drive_url": FILE_URL, "platform_id": "opt-ig",
                  "assignee_user_id": 1, "task_name": "[IG] Normal | June - 2026",
                  "submission_type": "standard"})
    payn = cw.build_create_payload(rn, "parent-1")
    assert payn["parent"] == "parent-1"
    assert not any(f["id"] == "f-sc-1" for f in payn["custom_fields"])
    # unknown ORIGIN channel -> loud block (corrupt handoff, not placement)
    rb = resolve({"drive_url": FILE_URL, "platform_id": "opt-ig",
                  "assignee_user_id": 1, "task_name": "Bad placement probe",
                  "submission_type": "standard",
                  "second_chance_of": "x", "second_chance_channel": "myspace"})
    assert not rb["ready"] and any("unknown original channel" in e for e in rb["errors"])
    # CROSS-PLATFORM TARGETING (team case 2026-08-10, reversing the 2026-07-31
    # consistency gate): the chosen Platform IS the placement, so an IG target
    # on a YouTube-origin draft RESOLVES — filed in the Instagram list with an
    # Instagram platform field and the origin riding in Second Chance Of. The
    # gate's original failure (list contradicting the field) is structurally
    # impossible now: both derive from the same choice.
    rc = resolve({"drive_url": FILE_URL, "platform_id": "opt-ig",
                  "assignee_user_id": 1, "task_name": "Cross-platform re-run probe",
                  "submission_type": "standard",
                  "second_chance_of": "youtube:ytvid:x",
                  "second_chance_channel": "youtube",
                  "second_chance_format": "YOUTUBE_SHORT"})
    assert rc["ready"], rc["errors"]
    assert rc["second_chance"]["list_name"] == "Instagram", rc["second_chance"]
    assert rc["platform"]["label"] == "Instagram"
    assert rc["second_chance"]["post_id"] == "youtube:ytvid:x"
    print("  ok: second-chance drafts resolve standalone with the field")


def test_second_chance_list_names():
    """TARGET platform label -> Platforms-folder list (the branch table).
    Placement follows the operator's Platform choice; the YouTube/YT Shorts
    split is the operator's explicit pick, never inferred from the origin
    format. Labels with no list (Podcast, Substack, Sora, …) map to '' and
    block at resolution."""
    assert cw.sc_target_list_name("YouTube") == "Youtube"   # option label != list name
    assert cw.sc_target_list_name("YT Shorts") == "YT Shorts"
    assert cw.sc_target_list_name("Instagram") == "Instagram"
    assert cw.sc_target_list_name("Facebook") == "Facebook"
    assert cw.sc_target_list_name("LinkedIn") == "LinkedIn"
    assert cw.sc_target_list_name("TikTok") == "TikTok"
    assert cw.sc_target_list_name("Podcast") == ""
    assert cw.sc_target_list_name("Sora") == ""
    assert cw.sc_target_list_name(None) == ""
    # every supported target names a real list string, no empties
    assert all(cw.SC_TARGET_LISTS.values())
    # unsupported-target block carries the full supported set, spelled out
    r = resolve({"drive_url": FILE_URL, "platform_id": "opt-pod",
                 "assignee_user_id": 1, "task_name": "Podcast retarget probe",
                 "submission_type": "standard",
                 "second_chance_of": "instagram:igmed:abc12345678",
                 "second_chance_channel": "instagram",
                 "second_chance_format": "INSTAGRAM_REEL"},
                options=OPTIONS + [{"id": "opt-pod", "label": "Podcast"}])
    assert not r["ready"] and any("no platform list to file in" in e
                                  for e in r["errors"]), r["errors"]
    print("  ok: target-platform list mapping, unsupported targets block")


def test_sc_status_validates_against_the_target_list():
    """THE 2026-08-11 400 ("Status not found", ECODE CRTSK_001): the Status
    select and validation were sourced from the Parent Events pipeline while
    the SC draft POSTs to a platform list — "ready to post" passed validation
    and ClickUp refused the whole create. Pins:
      1. an explicit status the TARGET list lacks blocks AT RESOLUTION,
         naming the target list and its real options — never reaches ClickUp;
      2. a status the target list has passes;
      3. the DEFAULT status comes from the TARGET set, not Parent Events'
         (fixture first entries differ precisely to prove the sourcing);
      4. sc_statuses=None (unresolvable target) falls back to the submitting
         pipeline — documented contract, the platform/list errors block those
         plans before any write;
      5. a NORMAL ticket ignores sc_statuses entirely — Parent Events stays
         its truth, byte-for-byte."""
    sc = {"drive_url": FILE_URL, "platform_id": "opt-ig", "assignee_user_id": 1,
          "task_name": "Second run, new hook", "submission_type": "standard",
          "second_chance_of": "instagram:igmed:abc12345678",
          "second_chance_channel": "instagram"}
    # 1. tonight's exact shape: "ready to post" on an SC draft
    r = resolve({**sc, "status": "ready to post"}, sc_statuses=PLATFORM_STATUSES)
    assert not r["ready"], "a status the target list lacks must block"
    assert any("ready to post" in e and "Instagram" in e and "queued" in e
               for e in r["errors"]), r["errors"]
    # 2. a status the target list HAS passes
    r2 = resolve({**sc, "status": "in progress"}, sc_statuses=PLATFORM_STATUSES)
    assert r2["ready"] and r2["status"] == "in progress", r2["errors"]
    # 3. the default is the TARGET list's entry status
    r3 = resolve(sc, sc_statuses=PLATFORM_STATUSES)
    assert r3["ready"] and r3["status"] == "queued", (
        "the default must come from the target platform list, got " + r3["status"])
    # 4. no target statuses -> submitting-pipeline fallback (documented)
    r4 = resolve({**sc, "status": "ready to post"}, sc_statuses=None)
    assert r4["ready"] and r4["status"] == "ready to post"
    # 5. normal tickets are untouched by sc_statuses
    rn = resolve({"drive_url": FILE_URL, "platform_id": "opt-ig",
                  "assignee_user_id": 1, "task_name": "[IG] Normal | June - 2026",
                  "submission_type": "standard", "status": "ready to post"},
                 sc_statuses=PLATFORM_STATUSES)
    assert rn["ready"] and rn["status"] == "ready to post", rn["errors"]
    rn2 = resolve({"drive_url": FILE_URL, "platform_id": "opt-ig",
                   "assignee_user_id": 1, "task_name": "[IG] Normal | June - 2026",
                   "submission_type": "standard"}, sc_statuses=PLATFORM_STATUSES)
    assert rn2["ready"] and rn2["status"] == "standby"
    print("  ok: SC status validates + defaults against the TARGET list; "
          "normal tickets keep the Parent Events pipeline")


class _VerifyStubClient:
    def __init__(self, task):
        self._task = task
    def get(self, path, params=None):
        return self._task


def test_verify_standalone_and_field_catches_drops():
    """The read-back must catch: a silently-parented task, a dropped
    second_chance_of value, a dropped Parent Event Link — ClickUp has form
    for silent drops and a false 'verified' would be a silent success claim."""
    good = {"parent": None, "custom_fields": [
        {"id": "f-sc-1", "value": "post-A"},
        {"id": cw.FIELD_PARENT_EVENT, "value": "https://drive.google.com/x"}]}
    ok = cw.verify_standalone_and_field(_VerifyStubClient(good), "t1", "f-sc-1",
                                        "post-A", "https://drive.google.com/x")
    assert ok["verified"] and ok["problems"] == []
    parented = dict(good, parent="someparent")
    bad1 = cw.verify_standalone_and_field(_VerifyStubClient(parented), "t1",
                                          "f-sc-1", "post-A", None)
    assert not bad1["verified"] and any("STANDALONE" in p for p in bad1["problems"])
    dropped = {"parent": None, "custom_fields": []}
    bad2 = cw.verify_standalone_and_field(_VerifyStubClient(dropped), "t1",
                                          "f-sc-1", "post-A", "https://drive.google.com/x")
    assert not bad2["verified"] and len(bad2["problems"]) == 2
    noid = cw.verify_standalone_and_field(_VerifyStubClient(good), "t1", None,
                                          "post-A", None)
    assert not noid["verified"] and any("unresolved" in p for p in noid["problems"])
    print("  ok: read-back catches parenting, drops and unresolved field")


class _CreateFakeClient:
    """Records every write; answers the create() draft branch's reads. The
    read-back reflects what was actually posted — so a mutated create() that
    posts parented or to the wrong list FAILS verification here."""
    def __init__(self):
        self.posts = []
        self.created = {}
    def get(self, path, params=None):
        if path == "/folder/%s/list" % cw.PLATFORMS_FOLDER_ID:
            return {"lists": [{"id": "L-YTS", "name": "YT Shorts"},
                              {"id": "L-YT", "name": "Youtube"},
                              {"id": "L-IG", "name": "Instagram"}]}
        if path.endswith("/field"):
            return {"fields": [{"id": "f-sc-live", "name": "Second Chance Of",
                                "type": "short_text"}]}
        if path.startswith("/task/"):
            return self.created[path.split("/")[-1]]
        raise AssertionError("unexpected GET " + path)
    def post(self, path, body):
        self.posts.append((path, body))
        assert path.startswith("/list/") and path.endswith("/task"), path
        list_id = path.split("/")[2]
        task = {"id": "tsk-1", "url": "https://app.clickup.com/t/tsk-1",
                "name": body["name"], "parent": body.get("parent"),
                "status": {"status": body.get("status")},
                "list": {"id": list_id},
                "custom_fields": [{"id": f["id"], "value": f["value"]}
                                   for f in body.get("custom_fields", [])]}
        self.created["tsk-1"] = task
        return task
    def put(self, path, body):
        raise AssertionError("unexpected PUT " + path)
    def _req(self, method, path, **kw):
        raise AssertionError("unexpected %s %s" % (method, path))


def test_create_executes_the_draft_branch_end_to_end(monkeypatch=None):
    """Executes create()'s SECOND-CHANCE branch against a fake client (the
    review proved the branch had zero test execution — a create() that
    parented the draft under the monthly parent in the Parent Events list
    shipped green). Pins: the POST goes to the RESOLVED TARGET list (the
    operator's Platform choice — same-platform and cross-platform both),
    carries no parent, carries the by-name-resolved field; the read-back
    verifies against the same list."""
    import ingest.clickup_write as mod

    def run_one(second_chance, platform):
        cw._PLATFORM_LIST_CACHE.clear()
        client = _CreateFakeClient()
        real_preview = mod.preview
        def fake_preview(*a, **k):
            return {
                "ready": True, "errors": [], "warnings": [],
                "task_name": "Keller Williams — the room decides",
                "status": "standby",
                "second_chance": second_chance,
                "platform": platform,
                "assignee": None, "ideator": None,
                "final_asset_link": None,
                "parent_event_link": "https://drive.google.com/drive/folders/kw1",
                "parent_plan": {"mode": "monthly", "source": "default"},
                "monthly_parent": {"label": "July - 2026"},
            }
        mod.preview = fake_preview
        real_enforce = mod.enforce_status
        mod.enforce_status = lambda c, t, st: {"verified": True}
        try:
            out = cw.create(client, "ws",
                            {"second_chance_of": second_chance["post_id"]})
        finally:
            mod.preview = real_preview
            mod.enforce_status = real_enforce
            cw._PLATFORM_LIST_CACHE.clear()
        return client, out

    # Same-platform: YT-Short origin re-run as a YT Short.
    client, out = run_one(
        {"post_id": "youtube:ytvid:e2e00000001", "channel": "youtube",
         "post_format": "YOUTUBE_SHORT", "list_name": "YT Shorts"},
        {"id": "opt-yts", "label": "YT Shorts"})
    assert out["created"], out
    path, body = client.posts[0]
    assert path == "/list/L-YTS/task", (
        "the draft must land in the resolved target list (YT Shorts), got " + path)
    assert "parent" not in body, "the draft must be STANDALONE — no parent key"
    assert {"id": "f-sc-live", "value": "youtube:ytvid:e2e00000001"} in body["custom_fields"]
    v = out["verification"]
    assert v["draft"]["verified"] and v["verified"], v
    assert out["second_chance"]["list"] == {"id": "L-YTS", "name": "YT Shorts"}

    # CROSS-PLATFORM (team case 2026-08-10): TikTok origin re-run on
    # Instagram — the POST goes to the Instagram list, the field still
    # carries the TIKTOK origin post id.
    client, out = run_one(
        {"post_id": "tiktok:e2e22222222", "channel": "tiktok",
         "post_format": "TIKTOK_VIDEO", "list_name": "Instagram"},
        {"id": "opt-ig", "label": "Instagram"})
    assert out["created"], out
    path, body = client.posts[0]
    assert path == "/list/L-IG/task", (
        "a cross-platform draft must land in the TARGET list (Instagram), got " + path)
    assert "parent" not in body
    assert {"id": "f-sc-live", "value": "tiktok:e2e22222222"} in body["custom_fields"]
    assert out["verification"]["draft"]["verified"] and out["verification"]["verified"]
    assert out["second_chance"]["list"] == {"id": "L-IG", "name": "Instagram"}

    # A resolution that somehow lost its target list writes NOTHING.
    client, out = run_one(
        {"post_id": "tiktok:e2e33333333", "channel": "tiktok",
         "post_format": "TIKTOK_VIDEO"},
        {"id": "opt-ig", "label": "Instagram"})
    assert not out["created"]
    assert client.posts == [], "no write may happen without a resolved target list"
    assert any("without a target list" in e for e in out["resolution"]["errors"])
    print("  ok: create()'s draft branch lands in the resolved target list — "
          "same-platform, cross-platform, and never without one")


class _FlakyCreateClient(_CreateFakeClient):
    """Fails calls per a script: {'folder_get': [codes...], 'post': [codes...]}
    — each listed code fails one call in order, then the real behavior runs."""
    def __init__(self, script):
        super().__init__()
        self.script = {k: list(v) for k, v in script.items()}
        self.post_attempts = 0

    def _maybe_fail(self, key):
        if self.script.get(key):
            code = self.script[key].pop(0)
            body = None
            if isinstance(code, tuple):  # (status, response body) — e.g. the
                code, body = code        # live 400's {"err":"Status not found"}
            resp = requests.Response()
            resp.status_code = code
            if body is not None:
                resp._content = body.encode("utf-8")
            raise requests.HTTPError(response=resp)

    def get(self, path, params=None):
        if path == "/folder/%s/list" % cw.PLATFORMS_FOLDER_ID:
            self._maybe_fail("folder_get")
        return super().get(path, params)

    def post(self, path, body):
        if path.endswith("/task"):
            self.post_attempts += 1
            self._maybe_fail("post")
        return super().post(path, body)


def test_create_clickup_failures_are_loud_and_never_double_post():
    """The live 502 (2026-08-10 20:40Z) pins:
      1. a transient 5xx/429 on the READ calls retries once and the create
         SUCCEEDS (reads write nothing — a retry is free);
      2. a non-404 error on the task POST answers as a LOUD created:False
         refusal (422 at the API — Cloudflare replaces 502 bodies, which is
         exactly how the live error's only copy was destroyed) whose message
         leads with the check-the-list-first duplicate warning;
      3. the POST is attempted EXACTLY ONCE on that failure — ClickUp can
         complete a write and still answer 5xx, so a second blind POST is a
         duplicate-ticket machine."""
    import ingest.clickup_write as mod

    def run_flaky(script):
        cw._PLATFORM_LIST_CACHE.clear()
        client = _FlakyCreateClient(script)
        real_preview, real_enforce = mod.preview, mod.enforce_status
        real_sleep = mod.time.sleep
        mod.preview = lambda *a, **k: {
            "ready": True, "errors": [], "warnings": [],
            "task_name": "Loudness probe", "status": "standby",
            "second_chance": {"post_id": "instagram:igmed:flaky1",
                              "channel": "instagram",
                              "post_format": "INSTAGRAM_REEL",
                              "list_name": "Instagram"},
            "platform": {"id": "opt-ig", "label": "Instagram"},
            "assignee": None, "ideator": None, "final_asset_link": None,
            "parent_event_link": None,
            "parent_plan": {"mode": "monthly", "source": "default"},
            "monthly_parent": {"label": "August - 2026"},
        }
        mod.enforce_status = lambda c, t, st: {"verified": True}
        mod.time.sleep = lambda s: None
        try:
            out = cw.create(client, "ws", {"second_chance_of": "instagram:igmed:flaky1"})
        finally:
            mod.preview, mod.enforce_status = real_preview, real_enforce
            mod.time.sleep = real_sleep
            cw._PLATFORM_LIST_CACHE.clear()
        return client, out

    # 1. transient read weather -> retried, created.
    client, out = run_flaky({"folder_get": [503]})
    assert out["created"], out
    assert client.post_attempts == 1

    # 2+3. POST fails with 502 -> loud refusal, exactly one attempt, no raise.
    client, out = run_flaky({"post": [502]})
    assert not out["created"]
    assert client.post_attempts == 1, (
        "the task POST must never blind-retry on an error — ClickUp can have "
        "completed the write; a second POST mints a duplicate real ticket")
    errs = out["resolution"]["errors"]
    assert any("502" in e and "CHECK THE" in e and "may exist" in e for e in errs), errs

    # 4xx same shape (only 404 keeps the stale-cache retry, tested above).
    client, out = run_flaky({"post": [400]})
    assert not out["created"] and client.post_attempts == 1

    # ClickUp's own reason rides in the refusal when its body parses — the
    # live 2026-08-11 400: the banner said WHICH list to check but WHY
    # ("Status not found") survived only in the deploy log.
    client, out = run_flaky(
        {"post": [(400, '{"err":"Status not found","ECODE":"CRTSK_001"}')]})
    assert not out["created"] and client.post_attempts == 1
    errs = out["resolution"]["errors"]
    assert any("Status not found" in e and "CHECK THE" in e for e in errs), errs
    print("  ok: ClickUp failures in create() retry reads once, refuse loudly "
          "on the POST (carrying ClickUp's reason), and never double-post")


def test_month_label_locale_proof():
    assert cw.month_label(datetime(2026, 6, 8)) == "June - 2026"
    assert cw.month_label(datetime(2026, 1, 31)) == "January - 2026"
    assert cw.month_label(datetime(2025, 12, 1)) == "December - 2025"
    print("  ok: month_label -> 'June - 2026' (fixed English names)")


def test_date_conversions():
    assert cw.date_to_ms("2026-05-01") == 1777593600000
    assert cw.date_to_ms("") is None and cw.date_to_ms("nope") is None
    assert cw.rfc3339_to_ms("2026-05-01T12:00:00.000Z") == 1777636800000
    assert cw.rfc3339_to_ms("2026-05-01T00:00:00Z") == cw.date_to_ms("2026-05-01")
    assert cw.rfc3339_to_ms(None) is None
    print("  ok: date_to_ms / rfc3339_to_ms")


def test_filter_platform_options_drops_junk():
    opts = [
        {"id": "a", "name": "Instagram"},
        {"id": "b", "name": "https://www.instagram.com/p/DZAoE5/?utm_source=x"},
        {"id": "c", "name": "X - Twitter"},
        {"id": "d", "name": "  "},
    ]
    out = cw.filter_platform_options(opts)
    assert [o["label"] for o in out] == ["Instagram", "X - Twitter"], out
    print("  ok: junk pasted-URL + blank options filtered, order kept")


# --------------------------------------------------------------------------- #
# resolve_submission
# --------------------------------------------------------------------------- #
def test_resolve_ready_manual_standard():
    r = resolve({"drive_url": FILE_URL, "platform_id": "opt-ig", "assignee_user_id": 1,
                 "task_name": "[IG] Real title | June - 2026", "submission_type": "standard"})
    assert r["ready"] is True and r["errors"] == [], r["errors"]
    assert r["platform"]["label"] == "Instagram"
    assert r["assignee"]["id"] == 1 and r["assignee"]["source"] == "manual"
    # No session: the Ideator is UNSET with a warning, never silently empty.
    assert r["ideator"] is None and any("Ideator" in w for w in r["warnings"]), r["warnings"]
    assert r["task_name"] == "[IG] Real title | June - 2026"
    assert r["final_asset_link"] == FILE_URL and r["live_link"] is None
    assert r["status"] == "standby"  # default pipeline entry (was "ready to post")
    print("  ok: ready plan — manual assignee, no-session Ideator unset+warned, standby, empty Live Link")


def test_name_guard_and_drive_suggestion():
    # Empty name: BLOCKS (the old silent "[Platform] Asset Submission" fallback is gone).
    r = resolve({"drive_url": FILE_URL, "platform_id": "opt-ig", "assignee_user_id": 1})
    assert r["ready"] is False and any("name" in e.lower() for e in r["errors"]), r["errors"]
    # Placeholder names BLOCK (the 86e1ty9a7 gap).
    for bad in ("TICKET NAME", "untitled", "tbd", "Test"):
        r = resolve({"drive_url": FILE_URL, "platform_id": "opt-ig", "assignee_user_id": 1,
                     "task_name": bad})
        assert r["ready"] is False and any("placeholder" in e for e in r["errors"]), (bad, r["errors"])
    # A Drive name composes the convention-true suggestion (and empty name adopts it
    # as the previewed task_name while still blocking until the user confirms it).
    r = resolve({"drive_url": FILE_URL, "platform_id": "opt-ig", "assignee_user_id": 1},
                dmeta=drive_meta(name="stop_the_screen_v3.mp4"))
    assert r["suggested_task_name"] == "[IG] stop the screen | June - 2026", r["suggested_task_name"]
    assert r["task_name"] == r["suggested_task_name"] and r["task_name_is_suggested"] is True
    print("  ok: empty/placeholder names block; Drive name -> '[IG] … | June - 2026' suggestion")


def test_suggest_task_name_cleaning():
    s = cw.suggest_task_name
    assert s("my_great_video_FINAL.mov", "Instagram", "June - 2026") == "[IG] my great video | June - 2026"
    assert s("Hook idea - v12", "TikTok", "May - 2026") == "[TikTok] Hook idea | May - 2026"
    assert s("Carousel Export_master", "Instagram", "June - 2026") == "[IG] Carousel Export | June - 2026"
    assert s("folder name (raw)", "YouTube", "June - 2026") == "[YT] folder name (raw) | June - 2026"
    assert s(None, "Instagram", "June - 2026") is None
    assert s("_v3.mp4", "Instagram", "June - 2026") is None  # nothing usable remains
    print("  ok: suggestion strips extensions/version tails, maps platform tags, None-safe")


def test_resolve_ideator_from_session():
    # The signed-in creator IS the Ideator (source=session); unknown emails warn.
    r = resolve({"drive_url": FILE_URL, "platform_id": "opt-ig", "assignee_user_id": 2,
                 "task_name": "[IG] Named | June - 2026"}, session_email="alice@example.com")
    assert r["ideator"]["id"] == 1 and r["ideator"]["source"] == "session", r["ideator"]
    assert r["assignee"]["id"] == 2  # assignee unaffected by the session
    unknown = resolve({"drive_url": FILE_URL, "platform_id": "opt-ig", "assignee_user_id": 2,
                  "task_name": "[IG] Named | June - 2026"}, session_email="stranger@agency.com")
    assert unknown["ideator"] is None and unknown["ready"] is True
    assert any("stranger@agency.com" in w for w in unknown["warnings"]), unknown["warnings"]
    print("  ok: session email -> Ideator (source=session); non-member session warns, unset")


def test_resolve_drive_owner_to_member():
    r = resolve(
        {"drive_url": FILE_URL, "platform_id": "opt-ig", "task_name": "My Reel"},
        dmeta=drive_meta(configured=True, owner="alice@example.com", created="2026-05-01T10:00:00.000Z"),
    )
    assert r["ready"] is True, r["errors"]
    assert r["assignee"]["id"] == 1 and r["assignee"]["source"] == "drive_owner"
    # The Drive owner feeds the ASSIGNEE only; the Ideator now comes from the
    # session (absent here -> unset + warning).
    assert r["ideator"] is None and any("Ideator" in w for w in r["warnings"])
    assert r["start_due"]["source"] == "drive_created" and r["start_due"]["iso"] == "2026-05-01"
    assert r["task_name"] == "My Reel"
    print("  ok: Drive owner -> assignee only; start/due from createdTime; Ideator stays session-driven")


def test_resolve_owner_not_member_blocks():
    r = resolve(
        {"drive_url": FILE_URL, "platform_id": "opt-ig"},
        dmeta=drive_meta(configured=True, owner="stranger@external.com"),
    )
    assert r["ready"] is False
    assert any("isn't a workspace member" in w for w in r["warnings"]), r["warnings"]
    assert any("assignee" in e.lower() for e in r["errors"]), r["errors"]
    print("  ok: Drive owner not in workspace -> warning + blocking assignee error")


def test_resolve_missing_platform_and_assignee():
    r = resolve({"drive_url": FILE_URL})
    assert r["ready"] is False
    assert any("Platform" in e for e in r["errors"])
    assert any("assignee" in e.lower() for e in r["errors"])
    print("  ok: no platform + no assignee -> two blocking errors")


def test_resolve_repurposed_requires_ideator():
    blocked = resolve({"drive_url": FILE_URL, "platform_id": "opt-ig", "assignee_user_id": 1,
                       "submission_type": "repurposed"})
    assert blocked["ready"] is False
    assert any("OG owner" in e or "Ideator" in e for e in blocked["errors"]), blocked["errors"]
    ok = resolve({"drive_url": FILE_URL, "platform_id": "opt-ig", "assignee_user_id": 1, "task_name": "[IG] Named | June - 2026", 
                  "submission_type": "repurposed", "ideator_user_id": 2})
    assert ok["ready"] is True, ok["errors"]
    assert ok["assignee"]["id"] == 1 and ok["ideator"]["id"] == 2  # OG owner distinct from assignee
    print("  ok: repurposed needs OG owner; assignee and Ideator can differ")


def test_resolve_manual_ideator_override_on_standard():
    r = resolve({"drive_url": FILE_URL, "platform_id": "opt-ig", "assignee_user_id": 1,
                 "ideator_user_id": 2, "submission_type": "standard"})
    assert r["assignee"]["id"] == 1 and r["ideator"]["id"] == 2 and r["ideator"]["source"] == "manual"
    print("  ok: explicit Ideator overrides the standard assignee=ideator default")


def test_resolve_monthly_parent_will_be_created():
    r = resolve({"drive_url": FILE_URL, "platform_id": "opt-ig", "assignee_user_id": 1}, parent=None)
    assert r["monthly_parent"]["exists"] is False and r["monthly_parent"]["id"] is None
    assert any("will be created" in w for w in r["warnings"])
    print("  ok: missing monthly parent flagged 'will be created' (not silent)")


def test_resolve_invalid_drive_url():
    r = resolve({"drive_url": "https://example.com/x", "platform_id": "opt-ig", "assignee_user_id": 1},
                dmeta={"configured": False, "url": "https://example.com/x", "file_id": None,
                       "kind": None, "owner_email": None, "created_time": None, "error": None})
    assert r["ready"] is False and any("Drive" in e for e in r["errors"])
    print("  ok: non-Drive URL -> blocking error")


def test_resolve_status_default_standby():
    r = resolve({"drive_url": FILE_URL, "platform_id": "opt-ig", "assignee_user_id": 1, "task_name": "[IG] Named | June - 2026", })
    assert r["status"] == "standby"  # pipeline entry, not "ready to post"
    print("  ok: status defaults to standby (pipeline entry)")


def test_resolve_status_explicit_and_invalid():
    ok = resolve({"drive_url": FILE_URL, "platform_id": "opt-ig", "assignee_user_id": 1, "task_name": "[IG] Named | June - 2026", 
                  "status": "in progress"})
    assert ok["status"] == "in progress" and ok["ready"] is True
    bad = resolve({"drive_url": FILE_URL, "platform_id": "opt-ig", "assignee_user_id": 1,
                   "status": "shipped"})
    assert bad["ready"] is False and any("status" in e.lower() for e in bad["errors"])
    print("  ok: explicit valid status used; unknown status blocks")


# --------------------------------------------------------------------------- #
# Requirement matrix (2026-06-11): Parent Event REQUIRED, Final Asset OPTIONAL,
# name guard enforces at CREATE only (preview is where the prefill fires).
# --------------------------------------------------------------------------- #
def test_drive_links_fully_optional():
    # ZERO links + typed name + assignee -> ready, with the gentle nudge.
    r = resolve({"platform_id": "opt-ig", "assignee_user_id": 1,
                 "task_name": "[IG] Named | June - 2026"}, dmeta={})
    assert r["ready"] is True, r["errors"]
    assert r["final_asset_link"] is None and r["parent_event_link"] is None
    assert any("No Drive link yet" in w for w in r["warnings"]), r["warnings"]
    body = cw.build_create_payload(r, parent_id="86e1nwm8b")
    cf = {c["id"] for c in body["custom_fields"]}
    assert cw.FIELD_FINAL_ASSET not in cf and cw.FIELD_PARENT_EVENT not in cf, \
        "empty links must be omitted, never written blank"
    # zero links -> no owner/createdTime: start/due defaults to today, warned not blocked
    assert r["start_due"]["source"] == "default_today"
    # any-link previews don't get the nudge
    linked = resolve({"drive_url": FILE_URL, "platform_id": "opt-ig", "assignee_user_id": 1,
                      "task_name": "[IG] Named | June - 2026"})
    assert not any("No Drive link" in w for w in linked["warnings"])
    # junk URLs still block when PRESENT (optional ≠ anything goes)
    bad = resolve({"drive_url": FILE_URL, "platform_id": "opt-ig", "assignee_user_id": 1,
                   "task_name": "[IG] Named | June - 2026",
                   "parent_event_url": "https://example.com/x"})
    assert bad["ready"] is False and any("Parent Event" in e for e in bad["errors"])
    # zero links + EMPTY name: nothing can prefill -> the name error shows even at preview
    unnamed = resolve({"platform_id": "opt-ig", "assignee_user_id": 1}, dmeta={},
                      stage="preview")
    assert unnamed["ready"] is False and any("name" in e.lower() for e in unnamed["errors"])
    print("  ok: links optional (jointly too) w/ nudge + omitted fields; junk still blocks")


def test_assignee_always_required_session_default():
    # No link, no manual: the LOGGED-IN USER is the default (Ideator's mechanism).
    r = resolve({"platform_id": "opt-ig", "task_name": "[IG] Named | June - 2026"},
                dmeta={}, session_email="alice@example.com")
    assert r["ready"] is True, r["errors"]
    assert r["assignee"]["id"] == 1 and r["assignee"]["source"] == "session", r["assignee"]
    # Drive owner WINS over the session when a link resolves one.
    owner = resolve({"drive_url": FILE_URL, "platform_id": "opt-ig",
                     "task_name": "[IG] Named | June - 2026"},
                    dmeta=drive_meta(configured=True, owner="bob@example.com"),
                    session_email="alice@example.com")
    assert owner["assignee"]["id"] == 2 and owner["assignee"]["source"] == "drive_owner"
    # Manual wins over everything.
    manual = resolve({"platform_id": "opt-ig", "task_name": "[IG] Named | June - 2026",
                      "assignee_user_id": 2}, dmeta={}, session_email="alice@example.com")
    assert manual["assignee"]["id"] == 2 and manual["assignee"]["source"] == "manual"
    # Email-mismatch edge: session not a workspace member -> warn + BLOCK (never drop).
    miss = resolve({"platform_id": "opt-ig", "task_name": "[IG] Named | June - 2026"},
                   dmeta={}, session_email="stranger@agency.com")
    assert miss["ready"] is False
    assert any("Every ticket needs an assignee" in e for e in miss["errors"]), miss["errors"]
    assert any("stranger@agency.com" in w for w in miss["warnings"]), miss["warnings"]
    # No session, no link, no manual -> blocked with the floor copy.
    none = resolve({"platform_id": "opt-ig", "task_name": "[IG] Named | June - 2026"},
                   dmeta={})
    assert none["ready"] is False
    assert any("Every ticket needs an assignee" in e for e in none["errors"])
    print("  ok: assignee floor — manual > owner > you; mismatch warns + blocks")


def test_final_asset_link_optional():
    # No asset link, parent present: ready; only the present link writes a field.
    r = resolve({"platform_id": "opt-ig", "assignee_user_id": 1,
                 "parent_event_url": PE_URL,
                 "task_name": "[IG] Named | June - 2026"}, dmeta={})
    assert r["ready"] is True, r["errors"]
    assert r["final_asset_link"] is None
    body = cw.build_create_payload(r, parent_id="86e1nwm8b")
    cf = {c["id"]: c["value"] for c in body["custom_fields"]}
    assert cw.FIELD_FINAL_ASSET not in cf, "absent asset must not write an empty field"
    assert cf[cw.FIELD_PARENT_EVENT] == PE_URL
    # Present but unparseable still blocks (it's optional, not anything-goes).
    bad = resolve({"drive_url": "https://example.com/x", "platform_id": "opt-ig",
                   "assignee_user_id": 1, "task_name": "[IG] Named | June - 2026"},
                  dmeta={"configured": False, "url": "https://example.com/x",
                         "file_id": None, "kind": None, "error": None})
    assert bad["ready"] is False and any("Final Asset Link" in e for e in bad["errors"])
    print("  ok: no asset link -> ready, field omitted; invalid asset URL still blocks")


def test_name_guard_create_only_preview_prefills():
    # PREVIEW + empty name + a Drive link present: NO error (the prefill fires here).
    p = resolve({"drive_url": FILE_URL, "platform_id": "opt-ig", "assignee_user_id": 1},
                dmeta=drive_meta(name="stop_the_screen_v3.mp4"), stage="preview")
    assert p["ready"] is True, p["errors"]
    assert p["suggested_task_name"] == "[IG] stop the screen | June - 2026"
    assert p["task_name"] == p["suggested_task_name"] and p["task_name_is_suggested"] is True
    # placeholder at preview: WARNS, doesn't block
    pl = resolve({"drive_url": FILE_URL, "platform_id": "opt-ig", "assignee_user_id": 1,
                  "task_name": "TICKET NAME"}, stage="preview")
    assert pl["ready"] is True and any("placeholder" in w for w in pl["warnings"]), pl
    # CREATE: both still block (test_name_guard_and_drive_suggestion covers it at
    # the default stage; this pins the stage explicitly).
    c = resolve({"drive_url": FILE_URL, "platform_id": "opt-ig", "assignee_user_id": 1},
                stage="create")
    assert c["ready"] is False and any("name" in e.lower() for e in c["errors"])
    print("  ok: empty/placeholder names pass PREVIEW (prefill runs); CREATE still blocks")


def test_prefill_priority_and_owner_fallback():
    # BOTH links named: the FINAL ASSET's name wins the prefill.
    both = resolve({"drive_url": FILE_URL, "platform_id": "opt-ig", "assignee_user_id": 1},
                   dmeta=drive_meta(name="the_edit_v2.mp4"),
                   pmeta={"configured": True, "url": PE_URL, "file_id": "1OyvZrmmmmDpumbGcgofd",
                          "kind": "folder", "name": "Keller Williams Keynote", "error": None},
                   stage="preview")
    assert both["suggested_task_name"] == "[IG] the edit | June - 2026", both["suggested_task_name"]
    # NO asset: the PARENT EVENT's item name composes the same convention.
    parent_only = resolve({"platform_id": "opt-ig", "assignee_user_id": 1}, dmeta={},
                          pmeta={"configured": True, "url": PE_URL, "file_id": "1OyvZrmmmmDpumbGcgofd",
                                 "kind": "folder", "name": "Keller Williams Keynote", "error": None},
                          stage="preview")
    assert parent_only["suggested_task_name"] == "[IG] Keller Williams Keynote | June - 2026"
    assert parent_only["parent_drive"]["name"] == "Keller Williams Keynote"
    # Owner + createdTime resolve from WHICHEVER link is present: parent-only here.
    owner = resolve({"platform_id": "opt-ig", "task_name": "[IG] Named | June - 2026"},
                    dmeta={},
                    pmeta={"configured": True, "url": PE_URL, "file_id": "1OyvZrmmmmDpumbGcgofd",
                           "kind": "folder", "name": "Keller Williams Keynote",
                           "owner_email": "alice@example.com",
                           "created_time": "2026-05-02T09:00:00.000Z", "error": None})
    assert owner["ready"] is True, owner["errors"]
    assert owner["assignee"]["id"] == 1 and owner["assignee"]["source"] == "drive_owner"
    assert owner["start_due"]["source"] == "drive_created" and owner["start_due"]["iso"] == "2026-05-02"
    print("  ok: prefill = asset name first, else event name; owner/createdTime from whichever link")


# --------------------------------------------------------------------------- #
# build_create_payload
# --------------------------------------------------------------------------- #
def test_build_payload_shape():
    r = resolve({"drive_url": FILE_URL, "platform_id": "opt-ig", "assignee_user_id": 1, "task_name": "[IG] Named | June - 2026", 
                 "start_due": "2026-05-01"})
    body = cw.build_create_payload(r, parent_id="86e1nwm8b")
    assert body["name"] == "[IG] Named | June - 2026"
    assert body["status"] == "standby" and body["parent"] == "86e1nwm8b"
    assert body["assignees"] == [1]
    assert body["start_date"] == cw.date_to_ms("2026-05-01") and body["due_date"] == body["start_date"]
    cf = {c["id"]: c["value"] for c in body["custom_fields"]}
    assert cf[cw.FIELD_FINAL_ASSET] == FILE_URL
    assert cf[cw.FIELD_PLATFORM] == "opt-ig"
    # The two traps: Ideator is NOT in the create body, Live Link is NEVER set.
    assert cw.FIELD_IDEATOR not in cf, "Ideator must be set via REST after create, not in payload"
    assert cw.FIELD_LIVE_LINK not in cf, "Live Link must stay empty"
    print("  ok: payload has Final Asset + Platform; NO Ideator, NO Live Link in body")


def test_description_passthrough_optional():
    """The Analyze panel's reformat notes ride an optional description: present →
    resolved + in the create body as `markdown_content` (so Markdown renders in
    ClickUp); absent/blank → no key at all (never an empty field); whitespace is
    trimmed; nothing else in the plan changes."""
    notes = "Reformat proposal — drafted from Pulse.\n\nEDL:\n- 0:00 → 0:06 — cold open"
    r = resolve({"drive_url": FILE_URL, "platform_id": "opt-ig", "assignee_user_id": 1,
                 "task_name": "[IG] Named | June - 2026", "description": f"  {notes}  "})
    assert r["ready"] is True and r["description"] == notes
    body = cw.build_create_payload(r, parent_id="86e1nwm8b")
    assert body["markdown_content"] == notes
    assert "description" not in body, "send the markdown field, not plain description"

    r2 = resolve({"drive_url": FILE_URL, "platform_id": "opt-ig", "assignee_user_id": 1,
                  "task_name": "[IG] Named | June - 2026", "description": "   "})
    assert r2["description"] is None
    body2 = cw.build_create_payload(r2, parent_id="86e1nwm8b")
    assert "markdown_content" not in body2 and "description" not in body2

    r3 = resolve({"drive_url": FILE_URL, "platform_id": "opt-ig", "assignee_user_id": 1,
                  "task_name": "[IG] Named | June - 2026"})
    assert r3["description"] is None
    body3 = cw.build_create_payload(r3, parent_id="86e1nwm8b")
    assert "markdown_content" not in body3 and "description" not in body3
    print("  ok: description rides resolve→payload as markdown_content; blank/absent stays omitted")


def test_description_markdown_links_roundtrip():
    """Marco's timestamp-link case: a typed/pasted '[1:13:17](url)' must reach the
    ClickUp payload's markdown_content field BYTE-FOR-BYTE — never escaped or
    flattened — so it renders as a clickable link on the created ticket."""
    body_text = ("Key moments:\n"
                 "- [1:13:17](https://youtu.be/dFakeFak051?t=4397) — the hook\n"
                 "- [0:42](https://youtu.be/dFakeFak051?t=42) — cold open")
    r = resolve({"drive_url": FILE_URL, "platform_id": "opt-ig", "assignee_user_id": 1,
                 "task_name": "[IG] Named | June - 2026", "description": body_text})
    assert r["ready"] is True
    assert r["description"] == body_text  # no escaping/flattening in resolve
    body = cw.build_create_payload(r, parent_id="86e1nwm8b")
    assert body["markdown_content"] == body_text  # nor in the payload build
    assert "[1:13:17](https://youtu.be/dFakeFak051?t=4397)" in body["markdown_content"]
    print("  ok: [mm:ss](url) timestamp links reach markdown_content verbatim")


# --------------------------------------------------------------------------- #
# Ideator read-back + create orchestration (FakeWriteClient)
# --------------------------------------------------------------------------- #
PE_LIST = cw.PARENT_EVENTS_LIST_ID
# Fixtures for the Parent-event dropdown override. The rejections are the shapes
# the real list actually contains: a subtask, a task in another list, and the
# month-parent LOOK-ALIKES ("July 2026" without the hyphen, "[Spanish] June |
# 2026") that must never be offered as a filing target.
PARENT_TASKS = {
    "pe-event": {"id": "pe-event", "name": "2026-07-21 | Founder x Entrepreneur Livestream",
                 "status": {"status": "in progress"}, "list": {"id": PE_LIST},
                 "url": "https://app.clickup.com/t/pe-event"},
    "pe-month": {"id": "pe-month", "name": "July - 2026", "status": {"status": "in progress"},
                 "list": {"id": PE_LIST}, "url": "https://app.clickup.com/t/pe-month"},
    "pe-sub": {"id": "pe-sub", "name": "2026-07-21 | Looks Like An Event", "parent": "pe-event",
               "status": {"status": "standby"}, "list": {"id": PE_LIST}},
    "pe-elsewhere": {"id": "pe-elsewhere", "name": "2026-07-21 | Wrong List",
                     "status": {"status": "standby"}, "list": {"id": "9999999"}},
    "pe-decoy": {"id": "pe-decoy", "name": "July 2026", "status": {"status": "complete"},
                 "list": {"id": PE_LIST}},
}


class FakeWriteClient:
    """Records every POST; routes the handful of ClickUp paths clickup_write uses."""

    def __init__(self, *, members=MEMBERS, options=None, monthly=None, ideator_persists=True,
                 statuses=None, status_persists=True, live_link_persists=True,
                 parent_persists=True, parent_tasks=None,
                 platform_lists=None, statuses_by_list_id=None):
        # Top-level Parent-Events tasks addressable by GET /task/{id} — the
        # dropdown override's verification target.
        self.parent_tasks = dict(PARENT_TASKS if parent_tasks is None else parent_tasks)
        self.members = members
        self.options = options if options is not None else [
            {"id": "opt-ig", "name": "Instagram"}, {"id": "opt-tt", "name": "TikTok"},
            {"id": "junk", "name": "https://instagram.com/p/x"},
        ]
        # The current month's parent (create/gather derive the label from today via
        # cw.month_label(), so the fixture must too or the suite breaks at month roll).
        self.monthly = monthly if monthly is not None else [{"id": "86e1nwm8b", "name": cw.month_label()}]
        self.statuses = statuses if statuses is not None else STATUSES
        # Platforms-folder shape for the SC-draft paths: the folder's lists
        # (platform_list_id) and folder-level statuses; per-list overrides via
        # statuses_by_list_id (GET /list/{id} falls back to self.statuses).
        self.platform_lists = platform_lists or []
        self.statuses_by_list_id = statuses_by_list_id or {}
        self.ideator_persists = ideator_persists
        self.status_persists = status_persists
        self.live_link_persists = live_link_persists
        self.parent_persists = parent_persists
        self.posts: list[tuple] = []
        self.gets: list[str] = []   # every GET path — the unset-path guard reads this
        self._ideator_uid = None
        self._created_status = None
        self._live_link = None
        self._created_parent = None

    def get(self, path, params=None):
        self.gets.append(path)
        if path == "/team":
            return {"teams": [{"id": "9399999001", "members": [{"user": m} for m in self.members]}]}
        if path.endswith("/field"):
            return {"fields": [{"id": cw.FIELD_PLATFORM, "type_config": {"options": self.options}}]}
        if path.startswith("/list/") and path.endswith("/task"):
            return {"tasks": self.monthly, "last_page": True}
        if path == "/folder/%s/list" % cw.PLATFORMS_FOLDER_ID:
            return {"lists": self.platform_lists}
        if path == "/folder/%s" % cw.PLATFORMS_FOLDER_ID:
            return {"statuses": PLATFORM_STATUSES}  # the folder-level workflow
        if path.startswith("/list/"):  # GET /list/{id} -> the list's statuses
            lid = path.split("/")[2]
            return {"statuses": self.statuses_by_list_id.get(lid, self.statuses)}
        if path.startswith("/task/") and path.split("/")[2] in self.parent_tasks:
            return self.parent_tasks[path.split("/")[2]]  # dropdown-override lookup
        if path.startswith("/task/"):  # read-back for ideator / status / live-link verification
            val = [{"id": self._ideator_uid}] if (self.ideator_persists and self._ideator_uid is not None) else []
            st = self._created_status if self.status_persists else "complete"
            link = self._live_link if self.live_link_persists else None
            return {"id": path.split("/")[2], "status": {"status": st},
                    "parent": self._created_parent if self.parent_persists else "wrongparent",
                    "custom_fields": [{"id": cw.FIELD_IDEATOR, "value": val},
                                      {"id": cw.FIELD_LIVE_LINK, "value": link}]}
        return {}

    def post(self, path, body):
        self.posts.append((path, body))
        if path.startswith("/list/") and path.endswith("/task"):
            if "parent" in body:  # subtask
                self._created_status = body.get("status")
                self._created_parent = body.get("parent")
                return {"id": "spbpivd37", "url": "https://app.clickup.com/t/spbpivd37"}
            return {"id": "monthlyNew", "url": "https://app.clickup.com/t/monthlyNew"}  # monthly parent
        if "/field/" in path:  # dedicated field endpoints, routed by field id
            if path.endswith(cw.FIELD_LIVE_LINK):  # set live link (url string value)
                self._live_link = body.get("value")
                return {}
            add = (body.get("value") or {}).get("add") or []  # set ideator (users value)
            self._ideator_uid = add[0] if add else None
            return {}
        return {}

    def put(self, path, body):
        # enforce_status's corrective update; status_persists=False stays broken
        # (the read-back path above keeps answering "complete").
        if path.startswith("/task/") and "status" in body:
            self._created_status = body["status"]
        return {}


def test_verify_ideator_parsing():
    fc = FakeWriteClient(ideator_persists=True)
    fc._ideator_uid = 2
    v = cw.verify_ideator(fc, "spbpivd37", 2)
    assert v["verified"] is True and v["persisted_ids"] == ["2"]
    v2 = cw.verify_ideator(fc, "spbpivd37", 7)  # different expected id
    assert v2["verified"] is False
    print("  ok: verify_ideator reads task back, matches the expected user id")


def test_create_happy_path_verified():
    fc = FakeWriteClient(ideator_persists=True)
    out = cw.create(fc, "9399999001", {"drive_url": FILE_URL, "parent_event_url": PE_URL, "platform_id": "opt-ig", "task_name": "[IG] Named | June - 2026", 
                                       "assignee_user_id": 1, "submission_type": "standard"},
                    session_email="alice@example.com")
    assert out["created"] is True and out["task_id"] == "spbpivd37"
    assert out["ideator"]["source"] == "session"  # the signed-in creator
    assert out["monthly_parent"]["created"] is False  # the current month's parent already existed
    assert out["ideator_verification"]["verified"] is True
    assert out["status"] == "standby" and out["status_verification"]["verified"] is True
    # exactly one subtask POST + one ideator field POST; NO monthly-parent POST.
    list_posts = [p for p in fc.posts if p[0].endswith("/task")]
    field_posts = [p for p in fc.posts if "/field/" in p[0]]
    assert len(list_posts) == 1 and "parent" in list_posts[0][1]
    assert len(field_posts) == 1 and cw.FIELD_IDEATOR in field_posts[0][0]
    print("  ok: create -> subtask + Ideator set + read-back verified; parent reused")


def test_create_creates_monthly_parent_when_missing():
    fc = FakeWriteClient(monthly=[])  # no June - 2026 yet
    out = cw.create(fc, "9399999001", {"drive_url": FILE_URL, "parent_event_url": PE_URL, "platform_id": "opt-ig", "task_name": "[IG] Named | June - 2026", 
                                       "assignee_user_id": 1},
                    session_email="alice@example.com")
    assert out["created"] is True and out["monthly_parent"]["created"] is True
    task_posts = [p for p in fc.posts if p[0].endswith("/task")]
    assert len(task_posts) == 2  # parent first (no 'parent' key), then subtask (has 'parent')
    assert "parent" not in task_posts[0][1] and "parent" in task_posts[1][1]
    print("  ok: missing monthly parent is created, then the subtask hangs off it")


def test_create_ideator_not_persisted_is_loud():
    fc = FakeWriteClient(ideator_persists=False)  # ClickUp drops the users field
    out = cw.create(fc, "9399999001", {"drive_url": FILE_URL, "parent_event_url": PE_URL, "platform_id": "opt-ig",
                                       "task_name": "[IG] Named | June - 2026",
                                       "assignee_user_id": 1},
                    session_email="alice@example.com")
    assert out["created"] is True
    assert out["ideator_verification"]["verified"] is False  # surfaced, not swallowed
    print("  ok: Ideator that doesn't persist -> verified False (loud), ticket still reported")


def test_create_status_not_persisted_loud():
    fc = FakeWriteClient(status_persists=False)  # ClickUp shows a different status on read-back
    out = cw.create(fc, "9399999001", {"drive_url": FILE_URL, "parent_event_url": PE_URL, "platform_id": "opt-ig", "task_name": "[IG] Named | June - 2026", 
                                       "assignee_user_id": 1, "status": "in progress"})
    assert out["created"] is True and out["status"] == "in progress"
    sv = out["status_verification"]
    assert sv["verified"] is False  # surfaced, not swallowed
    assert sv["corrected"] is True, "a corrective PUT must have been attempted first"
    print("  ok: status that doesn't persist -> corrective PUT attempted, verified False (loud)")


def test_create_blocked_writes_nothing():
    fc = FakeWriteClient()
    out = cw.create(fc, "9399999001", {"drive_url": FILE_URL})  # no platform, no assignee
    assert out["created"] is False and out["resolution"]["ready"] is False
    assert fc.posts == [], "a non-ready plan must write NOTHING to ClickUp"
    print("  ok: blocked plan -> zero POSTs (never a silent/partial write)")


# ---- event-aware parent routing (confirmation-gated, never silent) ---- #
from datetime import date as _date  # noqa: E402

LIVE_EVENTS = [
    {"task_id": "ev-mylett", "name": "2026-06-25 | The Ed Mylett Show",
     "event_name": "The Ed Mylett Show", "event_date": _date.today().isoformat()},
    {"task_id": "ev-other", "name": "2026-06-24 | Founder x Dad Gang",
     "event_name": "Founder x Dad Gang", "event_date": _date.today().isoformat()},
]
TITLE_DF = {"mylett": 2, "dad": 111, "gang": 15}
EVENT_INPUTS = {"drive_url": FILE_URL, "parent_event_url": PE_URL, "platform_id": "opt-ig",
                "task_name": "[IG] Ed Mylett Clips | June - 2026", "assignee_user_id": 1,
                "submission_type": "standard"}


def test_parent_plan_proposes_match_monthly_alternative():
    r = cw.resolve_submission(
        EVENT_INPUTS, options=OPTIONS, members_by_id=BY_ID, members_by_email=BY_EMAIL,
        drive_meta=drive_meta(), monthly_parent={"id": "m1", "name": "June - 2026"},
        monthly_label="June - 2026", statuses=STATUSES, session_email="alice@example.com",
        stage="preview", live_events=LIVE_EVENTS, title_df=TITLE_DF)
    plan = r["parent_plan"]
    assert plan["mode"] == "event" and plan["source"] == "matched"
    assert plan["event"]["task_id"] == "ev-mylett"
    assert "ed mylett" in plan["event"]["why"]  # the human-readable WHY line
    assert plan["monthly"]["label"] == "June - 2026"  # the explicit alternative
    assert [c["task_id"] for c in plan["candidates"]] == ["ev-mylett"]
    print("  ok: matching name -> event proposed w/ why; monthly stays the alternative")


def test_parent_plan_no_match_monthly_default():
    r = cw.resolve_submission(
        {**EVENT_INPUTS, "task_name": "[IG] Totally unrelated | June - 2026"},
        options=OPTIONS, members_by_id=BY_ID, members_by_email=BY_EMAIL,
        drive_meta=drive_meta(), monthly_parent={"id": "m1", "name": "June - 2026"},
        monthly_label="June - 2026", statuses=STATUSES, session_email="alice@example.com",
        live_events=LIVE_EVENTS, title_df=TITLE_DF)
    plan = r["parent_plan"]
    assert plan["mode"] == "monthly" and plan["source"] == "default"
    assert plan["candidates"] == [] and plan["event"] is None
    print("  ok: no match -> monthly default unchanged, zero candidates")


def test_parent_plan_no_events_passed_is_legacy():
    # Callers that don't plumb the registry (tests, scripts) get the old
    # behavior exactly: monthly default, no candidates.
    r = cw.resolve_submission(
        EVENT_INPUTS, options=OPTIONS, members_by_id=BY_ID, members_by_email=BY_EMAIL,
        drive_meta=drive_meta(), monthly_parent={"id": "m1", "name": "June - 2026"},
        monthly_label="June - 2026", statuses=STATUSES, session_email="alice@example.com")
    assert r["parent_plan"]["mode"] == "monthly"
    print("  ok: no live_events plumbed -> legacy monthly behavior")


def test_create_routes_to_confirmed_event_parent():
    fc = FakeWriteClient()
    out = cw.create(fc, "9399999001",
                    {**EVENT_INPUTS, "parent_choice": {"type": "event", "task_id": "ev-mylett"}},
                    session_email="alice@example.com",
                    live_events=LIVE_EVENTS, title_df=TITLE_DF)
    assert out["created"] is True
    assert out["parent"]["mode"] == "event" and out["parent"]["id"] == "ev-mylett"
    assert out["parent"]["source"] == "manual" and "ed mylett" in out["parent"]["why"]
    assert out["parent_verification"]["verified"] is True
    task_posts = [p for p in fc.posts if p[0].endswith("/task")]
    assert len(task_posts) == 1 and task_posts[0][1]["parent"] == "ev-mylett"
    print("  ok: confirmed event choice -> subtask under the event, read-back verified")


def test_create_no_choice_falls_to_monthly_loudly():
    # CREATE with a match but NO explicit parent_choice: the card that was
    # confirmed may never have shown this match (registry refresh between
    # preview and create), so routing would write under an UNSHOWN parent.
    # The write goes to the monthly default and says so.
    fc = FakeWriteClient()
    out = cw.create(fc, "9399999001", dict(EVENT_INPUTS),
                    session_email="alice@example.com",
                    live_events=LIVE_EVENTS, title_df=TITLE_DF)
    assert out["created"] is True
    assert out["parent"]["mode"] == "monthly", out["parent"]
    assert any("no parent was confirmed" in w for w in out["warnings"]), out["warnings"]
    task_posts = [p for p in fc.posts if p[0].endswith("/task")]
    assert task_posts[0][1]["parent"] == "86e1nwm8b"  # the monthly parent, never the event
    print("  ok: unconfirmed match -> monthly parent + loud warning (never an unshown parent)")


def test_create_monthly_choice_overrides_match():
    fc = FakeWriteClient()
    out = cw.create(fc, "9399999001",
                    {**EVENT_INPUTS, "parent_choice": {"type": "monthly"}},
                    session_email="alice@example.com",
                    live_events=LIVE_EVENTS, title_df=TITLE_DF)
    assert out["created"] is True
    assert out["parent"]["mode"] == "monthly"
    assert out["parent"]["id"] == "86e1nwm8b"  # the existing monthly parent
    assert out["parent_verification"]["verified"] is True
    print("  ok: explicit monthly choice beats the event match")


def test_create_stale_event_choice_blocks():
    # The confirmed event no longer matches the (re-resolved) name -> the create
    # writes NOTHING; silent re-routing is out of contract.
    fc = FakeWriteClient()
    out = cw.create(fc, "9399999001",
                    {**EVENT_INPUTS, "task_name": "[IG] Renamed unrelated | June - 2026",
                     "parent_choice": {"type": "event", "task_id": "ev-mylett"}},
                    session_email="alice@example.com",
                    live_events=LIVE_EVENTS, title_df=TITLE_DF)
    assert out["created"] is False
    assert any("re-verified" in e for e in out["resolution"]["errors"])
    assert fc.posts == [], "a stale parent choice must write NOTHING"
    print("  ok: stale event choice -> blocked, zero POSTs")


def test_create_parent_not_persisted_is_loud():
    fc = FakeWriteClient(parent_persists=False)
    out = cw.create(fc, "9399999001", dict(EVENT_INPUTS),
                    session_email="alice@example.com",
                    live_events=LIVE_EVENTS, title_df=TITLE_DF)
    assert out["created"] is True
    assert out["parent_verification"]["verified"] is False  # surfaced, not swallowed
    print("  ok: parent that doesn't persist -> verified False (loud)")


# --------------------------------------------------------------------------- #
# Parent-event dropdown (operator override) — the manual path, which validates
# against ClickUp ITSELF rather than the matcher's candidate list.
# --------------------------------------------------------------------------- #
def test_classify_parent_option_accepts_real_shapes_rejects_decoys():
    ev = cw.classify_parent_option(PARENT_TASKS["pe-event"])
    assert ev["kind"] == "event" and ev["sort_key"] == "2026-07-21"
    assert ev["event_name"] == "Founder x Entrepreneur Livestream"
    mo = cw.classify_parent_option(PARENT_TASKS["pe-month"])
    assert mo["kind"] == "month" and mo["sort_key"] == "2026-07"
    # Every one of these EXISTS in the live list and must never be offered.
    for name in ("July 2026", "[Spanish] June | 2026", "[Tea with FounderHQ]",
                 "Dailyvlog 338", "2026-13-45 | Not A Date"):
        assert cw.classify_parent_option({"id": "x", "name": name}) is None, name
    # Archive-era dated parents are excluded — not filing targets.
    assert cw.classify_parent_option({"id": "x", "name": "2019-03-01 | Old"}) is None
    print("  ok: dated + month parents classify; decoys/archive/subtask shapes rejected")


def test_list_parent_options_sorts_newest_first_and_flags_cap():
    class Pager:
        def __init__(self, pages):
            self.pages = pages

        def get(self, path, params=None):
            page = int(dict(params)["page"])
            last = page >= len(self.pages) - 1
            return {"tasks": self.pages[page] if page < len(self.pages) else [],
                    "last_page": last}

    tasks = [
        {"id": "e1", "name": "2026-05-02 | Older", "list": {"id": PE_LIST}},
        {"id": "e2", "name": "2026-07-21 | Newest", "list": {"id": PE_LIST}},
        {"id": "m1", "name": "June - 2026", "list": {"id": PE_LIST}},
        {"id": "e3", "name": "2026-06-10 | Middle", "list": {"id": PE_LIST}},
        {"id": "m2", "name": "July - 2026", "list": {"id": PE_LIST}},
        {"id": "junk", "name": "July 2026", "list": {"id": PE_LIST}},
    ]
    out = cw.list_parent_options(Pager([tasks]), max_pages=2)
    assert [o["task_id"] for o in out["events"]] == ["e2", "e3", "e1"], out["events"]
    assert [o["task_id"] for o in out["months"]] == ["m2", "m1"], out["months"]
    assert out["capped"] is False and out["oldest_event_date"] == "2026-05-02"

    # A list that never reports last_page inside the budget IS capped, and says so.
    capped = cw.list_parent_options(Pager([tasks, tasks, tasks]), max_pages=2)
    assert capped["capped"] is True
    assert len(capped["events"]) == 3, "repeat task ids must dedupe, not double-count"
    print("  ok: newest-first within kind, dedup across pages, cap reported honestly")


def test_verify_parent_option_rejects_subtask_wrong_list_and_missing():
    fc = FakeWriteClient()
    assert cw.verify_parent_option(fc, "pe-event")["ok"] is True
    assert cw.verify_parent_option(fc, "pe-sub")["reason"] == "not_top_level"
    assert cw.verify_parent_option(fc, "pe-elsewhere")["reason"] == "wrong_list"
    assert cw.verify_parent_option(fc, "pe-decoy")["reason"] == "not_a_parent_event"
    print("  ok: only top-level, in-list, correctly-named parents verify")


def test_manual_override_routes_to_chosen_parent():
    fc = FakeWriteClient()
    out = cw.create(fc, "9399999001",
                    {**EVENT_INPUTS,
                     "parent_choice": {"type": "event_manual", "task_id": "pe-event"}},
                    session_email="alice@example.com",
                    live_events=LIVE_EVENTS, title_df=TITLE_DF)
    assert out["created"] is True
    assert out["parent"]["mode"] == "event" and out["parent"]["id"] == "pe-event"
    assert out["parent"]["source"] == "manual_override"
    assert out["parent"]["label"] == "2026-07-21 | Founder x Entrepreneur Livestream"
    assert out["parent_verification"]["verified"] is True
    task_posts = [p for p in fc.posts if p[0].endswith("/task")]
    # SAME linkage mechanism as every other parent: ClickUp subtask nesting.
    assert len(task_posts) == 1 and task_posts[0][1]["parent"] == "pe-event"
    print("  ok: dropdown pick -> subtask under that parent, read-back verified")


def test_manual_override_beats_matcher_candidate():
    # The name matches ev-mylett, but the operator picked a different parent.
    # The explicit pick wins and the match is NOT silently used.
    fc = FakeWriteClient()
    out = cw.create(fc, "9399999001",
                    {**EVENT_INPUTS,
                     "parent_choice": {"type": "event_manual", "task_id": "pe-event"}},
                    session_email="alice@example.com",
                    live_events=LIVE_EVENTS, title_df=TITLE_DF)
    assert out["parent"]["id"] == "pe-event", "the matcher must not override the operator"
    assert out["parent"]["source"] == "manual_override"
    assert "dropdown" in out["parent"]["why"]
    task_posts = [p for p in fc.posts if p[0].endswith("/task")]
    assert task_posts[0][1]["parent"] != "ev-mylett", "the matched event must NOT win"
    print("  ok: explicit dropdown pick outranks the matcher's proposal")


def test_manual_override_month_parent_is_labelled_honestly():
    fc = FakeWriteClient()
    out = cw.create(fc, "9399999001",
                    {**EVENT_INPUTS,
                     "parent_choice": {"type": "event_manual", "task_id": "pe-month"}},
                    session_email="alice@example.com",
                    live_events=LIVE_EVENTS, title_df=TITLE_DF)
    assert out["created"] is True and out["parent"]["id"] == "pe-month"
    assert "month parent" in out["parent"]["why"]
    print("  ok: month parent chosen by hand is labelled as a month parent")


def test_manual_override_rejected_parent_writes_nothing():
    for bad in ("pe-sub", "pe-elsewhere", "pe-decoy"):
        fc = FakeWriteClient()
        out = cw.create(fc, "9399999001",
                        {**EVENT_INPUTS,
                         "parent_choice": {"type": "event_manual", "task_id": bad}},
                        session_email="alice@example.com",
                        live_events=LIVE_EVENTS, title_df=TITLE_DF)
        assert out["created"] is False, bad
        assert any("rejected" in e for e in out["resolution"]["errors"]), out["resolution"]["errors"]
        assert fc.posts == [], f"{bad}: a rejected parent must write NOTHING"
    print("  ok: subtask / wrong-list / decoy picks block the create, zero POSTs")


def test_verify_parent_option_rejects_archived_and_bad_ids():
    fc = FakeWriteClient(parent_tasks={
        **PARENT_TASKS,
        "pe-arch": {"id": "pe-arch", "name": "2026-07-20 | Archived Event", "archived": True,
                    "status": {"status": "complete"}, "list": {"id": PE_LIST}},
        "pe-old": {"id": "pe-old", "name": "2019-03-01 | Archive Era",
                   "status": {"status": "complete"}, "list": {"id": PE_LIST}},
        "pe-oldmonth": {"id": "pe-oldmonth", "name": "December - 2019",
                        "status": {"status": "complete"}, "list": {"id": PE_LIST}},
        "pe-loose": {"id": "pe-loose", "name": "June-2026",  # not the canonical task
                     "status": {"status": "standby"}, "list": {"id": PE_LIST}},
        "pe-liar": {"id": "somethingelse", "name": "2026-07-20 | Wrong Id Back",
                    "status": {"status": "standby"}, "list": {"id": PE_LIST}},
    })
    # An archived parent is excluded from the LISTING, so the write gate must
    # exclude it too — otherwise it's the weaker predicate.
    assert cw.verify_parent_option(fc, "pe-arch")["reason"] == "archived"
    # Archive-era gets an ACCURATE reason, not "that isn't a dated event".
    old = cw.verify_parent_option(fc, "pe-old")
    assert old["reason"] == "archive_era" and "archive-era" in old["detail"]
    assert cw.verify_parent_option(fc, "pe-oldmonth")["reason"] == "archive_era"
    assert cw.verify_parent_option(fc, "pe-loose")["reason"] == "month_not_canonical"
    # ClickUp answering with a different task than requested is caught HERE.
    assert cw.verify_parent_option(fc, "pe-liar")["reason"] == "id_mismatch"
    # Path-shaped input never reaches the URL.
    bad = cw.verify_parent_option(fc, "abc/../../list/999/task?x=1")
    assert bad["reason"] == "bad_id" and not any("999" in g for g in fc.gets)
    print("  ok: archived / archive-era / non-canonical / id-mismatch / bad-id all rejected")


def test_transient_clickup_failure_is_not_reported_as_a_bad_choice():
    class Flaky(FakeWriteClient):
        def get(self, path, params=None):
            if path.startswith("/task/pe-"):
                raise requests.exceptions.ConnectionError("connection reset")
            return super().get(path, params)

    fc = Flaky()
    out = cw.create(fc, "9399999001",
                    {**EVENT_INPUTS,
                     "parent_choice": {"type": "event_manual", "task_id": "pe-event"}},
                    session_email="alice@example.com",
                    live_events=LIVE_EVENTS, title_df=TITLE_DF)
    assert out["created"] is False and fc.posts == []
    errs = " ".join(out["resolution"]["errors"])
    assert "Couldn't reach ClickUp" in errs, errs
    assert "rejected" not in errs, "an outage must not read as a bad parent choice"
    print("  ok: ClickUp outage -> 'try again', never 'your parent was rejected'")


def test_list_parent_options_treats_empty_page_as_the_end():
    class Pager:
        def get(self, path, params=None):
            page = int(dict(params)["page"])
            # No `last_page` key at all — the documented ClickUp quirk.
            return {"tasks": [{"id": "e1", "name": "2026-05-02 | Only",
                               "list": {"id": PE_LIST}}] if page == 0 else []}

    out = cw.list_parent_options(Pager(), max_pages=2)
    assert out["capped"] is False, "an empty page ends the list — not a cap"
    assert len(out["events"]) == 1
    print("  ok: absent last_page + empty page -> end of list, capped=False")


def test_gather_context_never_takes_the_form_down():
    """The parent-options fetch is the form's ONLY optional dependency; every
    other gather_context read was always load-bearing. A non-RequestException
    from it (malformed payload -> AttributeError, thread exhaustion ->
    RuntimeError) must degrade, not 500 /api/submit/context and leave the form
    unrenderable — which would block ticket creation by EVERY route."""
    original = cw.list_parent_options
    for exc in (AttributeError("'str' object has no attribute 'get'"),
                RuntimeError("can't start new thread")):
        def boom(*_a, **_kw):
            raise exc
        cw.list_parent_options = boom
        try:
            ctx = cw.gather_context(FakeWriteClient(), "9399999001")
        finally:
            cw.list_parent_options = original
        assert ctx["parent_options"]["events"] == [], type(exc).__name__
        assert "error" in ctx["parent_options"], type(exc).__name__
        # The rest of the form is untouched — Automatic still files the ticket.
        assert ctx["platform_options"] and ctx["members"] and ctx["statuses"]
        assert ctx["monthly_parent"]["label"] == cw.month_label()
    print("  ok: a broken parent-options fetch degrades (any exception), never 500s the form")


def test_gather_context_carries_the_platform_folder_statuses():
    """The SC Status select's source: ctx.sc_statuses is the Platforms
    FOLDER's set (SC drafts file in a platform list — offering Parent Events'
    "ready to post" is what armed the 2026-08-11 400), with its own entry
    default; a failed folder fetch degrades to None (UI falls back, the
    per-target validation at preview stays the guard) and never takes the
    form down."""
    ctx = cw.gather_context(FakeWriteClient(), "9399999001")
    assert [s["status"] for s in ctx["sc_statuses"]] == ["queued", "in progress", "complete"]
    assert ctx["sc_default_status"] == "queued"
    assert [s["status"] for s in ctx["statuses"]] == [s["status"] for s in STATUSES], (
        "the normal pipeline set must stay Parent Events' — untouched")

    class NoFolder(FakeWriteClient):
        def get(self, path, params=None):
            if path == "/folder/%s" % cw.PLATFORMS_FOLDER_ID:
                raise requests.exceptions.ConnectionError("connection reset")
            return super().get(path, params)

    ctx2 = cw.gather_context(NoFolder(), "9399999001")
    assert ctx2["sc_statuses"] is None, "unavailable must be None, not a fake set"
    assert ctx2["sc_default_status"] == "standby"
    assert ctx2["platform_options"] and ctx2["statuses"], "form still renders"
    print("  ok: ctx carries the Platforms-folder statuses; a failed fetch degrades to None")


def test_preview_sources_sc_statuses_from_the_target_list():
    """The ENFORCEMENT WIRING (create() re-resolves through preview at
    stage='create'): preview must fetch the resolved TARGET list's statuses
    and validate against them — the exact call chain that was missing on
    2026-08-11, when "ready to post" sailed through resolution and ClickUp
    400'd the whole create."""
    sc_inputs = {"platform_id": "opt-ig", "assignee_user_id": 1,
                 "task_name": "Second run, new hook", "submission_type": "standard",
                 "second_chance_of": "instagram:igmed:previewpin1",
                 "second_chance_channel": "instagram"}

    def run(inputs):
        cw._PLATFORM_LIST_CACHE.clear()
        fc = FakeWriteClient(platform_lists=[{"id": "L-IG", "name": "Instagram"}],
                             statuses_by_list_id={"L-IG": PLATFORM_STATUSES})
        try:
            return cw.preview(fc, "9399999001", inputs,
                              session_email="alice@example.com")
        finally:
            cw._PLATFORM_LIST_CACHE.clear()

    # tonight's shape blocks BEFORE any write could be attempted
    out = run({**sc_inputs, "status": "ready to post"})
    assert not out["ready"]
    assert any("ready to post" in e and "Instagram" in e for e in out["errors"]), out["errors"]
    # no explicit status -> the TARGET list's entry status, not Parent Events'
    out2 = run(sc_inputs)
    assert out2["ready"] and out2["status"] == "queued", (out2["status"], out2["errors"])
    # a normal ticket through the same wiring keeps the Parent Events default
    out3 = run({"drive_url": FILE_URL, "platform_id": "opt-ig",
                "assignee_user_id": 1, "task_name": "[IG] Normal | June - 2026",
                "submission_type": "standard"})
    assert out3["ready"] and out3["status"] == "standby", (out3["status"], out3["errors"])
    print("  ok: preview fetches the target list's statuses for SC drafts — "
          "the create-stage re-resolve can no longer pass a status ClickUp lacks")


def test_manual_override_empty_task_id_blocks():
    fc = FakeWriteClient()
    out = cw.create(fc, "9399999001",
                    {**EVENT_INPUTS, "parent_choice": {"type": "event_manual", "task_id": ""}},
                    session_email="alice@example.com",
                    live_events=LIVE_EVENTS, title_df=TITLE_DF)
    assert out["created"] is False and fc.posts == []
    print("  ok: event_manual with no task_id blocks instead of silently defaulting")


def test_unset_dropdown_is_byte_for_byte_the_old_behaviour():
    """THE regression guard for Slice 1: with no parent_choice, the create must
    issue the exact same calls and the exact same payload as before the dropdown
    existed — same parent, same body, and NO extra ClickUp reads."""
    fc_plain = FakeWriteClient()
    out = cw.create(fc_plain, "9399999001", dict(EVENT_INPUTS),
                    session_email="alice@example.com",
                    live_events=LIVE_EVENTS, title_df=TITLE_DF)
    assert out["created"] is True
    assert out["parent"]["mode"] == "monthly" and out["parent"]["id"] == "86e1nwm8b"
    assert out["parent"]["source"] == "default"
    body = [p for p in fc_plain.posts if p[0].endswith("/task")][0][1]
    assert body["parent"] == "86e1nwm8b"
    assert set(body) == {"name", "status", "parent", "custom_fields", "assignees",
                         "start_date", "due_date"}, body
    # And the resolver adds no manual-override residue to the plan.
    plan = out["parent"]
    assert "manual_override" not in str(plan["source"])

    # NO EXTRA READS. Asserting the payload alone would still pass if preview()
    # started issuing an unconditional verify_parent_option GET on every create,
    # which is exactly the regression this guard exists to catch. The only
    # /task/ GETs on the unset path are the post-create read-backs, and none of
    # them may target a dropdown-option id.
    task_gets = [g for g in fc_plain.gets if g.startswith("/task/")]
    assert all(g.split("/")[2] not in PARENT_TASKS for g in task_gets), task_gets
    create_idx = fc_plain.gets.index("/team")  # preview's first read
    pre_create_task_gets = [g for g in fc_plain.gets[create_idx:] if g.startswith("/task/")]
    assert all("spbpivd37" in g for g in pre_create_task_gets), pre_create_task_gets

    # And the override path DOES read the chosen parent — proving the assertion
    # above can actually fail (a guard that can't fail guards nothing).
    fc_set = FakeWriteClient()
    cw.create(fc_set, "9399999001",
              {**EVENT_INPUTS, "parent_choice": {"type": "event_manual", "task_id": "pe-event"}},
              session_email="alice@example.com", live_events=LIVE_EVENTS, title_df=TITLE_DF)
    assert any(g == "/task/pe-event" for g in fc_set.gets), fc_set.gets
    print("  ok: unset dropdown == pre-existing behaviour — payload AND read set unchanged")


def test_set_live_link_writes_dedicated_endpoint_and_verifies():
    fc = FakeWriteClient()
    url = "https://www.instagram.com/p/TOOWAMKQ948/"
    cw.set_live_link(fc, "task1", url)
    assert fc.posts == [(f"/task/task1/field/{cw.FIELD_LIVE_LINK}", {"value": url})], fc.posts
    v = cw.verify_live_link(fc, "task1", url)
    assert v["verified"] is True and v["persisted"] == url, v


def test_verify_live_link_not_persisted_is_loud():
    fc = FakeWriteClient(live_link_persists=False)
    url = "https://www.instagram.com/p/TOOWAMKQ948/"
    cw.set_live_link(fc, "task1", url)
    v = cw.verify_live_link(fc, "task1", url)
    assert v["verified"] is False and v["persisted"] == "", v


def main() -> int:
    tests = [
        test_month_label_locale_proof, test_date_conversions, test_filter_platform_options_drops_junk,
        test_resolve_ready_manual_standard, test_name_guard_and_drive_suggestion,
        test_suggest_task_name_cleaning, test_resolve_ideator_from_session,
        test_resolve_drive_owner_to_member,
        test_resolve_owner_not_member_blocks, test_resolve_missing_platform_and_assignee,
        test_resolve_repurposed_requires_ideator, test_resolve_manual_ideator_override_on_standard,
        test_resolve_monthly_parent_will_be_created, test_resolve_invalid_drive_url,
        test_resolve_status_default_standby, test_resolve_status_explicit_and_invalid,
        test_drive_links_fully_optional, test_assignee_always_required_session_default,
        test_final_asset_link_optional,
        test_name_guard_create_only_preview_prefills, test_prefill_priority_and_owner_fallback,
        test_build_payload_shape, test_description_passthrough_optional,
        test_description_markdown_links_roundtrip,
        test_verify_ideator_parsing, test_create_happy_path_verified,
        test_create_creates_monthly_parent_when_missing, test_create_ideator_not_persisted_is_loud,
        test_create_status_not_persisted_loud, test_create_blocked_writes_nothing,
        test_parent_plan_proposes_match_monthly_alternative,
        test_parent_plan_no_match_monthly_default,
        test_parent_plan_no_events_passed_is_legacy,
        test_create_routes_to_confirmed_event_parent,
        test_create_no_choice_falls_to_monthly_loudly,
        test_create_monthly_choice_overrides_match,
        test_create_stale_event_choice_blocks,
        test_create_parent_not_persisted_is_loud,
        test_classify_parent_option_accepts_real_shapes_rejects_decoys,
        test_list_parent_options_sorts_newest_first_and_flags_cap,
        test_verify_parent_option_rejects_subtask_wrong_list_and_missing,
        test_verify_parent_option_rejects_archived_and_bad_ids,
        test_transient_clickup_failure_is_not_reported_as_a_bad_choice,
        test_list_parent_options_treats_empty_page_as_the_end,
        test_gather_context_never_takes_the_form_down,
        test_manual_override_routes_to_chosen_parent,
        test_manual_override_beats_matcher_candidate,
        test_manual_override_month_parent_is_labelled_honestly,
        test_manual_override_rejected_parent_writes_nothing,
        test_manual_override_empty_task_id_blocks,
        test_unset_dropdown_is_byte_for_byte_the_old_behaviour,
        test_set_live_link_writes_dedicated_endpoint_and_verifies,
        test_verify_live_link_not_persisted_is_loud,
        test_second_chance_draft_resolution_and_payload,
        test_second_chance_list_names,
        test_sc_status_validates_against_the_target_list,
        test_gather_context_carries_the_platform_folder_statuses,
        test_preview_sources_sc_statuses_from_the_target_list,
        test_verify_standalone_and_field_catches_drops,
        test_create_executes_the_draft_branch_end_to_end,
        test_create_clickup_failures_are_loud_and_never_double_post,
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

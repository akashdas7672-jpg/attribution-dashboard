"""Tests for the Second Chances naming/provenance slice (2026-08-09).

Pins:
  1. TITLES ARE FULLY FREE. The write path never appends a chance suffix, never
     falls back to a suggested name for a second-chance draft, REQUIRES an
     explicit name, and REJECTS a name that re-imports a chance marker — the
     marker lives in the "Second Chance Of" field + the description line only.
  2. THE CREATE PAYLOAD IS BYTE-STABLE: field id 2bcf6f50-… carries the
     canonical post_id; the description passes through untouched; placement is
     STANDALONE (no parent).
  3. FIELD PARSING: populated -> 'field' (via-Pulse); whitespace == absent;
     a malformed value stays raw with sc_of_post_id NULL — the explicit
     unlinked-provenance state, never dropped, never guessed.
  4. DETECTION matches the six census variants (title AND description),
     matches nothing in the negative set (the census' own false-positive
     families: bare "chance", podcast "Repost" re-airs), and follows the
     CURRENT sync (a renamed false positive self-heals) while 'field'
     provenance LATCHES (a sibling ticket sharing the content row must not
     clear it).
  5. RESOLUTION is recomputed each sync: a late-arriving post links up; a
     value that stops resolving reverts to NULL.

No network, no pytest. Run directly:
    ./.venv/bin/python tests/web/test_sc_provenance.py
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

_TMP = tempfile.mkdtemp(prefix="sc_provenance_test_")
os.environ["ATTRIBUTION_DB_PATH"] = str(Path(_TMP) / "test.db")

from db import db  # noqa: E402
from ingest import clickup  # noqa: E402
from ingest import clickup_write as cw  # noqa: E402

FIELD = "80b891ba-f90d-0d3b-f162-95d06910bf3f"
OPTIONS = [{"id": "opt-ig", "label": "Instagram"}, {"id": "opt-tt", "label": "TikTok"}]
MEMBERS = {"7": {"id": 7, "username": "Test Editor", "email": "t@agency.com"}}


def _resolve(name, *, sc=True, stage="create", platform_id="opt-ig"):
    inputs = {
        "task_name": name,
        "platform_id": platform_id,
        "description": ("Second chance (2nd) of: https://www.instagram.com/reel/X1/\n\n"
                        "**Original run:** 42,113 views of 1,000,000 target (4.21%)"),
    }
    if sc:
        inputs["second_chance_of"] = "instagram:igmed:17999999999999011"
        inputs["second_chance_channel"] = "instagram"
        inputs["second_chance_format"] = "INSTAGRAM_REEL"
    inputs["assignee_user_id"] = 7
    inputs["start_due"] = "2026-08-10"      # fixed — the payload assertion is byte-level
    return cw.resolve_submission(
        inputs, options=OPTIONS, members_by_id=MEMBERS, members_by_email={},
        drive_meta={}, monthly_parent=None, monthly_label="August | 2026",
        stage=stage)


# --------------------------------------------------- 1. free-title guarantees
def test_sc_draft_requires_an_explicit_name():
    """BOTH stages (2026-08-11 chip): the create-only guard let preview claim
    "Ready" on an unnamed draft, then create refused — a confirm card
    promising a write it would not perform. SC drafts have no prefill to
    protect, so preview blocks too."""
    for stage in ("preview", "create"):
        r = _resolve("", stage=stage)
        assert any("Name the re-edit" in e for e in r["errors"]), (stage, r["errors"])
        assert not r["ready"], f"an unnamed SC draft must never be ready at {stage}"


def test_sc_draft_rejects_a_chance_marker_in_the_name():
    for bad in ("Great hook — 2nd Chance", "SECOND CHANCE reedit of the thing",
                "[IG] the hook (3rd chance)", "Great hook (second-chance)",
                "2nd-chance cut"):
        r = _resolve(bad)
        assert any("Drop the chance marker" in e for e in r["errors"]), (bad, r["errors"])


def test_sc_draft_keeps_the_typed_name_byte_for_byte():
    name = "You're the niche — own the room"
    r = _resolve(name)
    assert r["errors"] == [], r["errors"]
    assert r["task_name"] == name          # no suffix, no normalization
    assert r["second_chance"]["post_id"] == "instagram:igmed:17999999999999011"


def test_sc_draft_never_gets_a_suggested_name(review_1=True):
    """Review #1: the preview's pristine-field autofill would insert
    suggested_task_name into the empty name box — the exact inheritance the
    free-title decision retired. SC drafts must carry NO suggestion at all."""
    inputs = {"task_name": "", "platform_id": "opt-ig",
              "second_chance_of": "instagram:igmed:1",
              "second_chance_channel": "instagram",
              "second_chance_format": "INSTAGRAM_REEL",
              "assignee_user_id": 7}
    r = cw.resolve_submission(
        inputs, options=OPTIONS, members_by_id=MEMBERS, members_by_email={},
        drive_meta={"name": "Fanatics Event 11h30", "file_id": "f1", "kind": "file"},
        monthly_parent=None, monthly_label="August | 2026", stage="preview")
    assert not r["suggested_task_name"], r["suggested_task_name"]
    r2 = cw.resolve_submission(
        dict(inputs), options=OPTIONS, members_by_id=MEMBERS, members_by_email={},
        drive_meta={"name": "Fanatics Event 11h30", "file_id": "f1", "kind": "file"},
        monthly_parent=None, monthly_label="August | 2026", stage="create")
    assert any("Name the re-edit" in e for e in r2["errors"])


def test_sc_field_value_shape_guard():
    r = _resolve("Good name")
    assert r["errors"] == []
    inputs_bad = {"task_name": "Good name", "platform_id": "opt-ig",
                  "second_chance_of": "https://instagram.com/reel/X\nmore text",
                  "second_chance_channel": "instagram",
                  "second_chance_format": "INSTAGRAM_REEL",
                  "assignee_user_id": 7}
    r = cw.resolve_submission(
        inputs_bad, options=OPTIONS, members_by_id=MEMBERS, members_by_email={},
        drive_meta={}, monthly_parent=None, monthly_label="August | 2026")
    assert any("canonical post id" in e for e in r["errors"]), r["errors"]


def test_non_sc_submission_keeps_the_suggested_name_fallback():
    r = cw.resolve_submission(
        {"task_name": "", "platform_id": "opt-ig"},
        options=OPTIONS, members_by_id={}, members_by_email={},
        drive_meta={"name": "What the video is about", "file_id": "f1", "kind": "file"},
        monthly_parent=None, monthly_label="August | 2026", stage="preview")
    assert r["task_name"], "the Drive-suggested name fallback must survive for ordinary tickets"


# --------------------------------------------------- 2. payload byte-stability
def test_create_payload_bytes():
    r = _resolve("You're the niche — own the room")
    assert r["ready"], r["errors"]
    body = cw.build_create_payload(r, None, second_chance_field_id=FIELD)
    expected = {
        "name": "You're the niche — own the room",
        "status": r["status"],
        "custom_fields": [
            {"id": "96205876-5a6c-a7cf-f00d-796c25410335", "value": "opt-ig"},
            {"id": FIELD, "value": "instagram:igmed:17999999999999011"},
        ],
        "markdown_content": ("Second chance (2nd) of: https://www.instagram.com/reel/X1/\n\n"
                             "**Original run:** 42,113 views of 1,000,000 target (4.21%)"),
        "assignees": [7],
        "start_date": r["start_due"]["ms"],
        "due_date": r["start_due"]["ms"],
    }
    assert r["start_due"]["iso"] == "2026-08-10", r["start_due"]
    assert json.dumps(body, sort_keys=True) == json.dumps(expected, sort_keys=True), body
    assert "parent" not in body            # standalone placement, never a subtask

    # CROSS-PLATFORM ROW (team case 2026-08-10): same IG-origin draft
    # retargeted to TikTok — byte-identical payload except the Platform field
    # carries the TARGET option; the Second Chance Of field still carries the
    # IG ORIGIN post id, and the resolution files it in the TikTok list.
    rx = _resolve("You're the niche — own the room", platform_id="opt-tt")
    assert rx["ready"], rx["errors"]
    assert rx["second_chance"]["list_name"] == "TikTok", rx["second_chance"]
    bodyx = cw.build_create_payload(rx, None, second_chance_field_id=FIELD)
    expectedx = {**expected,
                 "custom_fields": [
                     {"id": "96205876-5a6c-a7cf-f00d-796c25410335", "value": "opt-tt"},
                     {"id": FIELD, "value": "instagram:igmed:17999999999999011"},
                 ]}
    assert json.dumps(bodyx, sort_keys=True) == json.dumps(expectedx, sort_keys=True), bodyx
    assert "parent" not in bodyx

    # SELECTED-TILE ORIGIN ROW (trap 2, 2026-08-11): the draft button now
    # drafts the cut ON SCREEN — so the payload contract is that whatever
    # origin the UI handed over travels UNTOUCHED and TOGETHER: the field
    # value and the description are byte-for-byte the inputs, so the server
    # can never make them disagree; agreement is decided (and displayed) at
    # the button, pinned statically in test_draft_surface_pins.py.
    tile_desc = ("Second chance (4th) of: https://www.tiktok.com/@x/video/7650000000000000001\n\n"
                 "**Original run:** 5,478 views of 100,000 trial bar (5.48%)")
    rt = cw.resolve_submission(
        {"task_name": "Mid-chain cut, new hook", "platform_id": "opt-ig",
         "description": tile_desc, "assignee_user_id": 7, "start_due": "2026-08-10",
         "second_chance_of": "tiktok:tktvid:7650000000000000001",
         "second_chance_channel": "tiktok",
         "second_chance_format": "TIKTOK_VIDEO"},
        options=OPTIONS, members_by_id=MEMBERS, members_by_email={},
        drive_meta={}, monthly_parent=None, monthly_label="August | 2026",
        stage="create")
    assert rt["ready"], rt["errors"]
    bodyt = cw.build_create_payload(rt, None, second_chance_field_id=FIELD)
    assert bodyt["markdown_content"] == tile_desc
    assert {"id": FIELD, "value": "tiktok:tktvid:7650000000000000001"} in bodyt["custom_fields"]
    assert rt["second_chance"]["list_name"] == "Instagram"  # target, not origin


# --------------------------------------------------- 3+4. parsing & detection
def _task(title, desc="", field_value=None):
    t = {"name": title, "description": desc, "custom_fields": []}
    if field_value is not None:
        t["custom_fields"].append({"id": FIELD, "type": "short_text",
                                   "value": field_value})
    return t


def test_field_wins_and_whitespace_is_absent():
    raw, origin = clickup.sc_provenance(
        _task("Any title", field_value="instagram:igmed:1"), "Any title", "")
    assert (raw, origin) == ("instagram:igmed:1", "field")
    raw, origin = clickup.sc_provenance(
        _task("Plain title", field_value="   "), "Plain title", "")
    assert (raw, origin) == (None, None)
    # field presence outranks a title hit — one provenance, not two
    raw, origin = clickup.sc_provenance(
        _task("SECOND CHANCE cut", field_value="x:1"), "SECOND CHANCE cut", "")
    assert origin == "field"


def test_detection_matches_every_census_variant():
    variants = [
        "[SECOND CHANCE] FV Request [IG Carousel] If you are 40",
        "[IG Reel] SECOND CHANCE ReEDIT _ What's stopping you",
        "[FB BSU] Too many people burn out... (2nd chance) | May - 2026",
        "[YTS] [2ND CHANCE] the talking gig is up",
        "[2nd Chance; IG Carousel] LEAD WITH OPTIMISM",
        "2ND CHANCE | FV Request [IG Reel] If you're an entrepreneur",
        "[IG Reel] V3 2nd CHANCE ReEDIT _ What's stopping you",
        "[FB Reel] Real life is going to explode (3rd chance)",
        "a re-edit of the keynote opener",
    ]
    for t in variants:
        _, origin = clickup.sc_provenance(_task(t), t, "")
        assert origin == "detected", f"missed: {t!r}"
    # hyphenated compounds detect too (review #4)
    for t in ("the second-chance cut", "a 2nd-chance run"):
        _, origin = clickup.sc_provenance(_task(t), t, "")
        assert origin == "detected", f"missed: {t!r}"
    # ...chance markers in the DESCRIPTION detect with a clean title
    _, origin = clickup.sc_provenance(
        _task("Fresh hook, free title", desc="this is the second chance for that reel"),
        "Fresh hook, free title", "this is the second chance for that reel")
    assert origin == "detected"
    # ...but "re-edit" is a TITLE-ONLY token (review #3): in a description it
    # is an editing instruction, not a chance marker
    _, origin = clickup.sc_provenance(
        _task("Clean title", desc="please re-edit the intro and tighten the cut"),
        "Clean title", "please re-edit the intro and tighten the cut")
    assert origin is None, "description re-edit must not flag"
    _, origin = clickup.sc_provenance(
        _task("pre-edit the captions"), "pre-edit the captions", "")
    assert origin is None, "'pre-edit' must not substring-match re-edit"


def test_detection_negative_set_stays_clean():
    negatives = [
        "[YTS] I think the credit card has a chance to go down | backseat Q&A 1",
        "[Larry Clip] Podcast 03 - Truth Gives People A Chance",
        "[POD] Unpopular Opinion Repost - February | 2026",
        "[POD + Top Spotify Episode Repost 9 + February | 2026 ]",
        "[IG Reel] Feeling stuck? watch this. | May - 2026",
        "chance encounters are everything",
        "",
    ]
    for t in negatives:
        _, origin = clickup.sc_provenance(_task(t), t, "")
        assert origin is None, f"false positive: {t!r}"


# --------------------------------------------------- 5. DB states & latching
def _fresh_conn():
    path = Path(os.environ["ATTRIBUTION_DB_PATH"])
    for suffix in ("", "-wal", "-shm"):
        pth = Path(str(path) + suffix)
        if pth.exists():
            pth.unlink()
    db.init_db()
    return db.get_connection()


def _content(cid, task_id, raw, origin):
    return {"content_id": cid, "title": "t", "sub_type": None,
            "permalink_missing": 1, "drive_link_source": None,
            "parent_event": None, "clickup_status": "standby",
            "pipeline": "main", "origin": "clickup", "created_by": None,
            "source_drive_file_id": None, "source_drive_url": None,
            "clickup_task_id": task_id, "clickup_url": None,
            "went_live_at": None, "created_at": "2026-08-09T00:00:00Z",
            "sc_of_raw": raw, "sc_origin": origin,
            "sc_src_task": task_id if origin else None}


def test_resolution_states_and_relinking():
    conn = _fresh_conn()
    c = conn.cursor()
    # via-Pulse ticket whose post does not exist yet + a malformed one
    clickup._upsert_content(conn, _content("clickup:t1", "t1", "instagram:igmed:99", "field"))
    clickup._upsert_content(conn, _content("clickup:t2", "t2", "definitely-not-a-post-id", "field"))
    counts = clickup.resolve_sc_links(conn)
    rows = {r[0]: (r[1], r[2]) for r in c.execute(
        "SELECT clickup_task_id, sc_of_post_id, sc_origin FROM content")}
    assert rows["t1"] == (None, "field"), "unlinked-provenance: raw kept, post_id NULL"
    assert rows["t2"] == (None, "field"), "malformed value is the SAME honest state"
    assert counts["field"] == (2, 2)
    # the post arrives on a later sync -> t1 links; t2 stays honestly unlinked
    c.execute("INSERT INTO content(content_id, origin) VALUES('sprout:x','sprout')")
    c.execute("INSERT INTO posts(post_id, content_id, platform, published_at) "
              "VALUES('instagram:igmed:99','sprout:x','instagram','2026-08-01T00:00:00Z')")
    counts = clickup.resolve_sc_links(conn)
    rows = {r[0]: r[1] for r in c.execute("SELECT clickup_task_id, sc_of_post_id FROM content "
                                          "WHERE sc_origin IS NOT NULL")}
    assert rows["t1"] == "instagram:igmed:99"
    assert rows["t2"] is None
    assert counts["field"] == (2, 1)
    # the post disappears -> the link honestly reverts
    c.execute("DELETE FROM posts")
    clickup.resolve_sc_links(conn)
    assert c.execute("SELECT sc_of_post_id FROM content WHERE clickup_task_id='t1'"
                     ).fetchone()[0] is None
    conn.commit(); conn.close()


def test_field_latches_but_detected_follows_the_sync():
    conn = _fresh_conn()
    c = conn.cursor()
    # 'field' latches across a sibling upsert with no provenance (shared row)
    clickup._upsert_content(conn, _content("row1", "tA", "instagram:igmed:7", "field"))
    clickup._upsert_content(conn, _content("row1", "tA2", None, None))
    raw, origin = c.execute("SELECT sc_of_raw, sc_origin FROM content "
                            "WHERE content_id='row1'").fetchone()
    assert (raw, origin) == ("instagram:igmed:7", "field"), \
        "a sibling ticket must never clear field provenance"
    # 'detected' clears when the marker goes away (renamed false positive)
    clickup._upsert_content(conn, _content("row2", "tB", None, "detected"))
    clickup._upsert_content(conn, _content("row2", "tB", None, None))
    raw, origin = c.execute("SELECT sc_of_raw, sc_origin FROM content "
                            "WHERE content_id='row2'").fetchone()
    assert (raw, origin) == (None, None), "a renamed candidate must self-heal"
    # ...and a detected hit refreshes on the current sync
    clickup._upsert_content(conn, _content("row2", "tB", None, "detected"))
    assert c.execute("SELECT sc_origin FROM content WHERE content_id='row2'"
                     ).fetchone()[0] == "detected"
    # review #2: a provenance-less SIBLING (different ticket, shared row) must
    # NOT clear a detected candidate — only the same ticket self-heals it
    clickup._upsert_content(conn, _content("row2", "tOTHER", None, None))
    assert c.execute("SELECT sc_origin FROM content WHERE content_id='row2'"
                     ).fetchone()[0] == "detected", \
        "a sibling upsert cleared the candidate (pagination-order flicker)"
    clickup._upsert_content(conn, _content("row2", "tB", None, None))
    assert c.execute("SELECT sc_origin FROM content WHERE content_id='row2'"
                     ).fetchone()[0] is None, "same-ticket self-heal broke"
    conn.commit(); conn.close()


def main() -> int:
    tests = [
        test_sc_draft_requires_an_explicit_name,
        test_sc_draft_rejects_a_chance_marker_in_the_name,
        test_sc_draft_keeps_the_typed_name_byte_for_byte,
        test_sc_draft_never_gets_a_suggested_name,
        test_sc_field_value_shape_guard,
        test_non_sc_submission_keeps_the_suggested_name_fallback,
        test_create_payload_bytes,
        test_field_wins_and_whitespace_is_absent,
        test_detection_matches_every_census_variant,
        test_detection_negative_set_stays_clean,
        test_resolution_states_and_relinking,
        test_field_latches_but_detected_follows_the_sync,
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
    print("ALL PASSED" if not failed else f"{failed} TEST(S) FAILED")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())

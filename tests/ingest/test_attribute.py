"""Synthetic-fixture verification for ingest/attribute.py.

No network, no pytest. Run directly:
    ./.venv/bin/python tests/ingest/test_attribute.py

Temp DB via ATTRIBUTION_DB_PATH (real attribution.db untouched). A fake ClickUp
client serves the platform list + empty task/comment lookups so the REAL scoping,
drive resolution, normalization, exclusion, and credit-writing run offline. Covers:
  1. agency assignee -> editor credit, person keyed by local-part, name+email stored
  2. agency + agency SAME local-part -> ONE unified person across both tickets
  3. ClickBot (id -1) and *.clickup.com assignees excluded
  4. external gmail assignee kept, keyed by full email
  5. empty assignees -> content row written, but no editor credit
  6. roles: assignee-only tasks populate `editor` only; the users-type "Designer"
     field adds a `designer` credit (attribution_method='designer'), absent/unset
     field -> byte-identical to before (prospective-only, no backfill)
  7. content-ref upsert does NOT clobber a richer clickup.py row
  8. dry-run writes nothing
"""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

# Set env BEFORE importing clickup/db (load_dotenv won't override pre-set vars).
_TMP = tempfile.mkdtemp(prefix="attribute_test_")
os.environ["ATTRIBUTION_DB_PATH"] = str(Path(_TMP) / "test_attribution.db")
os.environ["CLICKUP_API_TOKEN"] = "test-token"
os.environ["CLICKUP_WORKSPACE_ID"] = "9999"
os.environ["CLICKUP_PLATFORMS_FOLDER_ID"] = "8888"

from db import db  # noqa: E402
from ingest import attribute  # noqa: E402


# --------------------------------------------------------------------------- #
# Fixtures
# --------------------------------------------------------------------------- #
def user(uid, name, email):
    return {"id": uid, "username": name, "email": email}


CLICKBOT = user(-1, "ClickBot", "clickbot@clickup.com")


def task(tid, assignees, name="Ticket", locations=None):
    return {
        "id": tid,
        "name": name,
        "assignees": assignees,
        "locations": locations or [{"id": "L_IG", "name": "instagram"}],
        "custom_fields": [],
        "creator": CLICKBOT,
        "url": f"https://app.clickup.com/t/{tid}",
    }


def comment(author, *, drive_url=None, attachment=False, text="", date="1000"):
    """Build a ClickUp-shaped comment matching the real API (confirmed via recon):
    Drive links arrive as `link_mention` fragments + scheme-stripped comment_text;
    image drops arrive as `image` fragments."""
    frags = []
    if text:
        frags.append({"text": text, "attributes": {}})
    if drive_url:
        frags.append({"type": "link_mention", "link_mention": {"url": drive_url}, "text": ""})
    if attachment:
        frags.append({"type": "image", "text": ""})
    ctext = text + ((" " + drive_url.replace("https://", "")) if drive_url else "")
    return {"id": f"c{date}", "comment": frags, "comment_text": ctext,
            "user": author, "date": date}


class FakeClickUpClient:
    """Offline stand-in: one platform list + an optional task_id -> comments map for
    the asset-provider fallback path."""

    def __init__(self, comments_by_task=None):
        self._comments = comments_by_task or {}

    def list_lists(self, folder_id):
        return [{"id": "L_IG", "name": "instagram"}]

    def get_task(self, task_id):
        return {}

    def get_task_comments(self, task_id):
        return self._comments.get(task_id, [])


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #
def reset_db():
    path = Path(os.environ["ATTRIBUTION_DB_PATH"])
    if path.exists():
        path.unlink()
    db.init_db()


def rows(query, params=()):
    conn = db.get_connection()
    try:
        return [dict(r) for r in conn.execute(query, params).fetchall()]
    finally:
        conn.close()


def count(query, params=()):
    conn = db.get_connection()
    try:
        return conn.execute(query, params).fetchone()[0]
    finally:
        conn.close()


def run(tasks, dry_run=False, resolve_asset_fallback=False, comments=None):
    return attribute.run(
        client=FakeClickUpClient(comments), tasks=tasks, dry_run=dry_run,
        resolve_asset_fallback=resolve_asset_fallback,
    )


# --------------------------------------------------------------------------- #
# Scenarios
# --------------------------------------------------------------------------- #
def test_agency_editor_credit():
    reset_db()
    run([task("T1", [user(101, "Corey Knight", "corey.knight@agency.com")])])
    credits = rows("SELECT * FROM credits")
    assert len(credits) == 1 and credits[0]["role"] == "editor"
    assert credits[0]["person_id"] == "corey.knight"      # local-part key
    assert credits[0]["content_id"] == "clickup:T1"
    assert credits[0]["source"] == "clickup"
    person = rows("SELECT * FROM people WHERE person_id = 'corey.knight'")[0]
    assert person["display_name"] == "Corey Knight"
    assert person["drive_email"] == "corey.knight@agency.com"
    # content row exists as the credit's FK target
    assert count("SELECT COUNT(*) FROM content WHERE content_id = 'clickup:T1'") == 1
    print("  ok: agency assignee -> editor, local-part key, name+email stored")


def test_agency_agency_unify():
    reset_db()
    run([
        task("T1", [user(101, "Corey Knight", "corey.knight@agency.com")]),
        task("T2", [user(102, "Corey K", "corey.knight@agency.com")]),
    ])
    # ONE person across both domains
    people = rows("SELECT * FROM people WHERE person_id = 'corey.knight'")
    assert len(people) == 1, f"expected unified person, got {people}"
    assert count("SELECT COUNT(*) FROM people") == 1
    # credited on BOTH tickets' content rows
    creds = rows("SELECT content_id FROM credits WHERE person_id = 'corey.knight' ORDER BY content_id")
    assert [c["content_id"] for c in creds] == ["clickup:T1", "clickup:T2"]
    print("  ok: agency + agency same local-part unify to one person")


def test_clickbot_and_clickup_excluded():
    reset_db()
    run([
        task("T1", [CLICKBOT]),                                          # id -1
        task("T2", [user(5, "Bot Two", "automation@clickup.com")]),      # *.clickup.com
        task("T3", [user(6, "Sub Bot", "x@mail.clickup.com")]),          # subdomain bot
    ])
    assert count("SELECT COUNT(*) FROM credits") == 0, "no bot should be credited"
    assert count("SELECT COUNT(*) FROM people") == 0
    # content rows still created for the tickets
    assert count("SELECT COUNT(*) FROM content") == 3
    print("  ok: ClickBot (id -1) + any *.clickup.com excluded")


def test_id_minus_one_excluded_independently():
    # id == -1 must exclude on its OWN — even with a non-clickup.com email — so the
    # id guard is verified separately from the domain guard.
    reset_db()
    run([task("T1", [user(-1, "StrangeBot", "real@gmail.com")])])
    assert count("SELECT COUNT(*) FROM credits") == 0, "id -1 must exclude regardless of email domain"
    assert count("SELECT COUNT(*) FROM people") == 0
    print("  ok: id -1 excluded independently of the email domain")


def test_degenerate_email_rejected():
    # Leading-@ / bare-@ addresses must NOT become a phantom empty/`@` person.
    reset_db()
    run([
        task("T1", [user(300, "No Local", "@agency.com")]),  # empty local-part
        task("T2", [user(301, "Bare At", "@")]),              # no domain either
    ])
    assert count("SELECT COUNT(*) FROM credits") == 0, "degenerate emails must not be credited"
    assert count("SELECT COUNT(*) FROM people WHERE person_id = '' OR person_id = '@'") == 0
    print("  ok: degenerate '@domain' / '@' emails rejected (no phantom person)")


def test_external_gmail_kept_full_email():
    reset_db()
    run([task("T1", [user(200, "Freelancer", "vjfreelance@example.com")])])
    person = rows("SELECT * FROM people")
    assert len(person) == 1
    assert person[0]["person_id"] == "vjfreelance@example.com"   # full email for non-agency
    assert person[0]["drive_email"] == "vjfreelance@example.com"
    print("  ok: external gmail kept, keyed by full email")


def test_cross_email_same_name_merges():
    # The Julia Fenn case: same human assigned under a corporate email on one
    # ticket and a personal gmail on another. Per-email keying splits them; the
    # name bridge merges to ONE canonical person (corporate local-part wins).
    reset_db()
    run([
        task("T1", [user(700, "Julia Fenn", "julia.fenn@agency.com")]),
        task("T2", [user(701, "Julia Fenn", "jufreelance@example.com")]),
    ])
    assert count("SELECT COUNT(*) FROM people") == 1, "corp + personal email must merge to one"
    p = rows("SELECT person_id, display_name, drive_email FROM people")[0]
    assert p["person_id"] == "julia.fenn"                 # corporate local-part canonical
    assert p["drive_email"] == "julia.fenn@agency.com"  # prefer the corporate address
    creds = rows("SELECT content_id FROM credits WHERE person_id='julia.fenn' ORDER BY content_id")
    assert [c["content_id"] for c in creds] == ["clickup:T1", "clickup:T2"]
    print("  ok: same full name across corp+personal email merges to one person")


def test_self_heal_merges_existing_split():
    # A split already written by an EARLIER run (gmail-keyed) must self-heal when a
    # later sync sees the same human under their corporate email — credits re-point,
    # the duplicate person row is dropped.
    reset_db()
    conn = db.get_connection()
    conn.execute(
        "INSERT INTO people(person_id, display_name, drive_email, active, first_seen) "
        "VALUES('jufreelance@example.com','Julia Fenn','jufreelance@example.com',1,'t0')"
    )
    conn.execute("INSERT INTO content(content_id) VALUES('clickup:OLD')")
    conn.execute(
        "INSERT INTO credits(content_id, person_id, role, source) "
        "VALUES('clickup:OLD','jufreelance@example.com','editor','clickup')"
    )
    conn.commit()
    conn.close()

    run([task("T1", [user(700, "Julia Fenn", "julia.fenn@agency.com")])])

    people = rows("SELECT person_id FROM people")
    assert len(people) == 1 and people[0]["person_id"] == "julia.fenn", people
    assert count("SELECT COUNT(*) FROM credits WHERE person_id='jufreelance@example.com'") == 0
    healed = rows("SELECT DISTINCT content_id FROM credits WHERE person_id='julia.fenn' ORDER BY content_id")
    assert [c["content_id"] for c in healed] == ["clickup:OLD", "clickup:T1"], healed
    print("  ok: historical split self-heals onto the canonical corporate id")


def test_self_heal_is_idempotent():
    # Running the heal twice must not error or re-create the duplicate.
    reset_db()
    tasks = [
        task("T1", [user(700, "Julia Fenn", "julia.fenn@agency.com")]),
        task("T2", [user(701, "Julia Fenn", "jufreelance@example.com")]),
    ]
    run(tasks)
    run(tasks)  # second pass — should be a no-op for the merge
    assert count("SELECT COUNT(*) FROM people") == 1
    assert count("SELECT COUNT(DISTINCT content_id) FROM credits WHERE person_id='julia.fenn'") == 2
    print("  ok: merge + prune is idempotent across repeated runs")


def test_single_token_names_do_not_merge():
    # Two DIFFERENT freelancers who each go by a single token "Alex" are NOT the same
    # human — single-token names are too weak to bridge two emails, so they stay split.
    reset_db()
    run([
        task("T1", [user(800, "Alex", "alex.r@gmail.com")]),
        task("T2", [user(801, "Alex", "alex.k@outlook.com")]),
    ])
    assert count("SELECT COUNT(*) FROM people") == 2, "single-token names must not merge distinct emails"
    print("  ok: single-token display names never bridge two different emails")


def test_occasional_editor_not_excluded():
    # No human exclude-list: a dev who edits only occasionally is still a real editor.
    reset_db()
    run([task("T1", [user(900, "rafael hart", "rafael.hart@agency.com")])])
    assert count("SELECT COUNT(*) FROM credits WHERE role='editor'") == 1
    p = rows("SELECT person_id FROM people")
    assert len(p) == 1 and p[0]["person_id"] == "rafael.hart"
    print("  ok: occasional editors are kept — only bots are excluded")


def test_empty_assignees_no_credit_but_content():
    reset_db()
    run([task("T1", [])])
    assert count("SELECT COUNT(*) FROM credits") == 0
    assert count("SELECT COUNT(*) FROM content WHERE content_id = 'clickup:T1'") == 1
    print("  ok: empty assignees -> content row, no editor credit")


def test_only_editor_role():
    # No Designer field on the task -> assignee-derived editor is the ONLY credit
    # (the designer extractor yields [] on absent fields — byte-identical to before).
    reset_db()
    run([task("T1", [user(101, "Corey Knight", "corey.knight@agency.com")])])
    roles = {r["role"] for r in rows("SELECT DISTINCT role FROM credits")}
    assert roles == {"editor"}, f"only editor should be active, got {roles}"
    print("  ok: without a Designer field only the editor role is populated")


def designer_task(tid, assignees, designers, field_name="Designer"):
    """A task carrying the users-type Designer custom field (REST payload shape). A
    same-named NON-users field rides along as a red herring — users_field must skip it."""
    t = task(tid, assignees)
    t["custom_fields"] = [
        {"id": "cf-text", "type": "short_text", "name": "Designer", "value": "red herring"},
        {"id": "cf-designer", "type": "users", "name": field_name, "value": designers},
    ]
    return t


def test_designer_field_credit_method_and_editor_untouched():
    reset_db()
    run([designer_task("T1", [user(101, "Bram Ford", "bram.ford@agency.com")],
                       [user(202, "Nell Tate", "nell.tate@agency.com")])])
    crs = rows("SELECT person_id, role, attribution_method FROM credits ORDER BY role")
    assert {(c["role"], c["person_id"], c["attribution_method"]) for c in crs} == {
        ("editor", "bram.ford", "assignee"),
        ("designer", "nell.tate", "designer"),
    }, crs
    # name matching is case-insensitive; the same-named short_text field never matches
    from ingest import clickup as cu  # noqa: PLC0415
    t2 = designer_task("T2", [], [user(202, "Nell Tate", "nell.tate@agency.com")],
                       field_name="DESIGNER")
    assert [u["id"] for u in cu.users_field(t2, cu.FIELD_DESIGNER, name="Designer")] == [202]
    print("  ok: Designer field -> designer credit (method=designer); editor credit untouched")


def test_designer_unset_field_is_noop():
    reset_db()
    t = task("T1", [user(101, "Corey Knight", "corey.knight@agency.com")])
    t["custom_fields"] = [{"id": "cf-designer", "type": "users", "name": "Designer", "value": []}]
    run([t])
    roles = {r["role"] for r in rows("SELECT DISTINCT role FROM credits")}
    assert roles == {"editor"}, f"unset Designer field must be a no-op: {roles}"
    print("  ok: a present-but-unset Designer field is byte-identical to no field")


def test_designer_suppressed_and_designer_only_keeps_fallback():
    # A suppressed person set as Designer is never credited; and a designer-ONLY ticket
    # (no assignee) must NOT delete a prior asset-provider fallback editor (the supersede
    # is gated on the plan carrying a REAL editor credit).
    reset_db()
    conn = db.get_connection()
    conn.execute("INSERT INTO people(person_id, display_name) VALUES('old.fallback','Old Fallback')")
    conn.execute("INSERT INTO content(content_id, title, pipeline, origin) "
                 "VALUES('clickup:T1','t','main','clickup')")
    conn.execute("INSERT INTO credits(content_id, person_id, role, source, attribution_method) "
                 "VALUES('clickup:T1','old.fallback','editor','clickup','asset_provider_fallback')")
    conn.commit()
    conn.close()
    run([designer_task("T1", [], [user(303, "Bryn Lake", "bryn.lake@agency.com"),
                                  user(202, "Nell Tate", "nell.tate@agency.com")])])
    crs = rows("SELECT person_id, role, attribution_method FROM credits ORDER BY person_id")
    assert {(c["role"], c["person_id"]) for c in crs} == {
        ("editor", "old.fallback"),          # fallback editor SURVIVES a designer-only plan
        ("designer", "nell.tate"),
    }, crs
    assert not any(c["person_id"] == "bryn.lake" for c in crs), "suppressed designer skipped"
    print("  ok: suppressed designer skipped; designer-only ticket keeps the fallback editor")


def test_content_ref_does_not_clobber_clickup_row():
    reset_db()
    # Simulate clickup.py having written a richer content row first.
    conn = db.get_connection()
    conn.execute(
        """INSERT INTO content (content_id, title, pipeline, origin, source_drive_url, permalink_missing)
           VALUES ('clickup:T1', 'Real Ticket Title', 'main', 'clickup', 'https://drive.google.com/folders/abc', 0)"""
    )
    conn.commit()
    conn.close()

    run([task("T1", [user(101, "Corey Knight", "corey.knight@agency.com")], name="Different Name")])
    c = rows("SELECT * FROM content WHERE content_id = 'clickup:T1'")[0]
    assert c["title"] == "Real Ticket Title", "must not clobber clickup.py title"
    assert c["source_drive_url"] == "https://drive.google.com/folders/abc"
    assert c["permalink_missing"] == 0, "must not flip clickup.py's permalink_missing"
    assert count("SELECT COUNT(*) FROM credits WHERE content_id = 'clickup:T1'") == 1
    print("  ok: content-ref upsert preserves clickup.py's richer row + adds credit")


def test_negative_id_assignee_excluded():
    # Bot exclusion is general: ANY negative-id automation user (not just ClickBot -1).
    reset_db()
    run([task("T1", [user(-29304380, "Weekend Tickets Aggregator Agent", "agg@agency.com")])])
    assert count("SELECT COUNT(*) FROM credits") == 0, "negative-id automation user is not an editor"
    print("  ok: negative-id automation assignee excluded (not just -1)")


def test_fallback_drive_comment_one_person():
    reset_db()
    bram = user(501, "Bram Ford", "bram.ford@agency.com")
    comments = {"T1": [comment(bram, text="Final asset: ",
                               drive_url="https://drive.google.com/drive/folders/abc")]}
    run([task("T1", [])], resolve_asset_fallback=True, comments=comments)
    creds = rows("SELECT person_id, role, attribution_method FROM credits")
    assert len(creds) == 1 and creds[0]["person_id"] == "bram.ford"
    assert creds[0]["role"] == "editor"
    assert creds[0]["attribution_method"] == "asset_provider_fallback"
    print("  ok: empty-assignee + Drive comment -> fallback editor (low-confidence flag)")


def test_fallback_image_attachment_no_drive():
    # The Bárbara/Facebook case: an image attachment, no Drive link at all.
    reset_db()
    bella = user(502, "Bárbara Kent", "bella.kent@agency.com")
    comments = {"T1": [comment(bella, text="here you go", attachment=True)]}
    run([task("T1", [])], resolve_asset_fallback=True, comments=comments)
    creds = rows("SELECT person_id, attribution_method FROM credits")
    assert len(creds) == 1 and creds[0]["person_id"] == "bella.kent"
    assert creds[0]["attribution_method"] == "asset_provider_fallback"
    print("  ok: empty-assignee + image attachment (no Drive) -> fallback editor")


def test_fallback_only_bots_abstains():
    reset_db()
    agg = user(-29304380, "Weekend Tickets Aggregator Agent", "agg@example.com")
    comments = {"T1": [
        comment(CLICKBOT, text="@assignees please drop the international version"),
        comment(agg, text="auto", drive_url="https://drive.google.com/drive/folders/x"),
    ]}
    run([task("T1", [])], resolve_asset_fallback=True, comments=comments)
    assert count("SELECT COUNT(*) FROM credits") == 0, "bots must never be asset providers"
    print("  ok: only bot/aggregator asset comments -> abstain")


def test_fallback_text_only_abstains():
    # Pure-text comments (no Drive link, no attachment) -> abstain (correctly skips
    # text posts and source-event/container tickets).
    reset_db()
    person = user(540, "Real Person", "real.person@agency.com")
    comments = {"T1": [comment(person, text="looks great, ship it")]}
    run([task("T1", [])], resolve_asset_fallback=True, comments=comments)
    assert count("SELECT COUNT(*) FROM credits") == 0
    print("  ok: no asset drop (text-only) -> abstain")


def test_fallback_multiple_droppers_most_recent_wins():
    reset_db()
    a = user(601, "Anna Smith", "anna.smith@agency.com")
    b = user(602, "Bob Jones", "bob.jones@agency.com")
    comments = {"T1": [
        comment(a, text="v1", drive_url="https://drive.google.com/file/d/aaa/view", date="1000"),
        comment(b, text="final", drive_url="https://drive.google.com/file/d/bbb/view", date="2000"),
    ]}
    run([task("T1", [])], resolve_asset_fallback=True, comments=comments)
    creds = rows("SELECT person_id FROM credits")
    assert len(creds) == 1 and creds[0]["person_id"] == "bob.jones", creds  # date 2000 wins
    print("  ok: multiple asset droppers -> most-recent asset wins")


def test_fallback_skipped_when_assignee_present():
    reset_db()
    assignee = user(701, "Corey Knight", "corey.knight@agency.com")
    dropper = user(702, "Someone Else", "someone.else@agency.com")
    comments = {"T1": [comment(dropper, drive_url="https://drive.google.com/file/d/z/view")]}
    run([task("T1", [assignee])], resolve_asset_fallback=True, comments=comments)
    creds = rows("SELECT person_id, attribution_method FROM credits")
    assert len(creds) == 1 and creds[0]["person_id"] == "corey.knight"  # assignee, not dropper
    assert creds[0]["attribution_method"] == "assignee"
    print("  ok: assignee present -> fallback never runs, method stays 'assignee'")


def test_fallback_off_by_default():
    reset_db()
    dropper = user(1001, "Eve Adams", "eve.adams@agency.com")
    comments = {"T1": [comment(dropper, drive_url="https://drive.google.com/file/d/s/view")]}
    run([task("T1", [])], comments=comments)  # flag default False
    assert count("SELECT COUNT(*) FROM credits") == 0, "fallback must be OFF by default"
    assert count("SELECT COUNT(*) FROM content WHERE content_id='clickup:T1'") == 1  # content row still made
    print("  ok: fallback is opt-in — OFF by default, empty-assignee stays unattributed")


def test_fallback_merges_with_assignee_identity():
    # Same human: ASSIGNEE on T1 (agency), asset DROPPER on empty-assignee T2 (agency).
    reset_db()
    bram_assignee = user(801, "Bram Ford", "bram.ford@agency.com")
    bram_dropper = user(801, "Bram Ford", "bram.ford@agency.com")
    comments = {"T2": [comment(bram_dropper, drive_url="https://drive.google.com/file/d/q/view")]}
    run([task("T1", [bram_assignee]), task("T2", [])],
        resolve_asset_fallback=True, comments=comments)
    assert count("SELECT COUNT(*) FROM people") == 1, "fallback-Bram must merge with assignee-Bram"
    methods = {r["content_id"]: r["attribution_method"]
               for r in rows("SELECT content_id, attribution_method FROM credits WHERE person_id='bram.ford'")}
    assert methods == {"clickup:T1": "assignee", "clickup:T2": "asset_provider_fallback"}, methods
    print("  ok: fallback person collapses to the same canonical as the assignee")


def test_fallback_idempotent_and_assignee_supersedes():
    reset_db()
    dropper = user(901, "Dana Lee", "dana.lee@agency.com")
    comments = {"T1": [comment(dropper, drive_url="https://drive.google.com/file/d/r/view")]}
    run([task("T1", [])], resolve_asset_fallback=True, comments=comments)
    run([task("T1", [])], resolve_asset_fallback=True, comments=comments)  # idempotent re-run
    assert count("SELECT COUNT(*) FROM credits") == 1, "fallback must not double-count on re-run"
    assert rows("SELECT attribution_method FROM credits")[0]["attribution_method"] == "asset_provider_fallback"
    # A real assignee now appears -> supersedes the fallback for that content.
    assignee = user(902, "Real Editor", "real.editor@agency.com")
    run([task("T1", [assignee])], resolve_asset_fallback=True, comments=comments)
    creds = rows("SELECT person_id, attribution_method FROM credits")
    assert len(creds) == 1, f"assignee must supersede the fallback, got {creds}"
    assert creds[0]["person_id"] == "real.editor" and creds[0]["attribution_method"] == "assignee"
    print("  ok: fallback idempotent; a later assignee supersedes it")


def test_dry_run_writes_nothing():
    reset_db()
    run([task("T1", [user(101, "Corey Knight", "corey.knight@agency.com")])], dry_run=True)
    assert count("SELECT COUNT(*) FROM credits") == 0
    assert count("SELECT COUNT(*) FROM people") == 0
    assert count("SELECT COUNT(*) FROM content") == 0
    print("  ok: dry-run wrote nothing")


def test_suppressed_editor_never_credited():
    # A SUPPRESSED_EDITORS assignee (Bryn) is never created or credited — his content resolves to
    # unattributed — while a normal assignee on another ticket is credited untouched.
    reset_db()
    assert "bryn.lake" in attribute.SUPPRESSED_EDITORS, "test presumes Bryn is suppressed"
    run([
        task("T1", [user(101, "Corey Knight", "corey.knight@agency.com")]),
        task("T2", [user(999, "Bryn Lake", "bryn.lake@agency.com")]),
    ])
    assert count("SELECT COUNT(*) FROM people WHERE person_id='bryn.lake'") == 0, "Bryn never created"
    assert count("SELECT COUNT(*) FROM credits WHERE person_id='bryn.lake'") == 0, "Bryn never credited"
    assert count("SELECT COUNT(*) FROM credits WHERE content_id='clickup:T2'") == 0, "his content -> unattributed"
    assert count("SELECT COUNT(*) FROM credits WHERE person_id='corey.knight'") == 1, "others unaffected"
    print("  ok: a suppressed editor (Bryn) is never credited; his content is unattributed; others unaffected")


def test_purge_suppressed_removes_existing_no_orphans_idempotent():
    # purge_suppressed sweeps a pre-existing suppressed person (as if a prior run created him) —
    # credits then people row — leaving zero orphans, other editors intact, and it's idempotent.
    reset_db()
    conn = db.get_connection()
    try:
        conn.execute("INSERT INTO people (person_id, display_name, drive_email, active, first_seen) "
                     "VALUES ('bryn.lake','Bryn Lake','bryn.lake@agency.com',1,'t')")
        conn.execute("INSERT INTO people (person_id, display_name, active, first_seen) "
                     "VALUES ('real.editor','Real Editor',1,'t')")
        for cid in ("clickup:B1", "clickup:B2", "clickup:R1"):
            conn.execute("INSERT INTO content (content_id, title, pipeline, origin) VALUES (?, 't','main','clickup')", (cid,))
        conn.execute("INSERT INTO credits (content_id, person_id, role, source, attribution_method) "
                     "VALUES ('clickup:B1','bryn.lake','editor','clickup','assignee')")
        conn.execute("INSERT INTO credits (content_id, person_id, role, source, attribution_method) "
                     "VALUES ('clickup:B2','bryn.lake','editor','clickup','assignee')")
        conn.execute("INSERT INTO credits (content_id, person_id, role, source, attribution_method) "
                     "VALUES ('clickup:R1','real.editor','editor','clickup','assignee')")
        conn.commit()
        cd, pd = attribute.purge_suppressed(conn)
        conn.commit()
        assert (cd, pd) == (2, 1), f"expected 2 credits + 1 person purged, got {(cd, pd)}"
    finally:
        conn.close()
    assert count("SELECT COUNT(*) FROM people WHERE person_id='bryn.lake'") == 0
    assert count("SELECT COUNT(*) FROM credits WHERE person_id='bryn.lake'") == 0
    assert count("SELECT COUNT(*) FROM credits WHERE person_id='real.editor'") == 1, "other editor's credit intact"
    assert count("SELECT COUNT(*) FROM people WHERE person_id='real.editor'") == 1, "other editor's person intact"
    orphans = count("SELECT COUNT(*) FROM credits c LEFT JOIN people p ON p.person_id=c.person_id "
                    "WHERE p.person_id IS NULL")
    assert orphans == 0, f"no credit may reference a missing person: {orphans}"
    conn = db.get_connection()
    try:
        assert attribute.purge_suppressed(conn) == (0, 0), "idempotent: a second purge removes nothing"
        conn.commit()
    finally:
        conn.close()
    print("  ok: purge_suppressed removes Bryn (person+credits), zero orphans, others intact, idempotent")


def test_purge_and_prune_clear_publer_seat_mappings():
    """A publer_seats row's FK to people would BLOCK the person delete in
    purge_suppressed / prune_merged (both use foreign_keys=ON). purge must UNMAP
    the seat (person_id -> NULL, seat row kept so its posts surface); prune must
    RE-POINT it to the canonical id."""
    reset_db()
    conn = db.get_connection()
    try:
        assert "bryn.lake" in attribute.SUPPRESSED_EDITORS
        conn.execute("INSERT INTO people (person_id, display_name, active, first_seen) "
                     "VALUES ('bryn.lake','Bryn',1,'t')")
        conn.execute("INSERT INTO publer_seats (user_id, email, name, person_id, updated_at) "
                     "VALUES ('seat-bryn','b@agency.com','Bryn','bryn.lake','t')")
        conn.commit()
        # purge must not raise on the FK, and must unmap (not delete) the seat
        attribute.purge_suppressed(conn)
        conn.commit()
        row = conn.execute("SELECT person_id FROM publer_seats WHERE user_id='seat-bryn'").fetchone()
        assert row is not None and row["person_id"] is None, dict(row) if row else None
        assert count("SELECT COUNT(*) FROM people WHERE person_id='bryn.lake'") == 0

        # prune_merged re-points a seat from a variant id to its canonical id
        conn.execute("INSERT INTO people (person_id, display_name, active, first_seen) "
                     "VALUES ('jane.v','Jane',1,'t')")
        conn.execute("INSERT INTO people (person_id, display_name, active, first_seen) "
                     "VALUES ('jane.canon','Jane',1,'t')")
        conn.execute("UPDATE publer_seats SET person_id='jane.v' WHERE user_id='seat-bryn'")
        conn.commit()
        attribute.prune_merged(conn, {"jane.v": "jane.canon"})
        conn.commit()
        row = conn.execute("SELECT person_id FROM publer_seats WHERE user_id='seat-bryn'").fetchone()
        assert row["person_id"] == "jane.canon", dict(row)
        assert count("SELECT COUNT(*) FROM people WHERE person_id='jane.v'") == 0
    finally:
        conn.close()
    print("  ok: purge unmaps a suppressed person's Publer seat; prune re-points it (FK never blocks)")


def test_writethrough_mirror_skips_suppressed():
    # The web Submit form's write-through mirror (web/writethrough._mirror_credits) is a SEPARATE
    # writer of people/credits — it must ALSO skip a suppressed editor, or a web ticket with Bryn
    # assigned would re-create him between ingest purges. Covers BOTH the assignee + Ideator paths.
    from web import writethrough  # noqa: PLC0415
    reset_db()
    ok = writethrough.record_created_ticket(
        "WT1", "http://cu/WT1", "Ticket", "in progress", None,
        assignee={"id": 999, "username": "Bryn Lake", "email": "bryn.lake@agency.com"},
        ideator={"id": 5, "username": "Ida Ideator", "email": "ida.ideator@agency.com"})
    assert ok, "mirror should succeed"
    assert count("SELECT COUNT(*) FROM people WHERE person_id='bryn.lake'") == 0, "suppressed assignee not mirrored"
    assert count("SELECT COUNT(*) FROM credits WHERE person_id='bryn.lake'") == 0
    assert count("SELECT COUNT(*) FROM people WHERE person_id='ida.ideator'") == 1, "a normal Ideator IS mirrored"

    writethrough.record_created_ticket(
        "WT2", "http://cu/WT2", "Ticket2", "in progress", None,
        assignee={"id": 6, "username": "Ed Editor", "email": "ed.editor@agency.com"},
        ideator={"id": 999, "username": "Bryn Lake", "email": "bryn.lake@agency.com"})
    assert count("SELECT COUNT(*) FROM people WHERE person_id='bryn.lake'") == 0, "suppressed Ideator not mirrored"
    assert count("SELECT COUNT(*) FROM people WHERE person_id='ed.editor'") == 1, "a normal assignee IS mirrored"
    print("  ok: write-through mirror skips a suppressed assignee AND Ideator; normal members mirrored")


def test_identity_alias_merges_larryalt_into_larry():
    # LarryAlt (minilab@founderprime.com — a ClickUp assignee record) IS the automation; fold it
    # into the automated 'larry'. The redirect keeps larry's OWN identity + is_automated; LarryAlt's
    # assignee credits re-point to larry, its person row is deleted, no other editor is touched.
    reset_db()
    conn = db.get_connection()
    try:
        conn.execute("INSERT INTO people (person_id, display_name, active, first_seen, is_automated) "
                     "VALUES ('larry','Larry',1,'t',1)")
        conn.execute("INSERT INTO people (person_id, display_name, drive_email, active, first_seen) "
                     "VALUES ('minilab@founderprime.com','LarryAlt','minilab@founderprime.com',1,'t')")
        conn.execute("INSERT INTO people (person_id, display_name, active, first_seen) VALUES ('real.editor','Real Editor',1,'t')")
        for cid in ("c_rule1", "c_rule2", "c_lv1", "c_lv2", "c_lv3", "c_real1"):
            conn.execute("INSERT INTO content (content_id, title, pipeline, origin) VALUES (?, 't','main','clickup')", (cid,))
        for cid in ("c_rule1", "c_rule2"):
            conn.execute("INSERT INTO credits (content_id, person_id, role, source, attribution_method) "
                         "VALUES (?, 'larry','editor','automated','automated_rule')", (cid,))
        for cid in ("c_lv1", "c_lv2", "c_lv3"):
            conn.execute("INSERT INTO credits (content_id, person_id, role, source, attribution_method) "
                         "VALUES (?, 'minilab@founderprime.com','editor','clickup','assignee')", (cid,))
        conn.execute("INSERT INTO credits (content_id, person_id, role, source, attribution_method) "
                     "VALUES ('c_real1','real.editor','editor','clickup','assignee')")
        conn.commit()
        removed = attribute.apply_identity_aliases(conn)
        conn.commit()
        assert removed == 1, f"exactly the LarryAlt person row merged, got {removed}"
    finally:
        conn.close()
    lr = rows("SELECT display_name, is_automated FROM people WHERE person_id='larry'")
    assert len(lr) == 1 and lr[0]["display_name"] == "Larry" and lr[0]["is_automated"] == 1, lr
    assert count("SELECT COUNT(*) FROM people WHERE person_id='minilab@founderprime.com'") == 0, "LarryAlt gone"
    assert count("SELECT COUNT(*) FROM credits WHERE person_id='larry'") == 5, "3 LarryAlt assignee credits folded in"
    assert count("SELECT COUNT(*) FROM credits WHERE person_id='larry' AND attribution_method='automated_rule'") == 2, "rule credits unchanged"
    assert count("SELECT COUNT(*) FROM credits WHERE person_id='real.editor'") == 1, "other editor untouched"
    assert count("SELECT COUNT(*) FROM people WHERE person_id='real.editor'") == 1
    orphans = count("SELECT COUNT(*) FROM credits c LEFT JOIN people p ON p.person_id=c.person_id WHERE p.person_id IS NULL")
    assert orphans == 0, f"no orphaned credit: {orphans}"
    conn = db.get_connection()
    try:
        assert attribute.apply_identity_aliases(conn) == 0, "idempotent: a second merge removes nothing"
        conn.commit()
    finally:
        conn.close()
    print("  ok: LarryAlt folds into Larry (automated intact); credits re-pointed; others untouched; idempotent")


def test_resolve_identities_alias_redirects_without_polluting_canonical():
    # The durable bridge: resolve_identities redirects the alias id EVERY run (so a future attribute
    # run never re-splits them), and the canonical 'larry' keeps its OWN name/email — it does NOT
    # absorb "LarryAlt" or minilab@'s address (an alias is a redirect, not a display-field merge).
    ids = [
        {"person_id": "larry", "display_name": "Larry", "drive_email": None},
        {"person_id": "minilab@founderprime.com", "display_name": "LarryAlt",
         "drive_email": "minilab@founderprime.com"},
        {"person_id": "real.editor", "display_name": "Real Editor", "drive_email": "real.editor@agency.com"},
    ]
    id_map, canon = attribute.resolve_identities(ids)
    assert id_map.get("minilab@founderprime.com") == "larry", id_map
    assert canon["larry"]["display_name"] == "Larry", canon["larry"]
    assert canon["larry"]["drive_email"] is None, canon["larry"]
    assert "minilab@founderprime.com" not in canon, "the alias variant has no canon record of its own"
    print("  ok: resolve_identities redirects the alias durably; canonical Larry keeps its own name/email")


def test_identity_alias_skipped_when_canonical_absent():
    # Safety guard: if the canonical ('larry') is NOT a known identity this run/DB, the alias is not
    # applied — so prune_merged can never DELETE the variant's credits without a valid re-point target.
    ids = [
        {"person_id": "minilab@founderprime.com", "display_name": "LarryAlt",
         "drive_email": "minilab@founderprime.com"},
        {"person_id": "real.editor", "display_name": "Real Editor", "drive_email": "real.editor@agency.com"},
    ]
    id_map, _ = attribute.resolve_identities(ids)   # no 'larry' identity in the universe
    assert "minilab@founderprime.com" not in id_map, "alias must NOT redirect to an absent canonical"
    print("  ok: an alias is skipped when its canonical is absent (no data-loss re-point)")


def test_validate_aliases_rejects_reversed_and_malformed():
    # The real alias map is valid (import already ran the guard). The validator must REJECT a
    # reversed alias (an automated entity as a SOURCE), a self-map, and a chain — so a future
    # typo can't silently merge the wrong way.
    autos = {"larry", "perplexity-computers"}
    attribute._validate_aliases({"minilab@founderprime.com": "larry"}, autos)  # ok, no raise
    for bad, why in (
        ({"larry": "minilab@founderprime.com"}, "reversed (automated entity as source)"),
        ({"larry": "larry"}, "self-map"),
        ({"a@x.com": "b@x.com", "b@x.com": "c@x.com"}, "chain (canonical also a variant key)"),
    ):
        try:
            attribute._validate_aliases(bad, autos)
            raised = False
        except ValueError:
            raised = True
        assert raised, f"validator must reject: {why} -> {bad}"
    print("  ok: _validate_aliases rejects a reversed alias, a self-map, and a chain")


def main() -> int:
    tests = [
        test_agency_editor_credit,
        test_agency_agency_unify,
        test_clickbot_and_clickup_excluded,
        test_id_minus_one_excluded_independently,
        test_degenerate_email_rejected,
        test_external_gmail_kept_full_email,
        test_cross_email_same_name_merges,
        test_self_heal_merges_existing_split,
        test_self_heal_is_idempotent,
        test_single_token_names_do_not_merge,
        test_occasional_editor_not_excluded,
        test_negative_id_assignee_excluded,
        test_fallback_drive_comment_one_person,
        test_fallback_image_attachment_no_drive,
        test_fallback_only_bots_abstains,
        test_fallback_text_only_abstains,
        test_fallback_multiple_droppers_most_recent_wins,
        test_fallback_skipped_when_assignee_present,
        test_fallback_off_by_default,
        test_fallback_merges_with_assignee_identity,
        test_fallback_idempotent_and_assignee_supersedes,
        test_empty_assignees_no_credit_but_content,
        test_only_editor_role,
        test_designer_field_credit_method_and_editor_untouched,
        test_designer_unset_field_is_noop,
        test_designer_suppressed_and_designer_only_keeps_fallback,
        test_content_ref_does_not_clobber_clickup_row,
        test_dry_run_writes_nothing,
        test_suppressed_editor_never_credited,
        test_purge_suppressed_removes_existing_no_orphans_idempotent,
        test_purge_and_prune_clear_publer_seat_mappings,
        test_writethrough_mirror_skips_suppressed,
        test_identity_alias_merges_larryalt_into_larry,
        test_resolve_identities_alias_redirects_without_polluting_canonical,
        test_identity_alias_skipped_when_canonical_absent,
        test_validate_aliases_rejects_reversed_and_malformed,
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

"""Tests for editor-credit resolution (web/credit.py) and its three surfaces.

Covers the precedence assignee -> Ideator -> asset-drop -> Drive owner -> None,
the orphan<->credit-row task-id bridge that the Review Queue bug missed, and the
Drive-owner last resort (in-allowlist credited; out-of-allowlist uncredited;
never consulted when a credit tier already won). Asserts the SAME resolution
through both the Review Queue case endpoint and the post-detail endpoint.

No network, no pytest. Run directly:
    ./.venv/bin/python tests/web/test_credit.py
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

os.environ["ATTRIBUTION_DB_PATH"] = str(Path(tempfile.mkdtemp(prefix="credit_test_")) / "t.db")
os.environ["REVIEW_MEDIA_DIR"] = str(Path(tempfile.mkdtemp(prefix="credit_media_")))
os.environ["USAGE_DB_PATH"] = str(Path(tempfile.mkdtemp(prefix="credit_usage_")) / "usage.db")
os.environ["CLICKUP_API_TOKEN"] = ""
os.environ["CLICKUP_WORKSPACE_ID"] = ""
for var in ("SESSION_SECRET", "GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_SECRET",
            "GOOGLE_REDIRECT_URI", "RAILWAY_ENVIRONMENT", "WRITE_ENABLED",
            "DRIVE_ALLOWED_ROOTS"):
    os.environ.pop(var, None)

from fastapi.testclient import TestClient  # noqa: E402

from db import db  # noqa: E402
from ingest import drive as drive_mod  # noqa: E402
from web import credit  # noqa: E402
from web.api import app  # noqa: E402

db.init_db()
client = TestClient(app)


# --------------------------------------------------------------------------- #
# Seed helpers
# --------------------------------------------------------------------------- #
def _person(conn, pid, name, email):
    conn.execute(
        "INSERT OR REPLACE INTO people (person_id, display_name, drive_email, active, first_seen) "
        "VALUES (?,?,?,?,?)", (pid, name, email, 1, "2026-06-01T00:00:00Z"))


def _content(conn, content_id, task_id, drive_url=None):
    conn.execute(
        "INSERT OR REPLACE INTO content (content_id, title, clickup_task_id, source_drive_url, "
        "source_drive_file_id, pipeline, origin) VALUES (?,?,?,?,?, 'main', 'clickup')",
        (content_id, "[IG] " + content_id, task_id, drive_url,
         (drive_url.split("/d/")[1].split("/")[0] if drive_url and "/d/" in drive_url else None)))


def _credit(conn, content_id, pid, role, method):
    conn.execute(
        "INSERT OR REPLACE INTO credits (content_id, person_id, role, source, attribution_method) "
        "VALUES (?,?,?,?,?)", (content_id, pid, role, "clickup", method))


def _seed_proposal(conn, orphan_content_id, drive_url=None):
    """A minimal live match_proposals row so the review endpoints take the LIVE
    path with this orphan. The orphan content row is the Drive-asset row."""
    from scripts.run_orphans import SCHEMA

    if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' "
                        "AND name='match_proposals'").fetchone():
        conn.execute(SCHEMA)
    _content(conn, orphan_content_id, _task_of(orphan_content_id), drive_url=drive_url)
    row = dict(
        orphan_content_id=orphan_content_id, candidate_media_id="900",
        candidate_post_id="instagram:igmed:900", rank=0, phash_distance=2, cosine=0.97,
        hook_hit=None, emb_top1=1, corroborated=0, decision="match", accepted_by="phash",
        confidence="high", abstain_reason=None, matched_candidate_id="900",
        orphan_title="[IG] " + orphan_content_id, orphan_asset_type="video",
        orphan_image=None, candidate_image=None,
        candidate_permalink="https://www.instagram.com/reel/CR900/",
        candidate_published_at="2026-05-01T10:00:00Z", candidate_format="INSTAGRAM_REEL",
        tau=10, generated_at="2026-06-12T00:00:00+00:00")
    cols = list(row.keys())
    conn.execute(f"INSERT OR REPLACE INTO match_proposals ({','.join(cols)}) "
                 f"VALUES ({','.join('?' * len(cols))})", [row[c] for c in cols])


_TASKS: dict = {}


def _task_of(content_id):
    return _TASKS.get(content_id)


def _link(content_id, task_id):
    _TASKS[content_id] = task_id


# A counter so we can prove the Drive owner path is NOT consulted when a credit
# tier already won (the regression for tickets 86e14apt6 / 86e1jzngn).
class _DriveSpy:
    def __init__(self, result):
        self.result, self.calls = result, 0

    def __call__(self, url, timeout=20):
        self.calls += 1
        return self.result


def _patch_drive(result):
    spy = _DriveSpy(result)
    drive_mod.resolve_file_meta = spy
    return spy


_ORIG_DRIVE = drive_mod.resolve_file_meta


# --------------------------------------------------------------------------- #
# Pure unit — precedence, bridge, drive-owner builder
# --------------------------------------------------------------------------- #
def test_precedence_assignee_over_ideator_over_assetdrop():
    conn = db.get_connection()
    try:
        _person(conn, "p.assignee", "Ann Assignee", "ann@agency.com")
        _person(conn, "p.ideator", "Ida Ideator", "ida@agency.com")
        _person(conn, "p.dropper", "Dan Dropper", "dan@agency.com")
        _content(conn, "C-PREC", "tprec")
        _credit(conn, "C-PREC", "p.ideator", "Ideator", None)
        _credit(conn, "C-PREC", "p.dropper", "editor", "asset_provider_fallback")
        # No assignee yet -> Ideator wins over asset-drop.
        r = credit.resolve_editor_credit(conn, ["C-PREC"])
        assert r["via"] == "ideator" and r["names"] == ["Ida Ideator"], r
        assert r["label"] == "via Ideator"
        # Add the assignee -> it preempts everything.
        _credit(conn, "C-PREC", "p.assignee", "editor", "assignee")
        r = credit.resolve_editor_credit(conn, ["C-PREC"])
        assert r["via"] == "assignee" and r["names"] == ["Ann Assignee"], r
        # asset-drop alone, when it is the only tier.
        _content(conn, "C-DROP", "tdrop")
        _credit(conn, "C-DROP", "p.dropper", "editor", "asset_provider_fallback")
        r = credit.resolve_editor_credit(conn, ["C-DROP"])
        assert r["via"] == "asset_drop" and r["label"] == "via asset drop", r
        # Nothing at all -> None.
        _content(conn, "C-NONE", "tnone")
        assert credit.resolve_editor_credit(conn, ["C-NONE"]) is None
        conn.commit()
    finally:
        conn.close()
    print("  ok: assignee > Ideator > asset-drop; empty -> None")


def test_every_tier_has_label_and_tooltip():
    """Guard: every _CREDIT_TIERS key MUST have a _TIER_LABEL + _TIER_TOOLTIP
    entry, or _credit() KeyErrors and resolve_editor_credit 500s the moment a
    credit of that method is resolved (the publer_seat tier shipped without
    them, crashing /api/post for every seat-credited FVVE post)."""
    for via, _pred in credit._CREDIT_TIERS:
        assert via in credit._TIER_LABEL, f"tier '{via}' missing from _TIER_LABEL"
        assert via in credit._TIER_TOOLTIP, f"tier '{via}' missing from _TIER_TOOLTIP"
    print("  ok: every credit tier has a label + tooltip (no _credit KeyError)")


def test_publer_seat_tier_resolves_below_human_above_automated():
    conn = db.get_connection()
    try:
        _person(conn, "p.court", "Corey Knight", "corey.knight@agency.com")
        _person(conn, "p.assg", "Ann Assignee", "ann2@agency.com")
        # publer_seat alone resolves (and does NOT crash — the label/tooltip exist)
        _content(conn, "C-SEAT", "tseat")
        _credit(conn, "C-SEAT", "p.court", "editor", "publer_seat")
        r = credit.resolve_editor_credit(conn, ["C-SEAT"])
        assert r["via"] == "publer_seat" and r["names"] == ["Corey Knight"], r
        assert r["label"] == "scheduled it" and r["tooltip"], r
        # a per-post seat OUTRANKS an account-level automated credit...
        _person(conn, "perplexity-computers", "Perplexity", None)
        _content(conn, "C-BOTH", "tboth")
        _credit(conn, "C-BOTH", "p.court", "editor", "publer_seat")
        _credit(conn, "C-BOTH", "perplexity-computers", "editor", "automated_rule")
        r = credit.resolve_editor_credit(conn, ["C-BOTH"])
        assert r["via"] == "publer_seat", r
        # ...but a real ClickUp assignment still preempts the seat.
        _credit(conn, "C-BOTH", "p.assg", "editor", "assignee")
        r = credit.resolve_editor_credit(conn, ["C-BOTH"])
        assert r["via"] == "assignee", r
        conn.commit()
    finally:
        conn.close()
    print("  ok: publer_seat tier resolves; below assignee, above automated")


def test_sibling_bridge_finds_credit_on_clickup_row():
    conn = db.get_connection()
    try:
        # The bug shape: orphan IS the Drive-asset row (no credit); the credit
        # lives on the clickup:<task> sibling sharing clickup_task_id.
        _person(conn, "corey.knight", "Corey Knight", "corey.knight@agency.com")
        _content(conn, "DRIVEFILEID", "86e14apt6",
                 drive_url="https://drive.google.com/file/d/DRIVEFILEID/view")
        _content(conn, "clickup:86e14apt6", "86e14apt6")
        _credit(conn, "clickup:86e14apt6", "corey.knight", "editor", "assignee")
        conn.commit()
        # Reading the orphan row ALONE finds nothing (the old narrow lookup).
        assert credit.resolve_editor_credit(conn, ["DRIVEFILEID"]) is None
        # Expanding to task-id siblings finds the assignee.
        ids = credit.sibling_content_ids(conn, ["DRIVEFILEID"])
        assert "clickup:86e14apt6" in ids, ids
        r = credit.resolve_editor_credit(conn, ids)
        assert r and r["via"] == "assignee" and r["names"] == ["Corey Knight"], r
    finally:
        conn.close()
    print("  ok: task-id sibling bridge surfaces the credit on the clickup row")


def test_drive_owner_credit_builder():
    # In-allowlist resolved owner -> the tier.
    r = credit.drive_owner_credit(
        {"owner_email": "sam.avery@agency.com", "owner_name": "Sam Avery", "error": None})
    assert r["via"] == "drive_owner" and r["label"] == "via Drive file owner"
    assert r["names"] == ["Sam Avery"] and r["people"][0]["person_id"] is None
    assert "not a confirmed editor assignment" in r["tooltip"]
    # Email-only -> name falls back to the local part.
    r2 = credit.drive_owner_credit({"owner_email": "jane.doe@agency.com", "owner_name": None})
    assert r2["names"] == ["jane.doe"], r2
    # Out-of-allowlist / missing (resolve_file_meta blanks the owner) -> None.
    assert credit.drive_owner_credit(
        {"owner_email": None, "owner_name": None, "error": "outside allowed roots"}) is None
    assert credit.drive_owner_credit(None) is None
    print("  ok: drive_owner_credit builds the tier; blanks/out-of-allowlist -> None")


# --------------------------------------------------------------------------- #
# Integration — Review Queue case endpoint (the reported bug + new tier)
# --------------------------------------------------------------------------- #
def test_review_case_assignee_wins_and_drive_never_consulted():
    """Regression for 86e14apt6 / 86e1jzngn: an assignee on the sibling row must
    show as 'via assignee', and the Drive-owner network path must NOT fire."""
    conn = db.get_connection()
    try:
        _person(conn, "corey.knight", "Corey Knight", "corey.knight@agency.com")
        _link("ASSIGNEEORPHAN", "tassignee")
        _seed_proposal(conn, "ASSIGNEEORPHAN",
                       drive_url="https://drive.google.com/file/d/ASSIGNEEORPHAN/view")
        _content(conn, "clickup:tassignee", "tassignee")
        _credit(conn, "clickup:tassignee", "corey.knight", "editor", "assignee")
        conn.commit()
    finally:
        conn.close()
    spy = _patch_drive({"owner_email": "should.not@agency.com", "owner_name": "Should Not"})
    try:
        d = client.get("/api/review/case/ASSIGNEEORPHAN").json()
        ec = d["editor_credit"]
        assert ec and ec["via"] == "assignee", ec
        assert ec["names"] == ["Corey Knight"], ec
        assert spy.calls == 0, "Drive owner must not be consulted when a credit tier won"
    finally:
        drive_mod.resolve_file_meta = _ORIG_DRIVE
    print("  ok: assignee wins via the sibling row; Drive owner never consulted")


def test_review_case_drive_owner_when_blank_in_allowlist():
    conn = db.get_connection()
    try:
        _link("BLANKORPHAN", "tblank")
        _seed_proposal(conn, "BLANKORPHAN",
                       drive_url="https://drive.google.com/file/d/BLANKORPHAN/view")
        # sibling clickup row exists but carries NO credit -> all tiers blank
        _content(conn, "clickup:tblank", "tblank")
        conn.commit()
    finally:
        conn.close()
    spy = _patch_drive({"owner_email": "sam.avery@agency.com",
                        "owner_name": "Sam Avery", "error": None})
    try:
        d = client.get("/api/review/case/BLANKORPHAN").json()
        ec = d["editor_credit"]
        assert ec and ec["via"] == "drive_owner", ec
        assert ec["names"] == ["Sam Avery"] and ec["label"] == "via Drive file owner", ec
        assert spy.calls == 1, "Drive owner consulted exactly once for the blank case"
    finally:
        drive_mod.resolve_file_meta = _ORIG_DRIVE
    print("  ok: blank + in-allowlist Drive owner -> 'via Drive file owner'")


def test_review_case_out_of_allowlist_uncredited():
    conn = db.get_connection()
    try:
        _link("OUTORPHAN", "tout")
        _seed_proposal(conn, "OUTORPHAN",
                       drive_url="https://drive.google.com/file/d/OUTORPHAN/view")
        conn.commit()
    finally:
        conn.close()
    # resolve_file_meta blanks the owner for an out-of-allowlist file.
    spy = _patch_drive({"owner_email": None, "owner_name": None,
                        "error": "Drive file is outside the allowed roots (DRIVE_ALLOWED_ROOTS)."})
    try:
        d = client.get("/api/review/case/OUTORPHAN").json()
        assert d["editor_credit"] is None, d["editor_credit"]
        assert spy.calls == 1
    finally:
        drive_mod.resolve_file_meta = _ORIG_DRIVE
    print("  ok: blank + out-of-allowlist file -> genuinely uncredited (no owner credited)")


# --------------------------------------------------------------------------- #
# Integration — same resolution on the post-detail surface
# --------------------------------------------------------------------------- #
def test_post_detail_same_resolution_as_review():
    """A published post whose ClickUp ticket carries an assignee resolves to the
    SAME editor_credit shape the Review Queue produces."""
    conn = db.get_connection()
    try:
        _person(conn, "ed.same", "Eddie Same", "eddie@agency.com")
        _content(conn, "clickup:tpost", "tpost")
        _credit(conn, "clickup:tpost", "ed.same", "editor", "assignee")
        # The clickup mirror row carries the published permalink (post_key bridge),
        # and a sprout post points at the same content via that permalink.
        conn.execute(
            "INSERT OR REPLACE INTO posts (post_id, content_id, platform, handle, source, "
            "permalink, post_format, published_at) VALUES "
            "('clickup:tpost','clickup:tpost','instagram','founderhq','clickup',"
            "'https://www.instagram.com/reel/POSTSAME/','INSTAGRAM_REEL','2026-05-01')")
        conn.execute(
            "INSERT OR REPLACE INTO posts (post_id, content_id, platform, handle, source, "
            "permalink, post_format, published_at) VALUES "
            "('sp:postsame','clickup:tpost','instagram','founderhq','sprout',"
            "'https://www.instagram.com/reel/POSTSAME/','INSTAGRAM_REEL','2026-05-01')")
        conn.commit()
    finally:
        conn.close()
    d = client.get("/api/post/sp:postsame").json()
    ec = d["editor_credit"]
    assert ec and ec["via"] == "assignee" and ec["names"] == ["Eddie Same"], ec
    assert ec["label"] == "via assignee", ec
    print("  ok: post-detail resolves the editor identically (via assignee)")


def main() -> int:
    print("editor-credit resolution tests")
    print("=" * 52)
    tests = [test_precedence_assignee_over_ideator_over_assetdrop,
             test_every_tier_has_label_and_tooltip,
             test_publer_seat_tier_resolves_below_human_above_automated,
             test_sibling_bridge_finds_credit_on_clickup_row,
             test_drive_owner_credit_builder,
             test_review_case_assignee_wins_and_drive_never_consulted,
             test_review_case_drive_owner_when_blank_in_allowlist,
             test_review_case_out_of_allowlist_uncredited,
             test_post_detail_same_resolution_as_review]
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

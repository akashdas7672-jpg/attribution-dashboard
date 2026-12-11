"""Tests for /api/registry/* (web/registry.py) — the channels registry +
effective-dated ownership.

Covers the strict time-bounded semantics (assign closes the open range at
handover-1day and opens the next; history is never rewritten), the degrade-safe
pre-migration reads (never a 500), the correction endpoints, and the
people-merge/suppression sweeps carrying channel_ownership like credits.
Auth runs in the suite's unconfigured-open mode. No network, no pytest:
    ./.venv/bin/python tests/web/test_registry.py
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

os.environ["ATTRIBUTION_DB_PATH"] = str(Path(tempfile.mkdtemp(prefix="registry_test_")) / "t.db")
os.environ["USAGE_DB_PATH"] = str(Path(tempfile.mkdtemp(prefix="usage_iso_")) / "usage.db")
for var in ("SESSION_SECRET", "GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_SECRET",
            "GOOGLE_REDIRECT_URI", "RAILWAY_ENVIRONMENT", "WRITE_ENABLED"):
    os.environ.pop(var, None)

from fastapi.testclient import TestClient  # noqa: E402

from db import db  # noqa: E402
from ingest import attribute  # noqa: E402
from web.api import app  # noqa: E402

client = TestClient(app)

PEOPLE = [
    ("bella.kent", "Bárbara Kent", "bella.kent@agency.com", 0),
    ("corey.knight", "Corey Knight", "corey.knight@agency.com", 0),
    ("shfreelance2010@example.com", "Shay Hassan", "shfreelance2010@example.com", 0),
    ("larry", "Larry", "", 1),
]


def _reset_db() -> None:
    """Fresh schema + the people the tests assign ownership to."""
    db.init_db()
    conn = db.get_connection()
    try:
        conn.execute("DELETE FROM channel_ownership")
        conn.execute("DELETE FROM channels")
        conn.execute("DELETE FROM credits")
        conn.execute("DELETE FROM people")
        for pid, name, email, automated in PEOPLE:
            conn.execute(
                "INSERT INTO people (person_id, display_name, drive_email, active, is_automated) "
                "VALUES (?,?,?,1,?)", (pid, name, email, automated))
        conn.commit()
    finally:
        conn.close()


def _ownership_rows(channel_id: str) -> list:
    conn = db.get_connection()
    try:
        return [dict(r) for r in conn.execute(
            "SELECT * FROM channel_ownership WHERE channel_id = ? ORDER BY effective_from",
            (channel_id,))]
    finally:
        conn.close()


def test_degrade_safe_pre_migration():
    """A pre-migration DB (no registry tables) must serve empty results, never 500."""
    db.init_db()
    conn = db.get_connection()
    try:
        conn.execute("DROP TABLE IF EXISTS channel_ownership")
        conn.execute("DROP TABLE IF EXISTS channels")
        conn.commit()
    finally:
        conn.close()
    r = client.get("/api/registry")
    assert r.status_code == 200, r.text
    assert r.json() == {"ready": False, "channels": [], "people": [], "platforms": []}
    r = client.get("/api/registry/channel/whatever")
    assert r.status_code == 200, r.text
    assert r.json()["ready"] is False
    print("  ok: pre-migration reads degrade to ready:false (no 500)")


def test_migration_creates_tables():
    """init_db (the boot hook's `python -m db.db`) creates both tables + the
    duplicate-registration guard index."""
    db.init_db()
    conn = db.get_connection()
    try:
        names = {r["name"] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        assert {"channels", "channel_ownership"} <= names, names
        idx = {r["name"] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='index'")}
        assert "idx_channels_platform_handle" in idx, idx
    finally:
        conn.close()
    r = client.get("/api/registry")
    assert r.status_code == 200 and r.json()["ready"] is True
    print("  ok: boot migration creates channels + channel_ownership")


def test_add_channel_validation_and_assign():
    _reset_db()
    r = client.post("/api/registry/channel", json={
        "display_name": "MoAlt Moments", "platform": "instagram", "handle": "MoAlt Moments"})
    assert r.status_code == 200 and r.json()["created"], r.text
    cid = r.json()["channel_id"]
    assert cid == "instagram:moalt-moments", cid
    # duplicate (platform, handle) -> 409, unknown platform -> 422, no handle -> 422
    assert client.post("/api/registry/channel", json={
        "display_name": "Dup", "platform": "instagram", "handle": "MoAlt Moments"}).status_code == 409
    assert client.post("/api/registry/channel", json={
        "display_name": "X", "platform": "myspace", "handle": "x"}).status_code == 422
    assert client.post("/api/registry/channel", json={
        "display_name": "X", "platform": "instagram"}).status_code == 422
    # platform-kind rows need no handle
    r = client.post("/api/registry/channel", json={
        "display_name": "Facebook (whole platform)", "platform": "facebook", "kind": "platform"})
    assert r.status_code == 200 and r.json()["channel_id"] == "platform:facebook", r.text

    # assign guards: unknown person 404, bad date 422
    assert client.post("/api/registry/assign", json={
        "channel_id": cid, "person_id": "ghost", "effective_from": "2026-04-01"}).status_code == 404
    assert client.post("/api/registry/assign", json={
        "channel_id": cid, "person_id": "corey.knight", "effective_from": "April 1"}).status_code == 422
    assert client.post("/api/registry/assign", json={
        "channel_id": "nope", "person_id": "corey.knight",
        "effective_from": "2026-04-01"}).status_code == 404

    r = client.post("/api/registry/assign", json={
        "channel_id": cid, "person_id": "corey.knight", "effective_from": "2026-04-07",
        "note": "handle setup"})
    assert r.status_code == 200 and r.json()["assigned"], r.text
    reg = client.get("/api/registry").json()
    ch = next(c for c in reg["channels"] if c["channel_id"] == cid)
    assert [o["person_id"] for o in ch["owners"]] == ["corey.knight"], ch["owners"]
    assert ch["owners"][0]["effective_from"] == "2026-04-07"
    print("  ok: add-channel validation + first assignment")


def test_reassign_closes_and_opens_never_rewrites_history():
    """THE core semantic: an April->June handover leaves April-May attribution
    with the April owner forever."""
    _reset_db()
    cid = client.post("/api/registry/channel", json={
        "display_name": "Social Media Advice", "platform": "youtube",
        "handle": "Social Media Advice"}).json()["channel_id"]
    client.post("/api/registry/assign", json={
        "channel_id": cid, "person_id": "corey.knight", "effective_from": "2026-04-07"})
    r = client.post("/api/registry/assign", json={
        "channel_id": cid, "person_id": "shfreelance2010@example.com",
        "effective_from": "2026-06-27"})
    assert r.status_code == 200, r.text
    rows = _ownership_rows(cid)
    assert len(rows) == 2, rows
    assert rows[0]["person_id"] == "corey.knight"
    assert rows[0]["effective_from"] == "2026-04-07"
    assert rows[0]["effective_to"] == "2026-06-26", rows[0]   # handover - 1 day, inclusive
    assert rows[1]["person_id"] == "shfreelance2010@example.com"
    assert rows[1]["effective_to"] is None
    # Effective-dated lookup: who owned the channel on a given post date?
    conn = db.get_connection()
    try:
        owner_on = lambda d: [r["person_id"] for r in conn.execute(  # noqa: E731
            "SELECT person_id FROM channel_ownership WHERE channel_id = ? "
            "AND effective_from <= ? AND (effective_to IS NULL OR effective_to >= ?)",
            (cid, d, d))]
        assert owner_on("2026-04-06") == []                            # before ownership
        assert owner_on("2026-05-15") == ["corey.knight"]           # April-May owner
        assert owner_on("2026-06-26") == ["corey.knight"]           # last owned day
        assert owner_on("2026-06-27") == ["shfreelance2010@example.com"]   # handover day
        assert owner_on("2026-07-07") == ["shfreelance2010@example.com"]
    finally:
        conn.close()
    # Reassign guards: handover on/before the open range's start would rewrite
    # history -> 422; assigning the current owner again -> 422.
    assert client.post("/api/registry/assign", json={
        "channel_id": cid, "person_id": "corey.knight",
        "effective_from": "2026-06-27"}).status_code == 422
    assert client.post("/api/registry/assign", json={
        "channel_id": cid, "person_id": "corey.knight",
        "effective_from": "2026-06-01"}).status_code == 422
    assert client.post("/api/registry/assign", json={
        "channel_id": cid, "person_id": "shfreelance2010@example.com",
        "effective_from": "2026-08-01"}).status_code == 422
    print("  ok: reassign closes at handover-1day and never rewrites history")


def test_co_owner_and_end():
    _reset_db()
    cid = client.post("/api/registry/channel", json={
        "display_name": "Founder Prime", "platform": "facebook",
        "handle": "Founder Prime"}).json()["channel_id"]
    client.post("/api/registry/assign", json={
        "channel_id": cid, "person_id": "bella.kent", "effective_from": "2026-06-27"})
    r = client.post("/api/registry/assign", json={
        "channel_id": cid, "person_id": "larry", "effective_from": "2026-07-01",
        "additional": True})
    assert r.status_code == 200, r.text
    rows = _ownership_rows(cid)
    assert len(rows) == 2 and all(r["effective_to"] is None for r in rows), rows
    # duplicate open co-owner -> 422
    assert client.post("/api/registry/assign", json={
        "channel_id": cid, "person_id": "larry", "effective_from": "2026-07-02",
        "additional": True}).status_code == 422
    reg = client.get("/api/registry").json()
    ch = next(c for c in reg["channels"] if c["channel_id"] == cid)
    assert len(ch["owners"]) == 2, ch["owners"]
    # end ONE co-owner, then the other; end-before-start guarded
    assert client.post("/api/registry/end", json={
        "channel_id": cid, "person_id": "larry", "effective_to": "2026-06-30"}).status_code == 422
    r = client.post("/api/registry/end", json={
        "channel_id": cid, "person_id": "larry", "effective_to": "2026-07-15"})
    assert r.status_code == 200, r.text
    rows = _ownership_rows(cid)
    larry = next(r for r in rows if r["person_id"] == "larry")
    barb = next(r for r in rows if r["person_id"] == "bella.kent")
    assert larry["effective_to"] == "2026-07-15" and barb["effective_to"] is None
    assert client.post("/api/registry/end", json={
        "channel_id": cid, "person_id": "larry", "effective_to": "2026-08-01"}).status_code == 404
    print("  ok: co-owner (additional) + per-person end")


def test_corrections_update_delete():
    _reset_db()
    cid = client.post("/api/registry/channel", json={
        "display_name": "Winners Win", "platform": "tiktok", "handle": "Winners Win"}).json()["channel_id"]
    oid = client.post("/api/registry/assign", json={
        "channel_id": cid, "person_id": "corey.knight",
        "effective_from": "2026-05-01"}).json()["ownership_id"]
    # correction: shift the start, then close, then re-open (empty string clears)
    assert client.post("/api/registry/ownership/update", json={
        "ownership_id": oid, "effective_from": "2026-04-15"}).status_code == 200
    assert client.post("/api/registry/ownership/update", json={
        "ownership_id": oid, "effective_to": "2026-04-01"}).status_code == 422  # to < from
    assert client.post("/api/registry/ownership/update", json={
        "ownership_id": oid, "effective_to": "2026-05-31"}).status_code == 200
    assert client.post("/api/registry/ownership/update", json={
        "ownership_id": oid, "effective_to": ""}).status_code == 200
    rows = _ownership_rows(cid)
    assert rows[0]["effective_from"] == "2026-04-15" and rows[0]["effective_to"] is None
    hist = client.get(f"/api/registry/channel/{cid}").json()["history"]
    assert len(hist) == 1 and hist[0]["person_name"] == "Corey Knight", hist
    assert client.post("/api/registry/ownership/delete",
                       json={"ownership_id": oid}).status_code == 200
    assert _ownership_rows(cid) == []
    assert client.post("/api/registry/ownership/delete",
                       json={"ownership_id": oid}).status_code == 404
    print("  ok: row-level corrections (update/delete) with guards")


def test_channel_update_and_stats_join():
    _reset_db()
    conn = db.get_connection()
    try:
        # Two display-name spellings of ONE account (real Sprout drift) + one other.
        conn.execute(
            "INSERT INTO posts (post_id, platform, handle, source, published_at) "
            "VALUES ('p1', 'instagram', 'MoAlt Moments', 'sprout', '2026-06-15T10:00:00Z')")
        conn.execute(
            "INSERT INTO posts (post_id, platform, handle, source, published_at) "
            "VALUES ('p2', 'instagram', 'moalt.moments', 'sprout', '2026-06-20T10:00:00Z')")
        conn.execute(
            "INSERT INTO posts (post_id, platform, handle, source, published_at) "
            "VALUES ('p3', 'tiktok', 'Winners Win', 'sprout', '2026-06-18T10:00:00Z')")
        conn.commit()
    finally:
        conn.close()
    # Drift-tolerant join: the @-style registry handle matches the Sprout display
    # name, and BOTH spellings aggregate onto the one channel.
    cid = client.post("/api/registry/channel", json={
        "display_name": "MoAlt Moments", "platform": "instagram",
        "handle": "moalt.moments"}).json()["channel_id"]
    ch = next(c for c in client.get("/api/registry").json()["channels"]
              if c["channel_id"] == cid)
    assert ch["posts_total"] == 2 and ch["last_posted"] == "2026-06-20", ch
    # A genuinely different handle doesn't match -> correct it in the UI.
    cid2 = client.post("/api/registry/channel", json={
        "display_name": "Winners Win", "platform": "tiktok",
        "handle": "winner-win"}).json()["channel_id"]
    ch2 = next(c for c in client.get("/api/registry").json()["channels"]
               if c["channel_id"] == cid2)
    assert ch2["posts_total"] == 0, ch2
    r = client.post("/api/registry/channel/update", json={
        "channel_id": cid2, "handle": "Winners Win"})
    assert r.status_code == 200, r.text
    ch2 = next(c for c in client.get("/api/registry").json()["channels"]
               if c["channel_id"] == cid2)
    assert ch2["posts_total"] == 1 and ch2["last_posted"] == "2026-06-18", ch2
    assert client.post("/api/registry/channel/update", json={
        "channel_id": cid2}).status_code == 422
    assert client.post("/api/registry/channel/update", json={
        "channel_id": "nope", "brand": "x"}).status_code == 404
    print("  ok: drift-tolerant stats join + handle corrections re-attach stats")


def test_identity_collision_guards():
    """The board keys channels by (platform, handle_key) — two spellings of one
    account must NOT register as two channels (that would silently double-count
    its posts across owners)."""
    _reset_db()
    r = client.post("/api/registry/channel", json={
        "display_name": "Founder the Operator", "platform": "tiktok",
        "handle": "Founder the Operator"})
    assert r.status_code == 200, r.text
    # same account, drifted spelling -> 409 (different slug, same handle_key)
    r = client.post("/api/registry/channel", json={
        "display_name": "foundertheoperator", "platform": "tiktok",
        "handle": "foundertheoperator"})
    assert r.status_code == 409, r.text
    # same string on ANOTHER platform is a different account -> fine
    assert client.post("/api/registry/channel", json={
        "display_name": "foundertheoperator", "platform": "instagram",
        "handle": "foundertheoperator"}).status_code == 200
    # update-path: editing a third channel's handle into the collision -> 409
    cid = client.post("/api/registry/channel", json={
        "display_name": "Other", "platform": "tiktok", "handle": "Other"}).json()["channel_id"]
    assert client.post("/api/registry/channel/update", json={
        "channel_id": cid, "handle": "FOUNDER-the-operator!!"}).status_code == 409
    # clearing the handle of a kind='handle' channel is rejected (it would match
    # every empty-handle post on the platform via handle_key(''))
    assert client.post("/api/registry/channel/update", json={
        "channel_id": cid, "handle": "  "}).status_code == 422
    # a harmless self-edit (same identity, new spelling) is allowed
    assert client.post("/api/registry/channel/update", json={
        "channel_id": cid, "handle": "other!"}).status_code == 200
    # unicode handles are REAL identities, not collisions: the Arabic FVVE is a
    # different account than the Latin one (handle_key keeps Arabic alnums)
    assert client.post("/api/registry/channel", json={
        "display_name": "FVVE", "platform": "instagram",
        "handle": "FounderHQ Video Experience"}).status_code == 200
    r = client.post("/api/registry/channel", json={
        "display_name": "FVVE Arabic", "platform": "instagram",
        "handle": "FounderHQ Video Experience بالعربي"})
    assert r.status_code == 200, r.text
    assert r.json()["channel_id"] != "instagram:founderhq-video-experience"
    print("  ok: (platform, handle_key) identity collisions rejected on add + update")


def test_stats_merge_null_dates_never_500():
    """Drift-variant groups whose posts are all undated must not 500 the read."""
    _reset_db()
    conn = db.get_connection()
    try:
        conn.execute("INSERT INTO posts (post_id, platform, handle, source, published_at) "
                     "VALUES ('d1', 'tiktok', 'Founder the Operator', 'sprout', "
                     "'2026-06-15T10:00:00Z')")
        conn.execute("INSERT INTO posts (post_id, platform, handle, source, published_at) "
                     "VALUES ('d2', 'tiktok', 'foundertheoperator', 'kliper', NULL)")
        conn.commit()
    finally:
        conn.close()
    cid = client.post("/api/registry/channel", json={
        "display_name": "Founder the Operator", "platform": "tiktok",
        "handle": "Founder the Operator"}).json()["channel_id"]
    r = client.get("/api/registry")
    assert r.status_code == 200, r.text
    ch = next(c for c in r.json()["channels"] if c["channel_id"] == cid)
    assert ch["posts_total"] == 2 and ch["last_posted"] == "2026-06-15", ch
    print("  ok: NULL-dated drift variants merge without a 500")


def test_people_merge_and_suppression_carry_ownership():
    """The attribute.py sweeps treat channel_ownership like credits: merges
    re-point person_id, suppression deletes the ranges (FK survives both)."""
    _reset_db()
    conn = db.get_connection()
    try:
        conn.execute("INSERT INTO people (person_id, display_name, active) "
                     "VALUES ('court.variant', 'Corey Variant', 1)")
        conn.execute("INSERT INTO channels (channel_id, display_name, platform, handle, kind) "
                     "VALUES ('tiktok:x', 'X', 'tiktok', 'X', 'handle')")
        conn.execute("INSERT INTO channel_ownership (channel_id, person_id, effective_from) "
                     "VALUES ('tiktok:x', 'court.variant', '2026-04-01')")
        removed = attribute.prune_merged(conn, {"court.variant": "corey.knight"})
        assert removed == 1, removed
        rows = conn.execute("SELECT person_id FROM channel_ownership").fetchall()
        assert [r["person_id"] for r in rows] == ["corey.knight"], rows
        assert not conn.execute("SELECT 1 FROM people WHERE person_id='court.variant'").fetchone()

        # suppression: ownership rows go with the person (and the FK doesn't block)
        conn.execute("INSERT INTO people (person_id, display_name, active) "
                     "VALUES ('departed.editor', 'Departed', 1)")
        conn.execute("INSERT INTO channel_ownership (channel_id, person_id, effective_from) "
                     "VALUES ('tiktok:x', 'departed.editor', '2026-05-01')")
        original = attribute.SUPPRESSED_EDITORS
        try:
            attribute.SUPPRESSED_EDITORS = {"departed.editor"}
            attribute.purge_suppressed(conn)
        finally:
            attribute.SUPPRESSED_EDITORS = original
        assert not conn.execute(
            "SELECT 1 FROM channel_ownership WHERE person_id='departed.editor'").fetchone()
        assert not conn.execute(
            "SELECT 1 FROM people WHERE person_id='departed.editor'").fetchone()
        conn.commit()
    finally:
        conn.close()
    print("  ok: people merges re-point ownership; suppression removes it")


def main() -> int:
    tests = [
        test_degrade_safe_pre_migration,
        test_migration_creates_tables,
        test_add_channel_validation_and_assign,
        test_reassign_closes_and_opens_never_rewrites_history,
        test_co_owner_and_end,
        test_corrections_update_delete,
        test_channel_update_and_stats_join,
        test_identity_collision_guards,
        test_stats_merge_null_dates_never_500,
        test_people_merge_and_suppression_carry_ownership,
    ]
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

"""Tests for the comment-permalink banking writer (Approach A, Sprout-gated).

Verifies the rules the writer must enforce + that banking actually lights up coverage:
  * Sprout-gated — only post_keys that match a metric-bearing Sprout post bank
  * coverage lights up — a banked comment link flips an editor 0 -> 1 linked, with metrics,
    and the new row carries permalink_source='comment' (the low-confidence marker)
  * idempotent — re-running banks no new rows (deterministic post_id -> UPSERT)
  * field wins — a ticket with a field Live Link is skipped (no comment override)
  * cross-ticket abstain — a post_key already on another ticket is skipped (never credit
    two editors for one post)
  * no cross-editor leakage — each editor only gets their own banked post's metrics

No network (the writer takes candidates; the ClickUp scan is separate). Run directly:
    ./.venv/bin/python tests/ingest/test_bank_comment_permalinks.py

Temp DB via ATTRIBUTION_DB_PATH (real attribution.db untouched).
"""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

_TMP = tempfile.mkdtemp(prefix="bank_test_")
os.environ["ATTRIBUTION_DB_PATH"] = str(Path(_TMP) / "test.db")

from db import db  # noqa: E402
from web import api  # noqa: E402
from ingest.bank_comment_permalinks import bank_candidates  # noqa: E402

IG_AAA = "https://www.instagram.com/p/AAA/"   # -> ig:AAA
IG_BBB = "https://www.instagram.com/p/BBB/"   # -> ig:BBB
IG_ZZZ = "https://www.instagram.com/p/ZZZ/"   # -> ig:ZZZ (no Sprout post)


def reset_db():
    path = Path(os.environ["ATTRIBUTION_DB_PATH"])
    if path.exists():
        path.unlink()
    db.init_db()


def add_editor(c, person_id="ed", name=None, email=None):
    c.execute("INSERT INTO people(person_id, display_name, drive_email, active) VALUES(?,?,?,1)",
              (person_id, name or person_id, email or f"{person_id}@agency.com"))


def add_sprout_post(c, post_id, permalink, *, impressions=500000, published_at="2026-05-01"):
    c.execute("INSERT INTO content(content_id, origin) VALUES(?, 'sprout')", ("sprout:" + post_id,))
    c.execute("INSERT INTO posts(post_id, content_id, platform, permalink, source, published_at) "
              "VALUES(?,?, 'instagram', ?, 'sprout', ?)", (post_id, "sprout:" + post_id, permalink, published_at))
    c.execute("INSERT INTO post_metrics(post_id, captured_at, source_system, impressions) "
              "VALUES(?, '2026-05-02', 'sprout', ?)", (post_id, impressions))


def add_clickup_ticket(c, task_id, *, person="ed", method="assignee", field_permalink=None):
    cid = "clickup:" + task_id
    c.execute("INSERT INTO content(content_id, origin, clickup_task_id, clickup_url, title) "
              "VALUES(?, 'clickup', ?, ?, ?)", (cid, task_id, f"https://app.clickup.com/t/{task_id}", f"Title {task_id}"))
    c.execute("INSERT INTO credits(content_id, person_id, role, source, attribution_method) "
              "VALUES(?,?,'editor','clickup',?)", (cid, person, method))
    if field_permalink:  # a pre-existing FIELD Live Link post (permalink_source NULL == field)
        c.execute("INSERT INTO posts(post_id, content_id, platform, permalink, source) "
                  "VALUES(?,?,'instagram',?,'clickup')", ("cpfield_" + task_id, cid, field_permalink))


def cand(task_id, pk, permalink):
    return {"task_id": task_id, "post_key": pk, "permalink": permalink}


def bank(cands, commit=True):
    conn = db.get_connection()
    try:
        return bank_candidates(conn, cands, commit=commit)
    finally:
        conn.close()


def ed_row(person_id="ed"):
    rows = api.editors(platform=None, format=None, start=None, end=None, include_replies=False, limit=200)["rows"]
    return next((r for r in rows if r["person_id"] == person_id), None)


def comment_posts():
    conn = db.get_connection()
    try:
        return conn.execute("SELECT post_id, content_id, platform, permalink_source FROM posts "
                            "WHERE permalink_source = 'comment'").fetchall()
    finally:
        conn.close()


# --------------------------------------------------------------------------- #
def test_sprout_gated():
    reset_db()
    c = db.get_connection()
    add_editor(c)
    add_sprout_post(c, "sp1", IG_AAA)        # ig:AAA HAS metrics
    add_clickup_ticket(c, "T1")              # credited, no field link
    add_clickup_ticket(c, "T2")
    c.commit(); c.close()

    res = bank([cand("T1", "ig:AAA", IG_AAA), cand("T2", "ig:ZZZ", IG_ZZZ)])
    assert res["stats"].get("banked") == 1, res["stats"]            # T1 matches Sprout
    assert res["stats"].get("skip_no_sprout") == 1, res["stats"]    # ig:ZZZ has no Sprout post
    assert {b["post_key"] for b in res["banked"]} == {"ig:AAA"}, res["banked"]
    print("  ok: only Sprout-matching post_keys bank (Approach A gate)")


def test_coverage_lights_up_and_marked():
    reset_db()
    c = db.get_connection()
    add_editor(c)
    add_sprout_post(c, "sp1", IG_AAA, impressions=500000)
    add_clickup_ticket(c, "T1")
    c.commit(); c.close()

    assert ed_row()["linked_items"] == 0, "starts unlinked"
    bank([cand("T1", "ig:AAA", IG_AAA)])
    row = ed_row()
    assert row["linked_items"] == 1 and row["impressions"] == 500000, row
    posts = comment_posts()
    assert len(posts) == 1 and posts[0]["post_id"] == "clickup:T1:ig:AAA", posts
    assert posts[0]["permalink_source"] == "comment" and posts[0]["platform"] == "instagram", posts[0]
    print("  ok: banked comment link lights up coverage 0->1 and carries the 'comment' marker")


def test_idempotent():
    reset_db()
    c = db.get_connection()
    add_editor(c)
    add_sprout_post(c, "sp1", IG_AAA)
    add_clickup_ticket(c, "T1")
    c.commit(); c.close()

    first = bank([cand("T1", "ig:AAA", IG_AAA)])
    second = bank([cand("T1", "ig:AAA", IG_AAA)])
    assert first["stats"].get("banked") == 1, first["stats"]
    assert second["stats"].get("banked", 0) == 0 and second["stats"].get("updated") == 1, second["stats"]
    assert len(comment_posts()) == 1, "re-run must not duplicate the bridge row"
    assert ed_row()["linked_items"] == 1, "still exactly one linked item"
    print("  ok: idempotent — re-running banks no new rows (UPSERT on deterministic post_id)")


def test_field_wins():
    reset_db()
    c = db.get_connection()
    add_editor(c)
    add_sprout_post(c, "sp1", IG_AAA)
    add_clickup_ticket(c, "T1", field_permalink=IG_AAA)  # already has a FIELD Live Link
    c.commit(); c.close()

    res = bank([cand("T1", "ig:AAA", IG_AAA)])
    assert res["stats"].get("skip_field_wins") == 1, res["stats"]
    assert len(comment_posts()) == 0, "field Live Link wins — no comment row banked"
    print("  ok: field Live Link wins — comment candidate skipped, no override")


def test_cross_ticket_abstain():
    reset_db()
    c = db.get_connection()
    add_editor(c, "ed")
    add_editor(c, "other")
    add_sprout_post(c, "sp1", IG_AAA)
    add_clickup_ticket(c, "T1", person="ed", field_permalink=IG_AAA)  # ig:AAA already lives on T1
    add_clickup_ticket(c, "T2", person="other")                      # different ticket, same permalink in a comment
    c.commit(); c.close()

    res = bank([cand("T2", "ig:AAA", IG_AAA)])
    assert res["stats"].get("skip_ambiguous") == 1, res["stats"]
    assert len(comment_posts()) == 0, "post_key already on another ticket -> abstain"
    assert ed_row("other")["linked_items"] == 0, "never auto-credit a second editor for one post"
    print("  ok: cross-ticket duplicate abstained — no second editor credited")


def test_no_cross_editor_leakage():
    reset_db()
    c = db.get_connection()
    add_editor(c, "ed")
    add_editor(c, "other")
    add_sprout_post(c, "spA", IG_AAA, impressions=500000)
    add_sprout_post(c, "spB", IG_BBB, impressions=200000)
    add_clickup_ticket(c, "TA", person="ed")
    add_clickup_ticket(c, "TB", person="other")
    c.commit(); c.close()

    bank([cand("TA", "ig:AAA", IG_AAA), cand("TB", "ig:BBB", IG_BBB)])
    ed, other = ed_row("ed"), ed_row("other")
    assert ed["linked_items"] == 1 and ed["impressions"] == 500000, ed
    assert other["linked_items"] == 1 and other["impressions"] == 200000, other
    print("  ok: each editor only gets their own banked post's metrics — no leakage")


def main() -> int:
    tests = [
        test_sprout_gated,
        test_coverage_lights_up_and_marked,
        test_idempotent,
        test_field_wins,
        test_cross_ticket_abstain,
        test_no_cross_editor_leakage,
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

"""Tests for the additive FB cascade persist (scripts/run_fb_orphans.py) — the blast-radius
guardrails that exist BECAUSE cmd_run's DROP-rebuild would destroy the 608 accept-stamps:

  * assert_disjoint re-checks collision = 0 and ABORTS if an FB orphan id already exists;
  * additive_insert uses an explicit-column INSERT of the 23 cascade columns ONLY, so the
    existing IG rows AND their accepted_by_user/accepted_at stamps are never touched and the
    new FB rows get NULL stamps.

No network. Run: ./.venv/bin/python tests/scripts/test_run_fb_orphans.py
"""
from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

from scripts import run_fb_orphans as fb  # noqa: E402


def _live_like_db():
    """A match_proposals shaped like the LIVE table: the 23 cascade columns + the two
    lazy-ALTERed stamp columns, seeded with one IG orphan whose rank-0 row carries a stamp."""
    conn = sqlite3.connect(":memory:"); conn.row_factory = sqlite3.Row
    cols = ", ".join(f"{c} TEXT" for c in fb.PROPOSAL_COLUMNS)
    conn.execute(f"CREATE TABLE match_proposals ({cols}, accepted_by_user TEXT, accepted_at TEXT, "
                 "PRIMARY KEY (orphan_content_id, candidate_media_id))")
    conn.execute("INSERT INTO match_proposals (orphan_content_id, candidate_media_id, rank, decision, "
                 "emb_top1, corroborated, tau, generated_at, accepted_by_user, accepted_at) "
                 "VALUES ('ig_orphan1','igA',0,'abstain',0,0,10,'t0','rafael@x.com','2026-06-15T00:00:00Z')")
    conn.execute("INSERT INTO match_proposals (orphan_content_id, candidate_media_id, rank, decision, "
                 "emb_top1, corroborated, tau, generated_at) "
                 "VALUES ('ig_orphan1','igB',1,'abstain',0,0,10,'t0')")
    conn.commit()
    return conn


def test_assert_disjoint_passes_and_aborts():
    conn = _live_like_db()
    assert fb.assert_disjoint(conn, ["fb_orphan1", "fb_orphan2"]) == 1  # 1 IG orphan present
    try:
        fb.assert_disjoint(conn, ["fb_orphan1", "ig_orphan1"])  # collision
        raised = False
    except SystemExit:
        raised = True
    assert raised, "must abort when an FB orphan id already exists in match_proposals"
    print("  ok: assert_disjoint returns on disjoint sets, aborts on collision")


def test_fold_forward_yields_unstamped_text_cases_only():
    """The text tier (run_title_orphans) coexistence contract: its unstamped rows
    yield to the visual cascade instead of deadlocking assert_disjoint; stamped
    text cases and visual-owned cases still abort."""
    conn = _live_like_db()
    # method column is lazy — a live-like table has it only after the text tier ran
    conn.execute("ALTER TABLE match_proposals ADD COLUMN method TEXT")
    conn.execute("INSERT INTO match_proposals (orphan_content_id, candidate_media_id, rank, "
                 "decision, method) VALUES ('fb_text1', 'm1', 0, 'match', 'text')")
    conn.execute("INSERT INTO match_proposals (orphan_content_id, candidate_media_id, rank, "
                 "decision, method, accepted_at) "
                 "VALUES ('fb_text_stamped', 'm2', 0, 'match', 'text', '2026-07-01')")
    conn.commit()

    foldable = fb.foldable_text_orphans(conn, ["fb_text1", "fb_text_stamped", "fb_new"])
    assert foldable == {"fb_text1"}, foldable  # stamped text case is NOT foldable
    # dry-run semantics: ignore= lets the assert pass without deleting
    fb.assert_disjoint(conn, ["fb_text1", "fb_new"], ignore=foldable)
    n = conn.execute("SELECT COUNT(*) FROM match_proposals "
                     "WHERE orphan_content_id='fb_text1'").fetchone()[0]
    assert n == 1, "dry-run must not delete"
    # apply semantics: fold deletes, assert then passes bare
    assert fb.fold_forward_text_rows(conn, foldable) == 1
    fb.assert_disjoint(conn, ["fb_text1", "fb_new"])
    # the stamped text case still aborts
    try:
        fb.assert_disjoint(conn, ["fb_text_stamped"])
        raised = False
    except SystemExit:
        raised = True
    assert raised, "an accept-stamped text case must still abort"
    # pre-text-tier table (no method column): no fold, no crash
    conn2 = _live_like_db()
    assert fb.foldable_text_orphans(conn2, ["anything"]) == set()

    # DRY-RUN collision mechanism (review finding): both tiers key FB candidates
    # by the same native_post_id, so a projected insert for a foldable orphan
    # PK-collides unless the fold is simulated on the copy first.
    conn3 = _live_like_db()
    conn3.execute("ALTER TABLE match_proposals ADD COLUMN method TEXT")
    conn3.execute("INSERT INTO match_proposals (orphan_content_id, candidate_media_id, rank, "
                  "decision, method) VALUES ('fb_textX', '55999999003_888', 0, 'match', 'text')")
    conn3.commit()
    projected = [("fb_textX", "55999999003_888", "facebook:888", 0,
                  None, None, None, 0, 0, "dry_run_projection", None, None,
                  "dry_run_projection", None, None, None, None, None,
                  None, None, None, 12, "2026-07-10T00:00:00+00:00")]
    try:
        fb.additive_insert(conn3, projected)
        collided = False
    except sqlite3.IntegrityError:
        collided = True
    assert collided, "without the fold, the projected insert must PK-collide (the bug)"
    assert fb.fold_forward_text_rows(conn3, {"fb_textX"}) == 1
    fb.additive_insert(conn3, projected)  # folds cleanly now
    print("  ok: fold-forward yields unstamped text cases; stamped/visual still abort; "
          "dry-run copy fold prevents the projected-insert PK collision")


def test_additive_insert_preserves_ig_rows_and_stamps():
    conn = _live_like_db()
    before = conn.execute("SELECT COUNT(*) FROM match_proposals").fetchone()[0]
    before_st = conn.execute("SELECT COUNT(*) FROM match_proposals WHERE accepted_at IS NOT NULL").fetchone()[0]
    manifest = [{"content_id": "fb_orphan1", "title": "[FB Reel] x", "asset_type": "video",
                 "candidates": [{"media_id": f"55999999003_{i}", "post_id": f"facebook:p:55999999003_{i}",
                                 "permalink": f"fb/{i}", "published_at": "2026-05-14T00:00:00Z",
                                 "format": "FACEBOOK_REEL"} for i in range(3)]}]
    rows = fb._projected_rows(manifest, "t1")
    fb.additive_insert(conn, rows); conn.commit()

    after = conn.execute("SELECT COUNT(*) FROM match_proposals").fetchone()[0]
    after_st = conn.execute("SELECT COUNT(*) FROM match_proposals WHERE accepted_at IS NOT NULL").fetchone()[0]
    assert after == before + 3, (before, after)
    assert after_st == before_st == 1, (before_st, after_st)
    # the original stamp is byte-for-byte intact
    stamp = conn.execute("SELECT accepted_by_user, accepted_at FROM match_proposals "
                         "WHERE orphan_content_id='ig_orphan1' AND candidate_media_id='igA'").fetchone()
    assert tuple(stamp) == ("rafael@x.com", "2026-06-15T00:00:00Z"), tuple(stamp)
    # new FB rows carry NULL stamps
    fbnull = conn.execute("SELECT COUNT(*) FROM match_proposals WHERE orphan_content_id='fb_orphan1' "
                          "AND accepted_at IS NULL AND accepted_by_user IS NULL").fetchone()[0]
    assert fbnull == 3, fbnull
    cols = [r[1] for r in conn.execute("PRAGMA table_info(match_proposals)")]
    assert "accepted_by_user" in cols and "accepted_at" in cols, cols
    print("  ok: additive insert adds FB rows; IG rows + 1 stamp + stamp columns all intact")


def test_projected_rows_shape():
    manifest = [{"content_id": "fb_orphan1", "title": "[FB BSU] y", "asset_type": "static",
                 "candidates": [{"media_id": f"55999999003_{i}", "post_id": f"p{i}",
                                 "permalink": f"fb/{i}", "published_at": "d", "format": "FACEBOOK_POST"}
                                for i in range(10)]}]
    rows = fb._projected_rows(manifest, "t1")
    assert len(rows) == fb.TOP_N, len(rows)               # capped at TOP_N=8
    assert all(len(r) == len(fb.PROPOSAL_COLUMNS) for r in rows)  # 23-tuple per row
    assert rows[0][fb.PROPOSAL_COLUMNS.index("decision")] == "dry_run_projection"
    assert [r[3] for r in rows] == list(range(fb.TOP_N))  # ranks 0..7
    print("  ok: projected rows = top-TOP_N per orphan, 23-col tuples, ranked")


def main() -> int:
    failed = 0
    for fn in (test_assert_disjoint_passes_and_aborts,
               test_fold_forward_yields_unstamped_text_cases_only,
               test_additive_insert_preserves_ig_rows_and_stamps,
               test_projected_rows_shape):
        try:
            fn()
        except AssertionError as exc:
            failed += 1; print(f"  FAIL: {fn.__name__}: {exc}")
        except Exception as exc:  # noqa: BLE001
            failed += 1; print(f"  ERROR: {fn.__name__}: {type(exc).__name__}: {exc}")
    print("\n" + "=" * 52)
    print("ALL PASSED" if not failed else f"{failed} TEST(S) FAILED")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())

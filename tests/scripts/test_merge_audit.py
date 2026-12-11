"""Tests for scripts/merge_audit.py — the hosted-audit pull-merge.

Proves: extraction is per-orphan (earliest stamp) and never errors on fresh
deployments (no table / no columns / no stamps); apply fills missing local
stamps onto every proposal row, resolves both-stamped conflicts by EARLIEST
accepted_at, warns (not fails) on orphans the local case set no longer has,
and is idempotent.

No network, no pytest. Run directly:
    ./.venv/bin/python tests/scripts/test_merge_audit.py
"""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

_TMP = Path(tempfile.mkdtemp(prefix="merge_audit_test_"))
os.environ["ATTRIBUTION_DB_PATH"] = str(_TMP / "t.db")

from db import db  # noqa: E402
from scripts.merge_audit import apply, extract  # noqa: E402
from scripts.run_orphans import SCHEMA  # noqa: E402


def reset_db():
    path = Path(os.environ["ATTRIBUTION_DB_PATH"])
    if path.exists():
        path.unlink()
    db.init_db()


def seed_proposals(conn, *, with_audit_cols=True):
    conn.execute(SCHEMA)
    base = dict(orphan_title="t", orphan_asset_type="video", tau=10,
                generated_at="2026-06-10T00:00:00Z", decision="match",
                accepted_by="phash", confidence="high", abstain_reason=None,
                phash_distance=0, cosine=0.9, hook_hit=None, emb_top1=1,
                corroborated=0, orphan_image=None, candidate_image=None,
                candidate_published_at=None, candidate_format=None,
                candidate_permalink=None)
    rows = [
        dict(base, orphan_content_id="o1", candidate_media_id="111",
             candidate_post_id="p111", rank=0, matched_candidate_id="111"),
        dict(base, orphan_content_id="o1", candidate_media_id="112",
             candidate_post_id="p112", rank=1, matched_candidate_id="111"),
        dict(base, orphan_content_id="o2", candidate_media_id="221",
             candidate_post_id="p221", rank=0, matched_candidate_id="221"),
    ]
    cols = list(rows[0].keys())
    for r in rows:
        conn.execute(f"INSERT INTO match_proposals ({','.join(cols)}) "
                     f"VALUES ({','.join('?' * len(cols))})", [r[c] for c in cols])
    if with_audit_cols:
        for col in ("accepted_by_user TEXT", "accepted_at TEXT"):
            conn.execute(f"ALTER TABLE match_proposals ADD COLUMN {col}")
    conn.commit()


def test_extract_fresh_deployment_shapes():
    reset_db()
    conn = db.get_connection()
    assert extract(conn) == [], "no table -> empty, never an error"
    seed_proposals(conn, with_audit_cols=False)
    assert extract(conn) == [], "no audit columns (pre-first-accept) -> empty"
    conn.execute("DROP TABLE match_proposals")
    conn.commit()
    seed_proposals(conn, with_audit_cols=True)
    assert extract(conn) == [], "columns but no stamps -> empty"
    conn.close()
    print("  ok: extract is [] on every fresh-deployment shape")


def test_extract_dedups_per_orphan_earliest():
    reset_db()
    conn = db.get_connection()
    seed_proposals(conn)
    # rank rows carry duplicate stamps; one row got a LATER re-stamp
    conn.execute("UPDATE match_proposals SET accepted_by_user='a@x.com', "
                 "accepted_at='2026-06-11T10:00:00Z' WHERE orphan_content_id='o1'")
    conn.execute("UPDATE match_proposals SET accepted_at='2026-06-11T12:00:00Z' "
                 "WHERE orphan_content_id='o1' AND rank=1")
    conn.commit()
    out = extract(conn)
    assert out == [{"orphan_content_id": "o1", "accepted_by_user": "a@x.com",
                    "accepted_at": "2026-06-11T10:00:00Z"}], out
    conn.close()
    print("  ok: extract -> one record per orphan, earliest stamp wins")


def test_apply_fills_conflicts_and_unknowns():
    reset_db()
    conn = db.get_connection()
    seed_proposals(conn)
    # o2 already stamped locally EARLIER than the hosted copy
    conn.execute("UPDATE match_proposals SET accepted_by_user='local@x.com', "
                 "accepted_at='2026-06-11T08:00:00Z' WHERE orphan_content_id='o2'")
    conn.commit()
    stamps = [
        {"orphan_content_id": "o1", "accepted_by_user": "hosted@x.com",
         "accepted_at": "2026-06-11T09:00:00Z"},                       # local NULL -> fills
        {"orphan_content_id": "o2", "accepted_by_user": "hosted@x.com",
         "accepted_at": "2026-06-11T11:00:00Z"},                       # later -> local kept
        {"orphan_content_id": "gone", "accepted_by_user": "hosted@x.com",
         "accepted_at": "2026-06-11T09:00:00Z"},                       # unknown -> warned
    ]
    s = apply(conn, stamps)
    assert s == {"received": 3, "filled": 1, "hosted_won": 0,
                 "local_kept": 1, "unknown_orphan": 1}, s
    rows = conn.execute("SELECT accepted_by_user, accepted_at FROM match_proposals "
                        "WHERE orphan_content_id='o1'").fetchall()
    assert all(r["accepted_by_user"] == "hosted@x.com" for r in rows), \
        "every proposal row of the orphan gets the stamp"
    by2, = conn.execute("SELECT DISTINCT accepted_by_user FROM match_proposals "
                        "WHERE orphan_content_id='o2'").fetchone()
    assert by2 == "local@x.com", "earlier local stamp must survive"

    # hosted EARLIER than local -> hosted wins
    s2 = apply(conn, [{"orphan_content_id": "o2", "accepted_by_user": "first@x.com",
                       "accepted_at": "2026-06-11T07:00:00Z"}])
    assert s2["hosted_won"] == 1, s2
    by2b, = conn.execute("SELECT DISTINCT accepted_by_user FROM match_proposals "
                         "WHERE orphan_content_id='o2'").fetchone()
    assert by2b == "first@x.com"

    # idempotent: re-applying the same stamps changes nothing
    s3 = apply(conn, stamps)
    assert s3["filled"] == 0 and s3["hosted_won"] == 0 and s3["local_kept"] == 2, s3
    conn.close()
    print("  ok: apply fills / earliest-wins / warns unknowns / idempotent")


def test_apply_migrates_columns_on_pre_audit_local():
    reset_db()
    conn = db.get_connection()
    seed_proposals(conn, with_audit_cols=False)  # local DB predates the audit
    s = apply(conn, [{"orphan_content_id": "o1", "accepted_by_user": "h@x.com",
                      "accepted_at": "2026-06-11T09:00:00Z"}])
    assert s["filled"] == 1, s
    at, = conn.execute("SELECT DISTINCT accepted_at FROM match_proposals "
                       "WHERE orphan_content_id='o1'").fetchone()
    assert at == "2026-06-11T09:00:00Z"
    conn.close()
    print("  ok: apply lazily migrates the audit columns on a pre-audit local DB")


def main() -> int:
    tests = [
        test_extract_fresh_deployment_shapes,
        test_extract_dedups_per_orphan_earliest,
        test_apply_fills_conflicts_and_unknowns,
        test_apply_migrates_columns_on_pre_audit_local,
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

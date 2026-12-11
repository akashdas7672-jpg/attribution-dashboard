"""Tests for web/credit.py's 4th tier — 'automated' (the auto_credit gotcha fix).

No network, no pytest. Run directly:
    ./.venv/bin/python tests/web/test_credit_automated.py

Without this tier, a post credited ONLY by ingest/auto_credit.py (method='automated_rule')
would resolve to None → "Unattributed" on post-detail / Review-Queue. The tier must:
  1. RESOLVE such a credit with via='automated' (so Larry/Perplexity show, not "Unattributed").
  2. Be LAST — a real human assignee on the same content always outranks the automated rule.
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

_TMP = tempfile.mkdtemp(prefix="credit_auto_test_")
os.environ["ATTRIBUTION_DB_PATH"] = str(Path(_TMP) / "test.db")

from db import db  # noqa: E402
from web import credit  # noqa: E402

NOW = "2026-06-29T00:00:00+00:00"


def reset_db():
    path = Path(os.environ["ATTRIBUTION_DB_PATH"])
    for suffix in ("", "-wal", "-shm"):
        p = Path(str(path) + suffix)
        if p.exists():
            p.unlink()
    db.init_db()


def _person(conn, pid, name, automated=0):
    conn.execute(
        "INSERT INTO people (person_id, display_name, active, first_seen, is_automated) "
        "VALUES (?, ?, 1, ?, ?)", (pid, name, NOW, automated))


def _content(conn, cid):
    conn.execute("INSERT INTO content (content_id, title, pipeline, origin) VALUES (?, 't', 'alt', 'sprout')", (cid,))


def _credit(conn, cid, pid, role, method):
    conn.execute(
        "INSERT INTO credits (content_id, person_id, role, source, attribution_method) "
        "VALUES (?, ?, ?, 'automated', ?)", (cid, pid, role, method))


def test_automated_credit_resolves():
    reset_db()
    conn = db.get_connection()
    try:
        _person(conn, "larry", "Larry", automated=1)
        _content(conn, "sprout:1")
        _credit(conn, "sprout:1", "larry", "editor", "automated_rule")
        conn.commit()
        ec = credit.resolve_editor_credit(conn, ["sprout:1"])
        assert ec is not None, "automated credit must resolve (not Unattributed)"
        assert ec["via"] == "automated", ec["via"]
        assert ec["label"] == "automated", ec["label"]
        assert ec["names"] == ["Larry"], ec["names"]
    finally:
        conn.close()
    print("  ok: an automated_rule credit resolves via='automated' (Larry shows, not Unattributed)")


def test_assignee_outranks_automated():
    reset_db()
    conn = db.get_connection()
    try:
        _person(conn, "larry", "Larry", automated=1)
        _person(conn, "corey.knight", "Corey Knight", automated=0)
        _content(conn, "clickup:9")
        # same content credited by BOTH a real assignee and the automated rule
        _credit(conn, "clickup:9", "corey.knight", "editor", "assignee")
        _credit(conn, "clickup:9", "larry", "editor", "automated_rule")
        conn.commit()
        ec = credit.resolve_editor_credit(conn, ["clickup:9"])
        assert ec is not None and ec["via"] == "assignee", ec
        assert ec["names"] == ["Corey Knight"], ec["names"]  # human wins; automated is last
    finally:
        conn.close()
    print("  ok: a real assignee outranks the automated tier (human wins)")


def main() -> int:
    tests = [test_automated_credit_resolves, test_assignee_outranks_automated]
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

"""Synthetic-fixture verification for ingest/kliper.py.

No network, no pytest. Run directly:
    ./.venv/bin/python tests/ingest/test_kliper.py

Uses a temp DB via ATTRIBUTION_DB_PATH so the real attribution.db is untouched,
and a fake KliperClient that serves canned pages by cursor so the REAL pagination
+ incremental-stop logic is exercised. Covers:
  1. a sprout record  -> sprout_post_id populated, metrics_source='sprout'
  2. a publer record  -> publer_post_id populated, metrics_source='publer'
  3. cursor pagination across 2 pages (page 2 fetched via ?cursor=)
  4. incremental stop-on-seen (a pre-stored kliper id halts paging)
"""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

# Make project root importable and force a temp DB BEFORE importing db/kliper.
ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

_TMP = tempfile.mkdtemp(prefix="kliper_test_")
os.environ["ATTRIBUTION_DB_PATH"] = str(Path(_TMP) / "test_attribution.db")
os.environ.setdefault("KLIPER_API_BASE", "https://example.invalid/api/v1")
os.environ.setdefault("KLIPER_X_API_KEY", "test-key")

from db import db  # noqa: E402
from ingest import kliper  # noqa: E402


# --------------------------------------------------------------------------- #
# Fixtures
# --------------------------------------------------------------------------- #
def sprout_record(i: int) -> dict:
    return {
        "id": 2700 + i,
        "kliper_id": f"spr_{2700 + i}",
        "provider": "sprout",
        "platform": "youtube",
        "account_name": "Businessman Shorts",
        "platform_post_id": f"270000{i}",
        "sprout_message_id": f"270000{i}",
        "source_drive_file_id": f"DRIVEFILE{i:04d}AAAAAAAAAAAAAA",
        "source_url": f"https://drive.google.com/file/d/DRIVEFILE{i:04d}/view",
        "scheduled_at_iso": "2026-06-04T15:00:00Z",
        "status": "scheduled",
        "approved_by_user": 1,
        "clip_hook": f"Hook number {i}",
        "created_at": 1780584165.85,
    }


def publer_record(i: int) -> dict:
    return {
        "id": 3700 + i,
        "kliper_id": f"pub_{3700 + i}",
        "provider": "publer",
        "platform": "tiktok",
        "account_name": "Alt TikTok",
        "platform_post_id": f"pblr-{i}",
        "source_drive_file_id": f"PUBDRIVE{i:04d}BBBBBBBBBBBBBBBB",
        "source_url": f"https://drive.google.com/file/d/PUBDRIVE{i:04d}/view",
        "scheduled_at_iso": "2026-06-03T12:00:00Z",
        "status": "scheduled",
        "approved_by_user": 2,
        "clip_filename": f"clip {i}.mp4",
        "created_at": 1780484165.10,
    }


class FakeKliperClient(kliper.KliperClient):
    """Drop-in client that serves canned pages by cursor instead of hitting HTTP.

    `pages` is a list of (records, next_cursor). The fake `_get` validates that
    the run follows the cursor chain: page 0 is served with no cursor param, each
    subsequent page only when the matching ?cursor= is sent.
    """

    def __init__(self, pages):
        self._pages = pages
        self._cursor_to_index = {}
        for idx, (_records, next_cursor) in enumerate(pages):
            if next_cursor:
                self._cursor_to_index[next_cursor] = idx + 1
        self.calls = []  # record (cursor, limit) per fetch for assertions

    def _get(self, path, params=None):  # noqa: D401 - test override
        params = params or {}
        assert path == "/posts", f"unexpected path {path}"
        assert params.get("limit") == str(kliper.PAGE_LIMIT), params
        cursor = params.get("cursor")
        self.calls.append(cursor)
        index = 0 if cursor is None else self._cursor_to_index[cursor]
        records, next_cursor = self._pages[index]
        return {"ok": True, "count": len(records), "next_cursor": next_cursor, "posts": records}


# --------------------------------------------------------------------------- #
# Assertions helpers
# --------------------------------------------------------------------------- #
def fetch_one(table_query, params=()):
    conn = db.get_connection()
    try:
        row = conn.execute(table_query, params).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def count(query, params=()):
    conn = db.get_connection()
    try:
        return conn.execute(query, params).fetchone()[0]
    finally:
        conn.close()


def reset_db():
    """Fresh temp DB for each scenario."""
    path = Path(os.environ["ATTRIBUTION_DB_PATH"])
    if path.exists():
        path.unlink()
    db.init_db()


# --------------------------------------------------------------------------- #
# Scenarios
# --------------------------------------------------------------------------- #
def test_sprout_and_publer_mapping():
    reset_db()
    client = FakeKliperClient([([sprout_record(1), publer_record(1)], None)])
    rc = kliper.run(client=client)
    assert rc == 0

    spr = fetch_one("SELECT * FROM posts WHERE kliper_clip_id = ?", ("spr_2701",))
    assert spr is not None, "sprout post not written"
    assert spr["post_id"] == "youtube:2700001"
    assert spr["handle"] == "Businessman Shorts"
    assert spr["handle_type"] == "alt"
    assert spr["sprout_post_id"] == "2700001"
    assert spr["publer_post_id"] is None
    assert spr["metrics_source"] == "sprout"
    assert spr["native_post_id"] == "2700001"
    assert spr["kliper_approved_by"] == 1
    assert spr["published_at"] == "2026-06-04T15:00:00Z"

    pub = fetch_one("SELECT * FROM posts WHERE kliper_clip_id = ?", ("pub_3701",))
    assert pub is not None, "publer post not written"
    assert pub["post_id"] == "tiktok:pblr-1"
    assert pub["publer_post_id"] == "pblr-1"
    assert pub["sprout_post_id"] is None
    assert pub["metrics_source"] == "publer"
    assert pub["kliper_approved_by"] == 2

    # content rows keyed on the Drive file id, pipeline='alt', origin='kliper'.
    c = fetch_one("SELECT * FROM content WHERE content_id = ?", ("DRIVEFILE0001AAAAAAAAAAAAAA",))
    assert c is not None and c["pipeline"] == "alt" and c["origin"] == "kliper"
    assert c["source_drive_file_id"] == "DRIVEFILE0001AAAAAAAAAAAAAA"
    assert c["source_drive_url"].startswith("https://drive.google.com/")

    # No editor credit created by this ingester (drive.py owns that).
    assert count("SELECT COUNT(*) FROM credits") == 0
    print("  ok: sprout + publer mapping, content keys, no credits")


def test_cursor_pagination_two_pages():
    reset_db()
    pages = [
        ([sprout_record(1), sprout_record(2)], "CURSOR_P2"),
        ([publer_record(3), publer_record(4)], None),
    ]
    client = FakeKliperClient(pages)
    rc = kliper.run(client=client)
    assert rc == 0

    # All four records across both pages were written.
    assert count("SELECT COUNT(*) FROM posts") == 4
    # The run followed the cursor chain: first fetch no cursor, second with it.
    assert client.calls == [None, "CURSOR_P2"], client.calls
    print("  ok: pagination across 2 pages, cursor followed (calls=%r)" % (client.calls,))


def test_incremental_stop_on_seen():
    reset_db()
    # Pre-store one kliper id as already-ingested.
    page1 = [sprout_record(1), sprout_record(2)]  # spr_2701, spr_2702
    page2 = [sprout_record(3), sprout_record(4)]  # spr_2703, spr_2704
    seed_client = FakeKliperClient([(page1, "C2"), (page2, None)])
    kliper.run(client=seed_client)  # full ingest of all 4
    assert count("SELECT COUNT(*) FROM posts") == 4

    # Now a NEW feed whose newest record (spr_2705) is unseen, followed by an
    # already-stored one (spr_2702). Incremental should stop at spr_2702 and
    # never fetch page 2.
    new_page1 = [sprout_record(5), sprout_record(2)]  # spr_2705 (new), spr_2702 (seen)
    new_page2 = [sprout_record(6)]                     # must NOT be fetched
    inc_client = FakeKliperClient([(new_page1, "C2b"), (new_page2, None)])
    kliper.run(client=inc_client)

    # spr_2705 got written; spr_2706 (page 2) did not — paging stopped early.
    assert fetch_one("SELECT post_id FROM posts WHERE kliper_clip_id = ?", ("spr_2705",)) is not None
    assert fetch_one("SELECT post_id FROM posts WHERE kliper_clip_id = ?", ("spr_2706",)) is None
    assert inc_client.calls == [None], "page 2 should not have been fetched: %r" % (inc_client.calls,)
    assert count("SELECT COUNT(*) FROM posts") == 5  # 4 + the one new record
    print("  ok: incremental stop-on-seen halted paging before page 2")


def test_full_flag_repages_past_seen():
    reset_db()
    seed = FakeKliperClient([([sprout_record(1)], None)])
    kliper.run(client=seed)
    # With --full, the same already-seen id must NOT stop the run.
    full_client = FakeKliperClient([([sprout_record(1), sprout_record(2)], None)])
    kliper.run(full=True, client=full_client)
    assert count("SELECT COUNT(*) FROM posts") == 2  # spr_2701 (upsert) + spr_2702
    print("  ok: --full re-pages past already-seen ids")


def test_dry_run_writes_nothing():
    reset_db()
    before = count("SELECT COUNT(*) FROM posts")
    client = FakeKliperClient([([sprout_record(1), publer_record(1)], None)])
    kliper.run(dry_run=True, client=client)
    after = count("SELECT COUNT(*) FROM posts")
    assert before == after == 0, "dry-run wrote rows"
    print("  ok: dry-run wrote nothing")


def main() -> int:
    tests = [
        test_sprout_and_publer_mapping,
        test_cursor_pagination_two_pages,
        test_incremental_stop_on_seen,
        test_full_flag_repages_past_seen,
        test_dry_run_writes_nothing,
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
    print("\n" + ("=" * 50))
    print("ALL PASSED" if not failed else f"{failed} TEST(S) FAILED")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())

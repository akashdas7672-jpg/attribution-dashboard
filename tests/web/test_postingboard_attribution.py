"""Tests for the posting board's PER-POST override (web/registry.py x
post_attribution — the shared-channel splitter's ownership-lens surface).

Semantics under test: a post whose scheduler is known per-post attributes to
THAT person (via='post') and is EXCLUDED from channel ownership, so a shared
channel's co-owners stop double-crediting it; posts the splitter could not
attribute (person_id NULL buckets, or no attribution row at all) flow through
ownership exactly as before; a person with NO ownership rows still appears via
per-post attribution (Julia); and a pre-migration DB (no post_attribution
table) serves the original ownership-only query verbatim.
    ./.venv/bin/python tests/web/test_postingboard_attribution.py
"""
from __future__ import annotations

import os
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

os.environ["ATTRIBUTION_DB_PATH"] = str(Path(tempfile.mkdtemp(prefix="board_attr_")) / "t.db")
os.environ["USAGE_DB_PATH"] = str(Path(tempfile.mkdtemp(prefix="usage_iso_")) / "usage.db")
for var in ("SESSION_SECRET", "GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_SECRET",
            "GOOGLE_REDIRECT_URI", "RAILWAY_ENVIRONMENT"):
    os.environ.pop(var, None)

from fastapi.testclient import TestClient  # noqa: E402

from db import db  # noqa: E402
from web.api import app  # noqa: E402
from web.deck import _week_label, _week_start  # noqa: E402

client = TestClient(app)

TODAY = datetime.now(timezone.utc).date()
WS = _week_start(TODAY)
CUR = _week_label(TODAY)
NOW = "2026-07-09T00:00:00Z"

POSTS = [
    # (post_id, attributed person or None, method)
    ("p_court", "corey.knight", "publer_seat"),
    ("p_sig", "perplexity-computers", "signature"),
    ("p_jul", "julia.fenn", "publer_seat"),   # Julia owns NO channel
    ("p_resid", None, None),                     # no attribution row at all
    ("p_surf", None, "unmapped_seat"),           # surfaced -> falls to ownership
]


def _setup(with_attribution: bool = True) -> None:
    db.init_db()
    conn = db.get_connection()
    try:
        for t in ("post_attribution", "channel_ownership", "channels",
                  "post_metrics", "posts", "people"):
            conn.execute(f"DELETE FROM {t}")
        for pid, name, auto in (("corey.knight", "Corey Knight", 0),
                                ("perplexity-computers", "Perplexity Computers", 1),
                                ("julia.fenn", "Julia Fenn", 0)):
            conn.execute("INSERT INTO people (person_id, display_name, active, "
                         "is_automated) VALUES (?,?,1,?)", (pid, name, auto))
        # ONE shared channel: FVVE FB, co-owned by Corey + Perplexity (open)
        conn.execute("INSERT INTO channels (channel_id, display_name, platform, handle, "
                     "kind) VALUES ('facebook:fvve', 'FVVE', 'facebook', 'FVVE', 'handle')")
        for owner in ("corey.knight", "perplexity-computers"):
            conn.execute("INSERT INTO channel_ownership (channel_id, person_id, "
                         "effective_from, effective_to) VALUES ('facebook:fvve', ?, "
                         "'2026-06-01', NULL)", (owner,))
        for post_id, person, method in POSTS:
            conn.execute("INSERT INTO posts (post_id, platform, handle, source, "
                         "published_at, post_format) VALUES (?, 'facebook', 'FVVE', "
                         "'sprout', ?, 'FACEBOOK_POST')",
                         (post_id, f"{WS}T12:00:00Z"))
            conn.execute("INSERT INTO post_metrics (post_id, captured_at, source_system, "
                         "impressions, views) VALUES (?,?, 'sprout', 100, 100)",
                         (post_id, f"{WS}T13:00:00Z"))
            if with_attribution and method:
                conn.execute("INSERT INTO post_attribution (post_id, content_id, "
                             "person_id, method, signature_hit, classified_at) "
                             "VALUES (?, NULL, ?, ?, 0, ?)",
                             (post_id, person, method, NOW))
        conn.commit()
    finally:
        conn.close()


def _board():
    r = client.get("/api/postingboard?weeks=4")
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["ready"] is True
    return {row["person_id"]: row for row in d["rows"]}


def test_per_post_override_splits_the_shared_channel():
    _setup()
    by = _board()
    # Corey: her own post + the residual + the surfaced post (ownership
    # fallback covers what the splitter couldn't attribute) = 3
    assert by["corey.knight"]["weeks"][CUR]["posts"] == 3, by["corey.knight"]
    # Perplexity: the signature post + residual + surfaced = 3 — NOT all 5
    assert by["perplexity-computers"]["weeks"][CUR]["posts"] == 3, by["perplexity-computers"]
    # Julia appears purely via per-post attribution (no ownership rows)
    assert by["julia.fenn"]["weeks"][CUR]["posts"] == 1, by.get("julia.fenn")
    # impressions stay honest (100 per post)
    assert by["julia.fenn"]["weeks"][CUR]["impressions"] == 100
    print("  ok: per-post override splits the shared channel (3/3/1, not 5/5/0)")


def test_drawer_marks_via_post():
    _setup()
    r = client.get("/api/postingboard/julia.fenn?weeks=4")
    assert r.status_code == 200, r.text
    handles = r.json()["handles"]
    assert len(handles) == 1 and handles[0]["via"] == "post", handles
    assert handles[0]["handle"] == "FVVE"
    print("  ok: drill-down marks per-post attribution via='post'")


def test_no_attribution_table_serves_original_query():
    _setup()
    conn = db.get_connection()
    try:
        conn.execute("DROP TABLE post_attribution")
        conn.commit()
    finally:
        conn.close()
    by = _board()
    # original co-ownership behavior: both owners get ALL 5; Julia absent
    assert by["corey.knight"]["weeks"][CUR]["posts"] == 5, by["corey.knight"]
    assert by["perplexity-computers"]["weeks"][CUR]["posts"] == 5
    assert "julia.fenn" not in by
    print("  ok: pre-migration DB (no table) serves the ownership-only query verbatim")


def main() -> int:
    tests = [test_per_post_override_splits_the_shared_channel,
             test_drawer_marks_via_post,
             test_no_attribution_table_serves_original_query]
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

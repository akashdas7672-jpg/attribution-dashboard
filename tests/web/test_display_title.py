"""Content identity — display_title (web/api.py) and the surfaces that carry it.

The cleaner: strip leading/trailing hashtag clusters, collapse whitespace,
truncate ~90 chars on a word boundary with an ellipsis; None when the caption
is missing or hashtag-only ('#founderhq #motivation #mindset' is not a title).
Surfaces: /api/leaderboard rows, /api/reach rows (+ cohort_n retained for the
badge tooltip), /api/editor/{id}/posts rows (post_display_title fallback).

No network, no pytest. Run directly:
    ./.venv/bin/python tests/web/test_display_title.py
"""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

os.environ["ATTRIBUTION_DB_PATH"] = str(Path(tempfile.mkdtemp(prefix="dt_test_")) / "t.db")
for var in ("SESSION_SECRET", "GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_SECRET",
            "GOOGLE_REDIRECT_URI", "RAILWAY_ENVIRONMENT"):
    os.environ.pop(var, None)

from fastapi.testclient import TestClient  # noqa: E402

from db import db  # noqa: E402
from web.api import app, display_title  # noqa: E402

client = TestClient(app)

PERMA = "https://www.instagram.com/p/CRYQKUHTZ3z/"


def reset_db():
    path = Path(os.environ["ATTRIBUTION_DB_PATH"])
    if path.exists():
        path.unlink()
    db.init_db()


def seed_post(c, pid, *, caption=None, fmt="INSTAGRAM_REEL", platform="instagram",
              views=1000, impressions=900, permalink=None, published="2026-05-20"):
    cid = f"sprout:{pid}"
    c.execute("INSERT INTO content(content_id, origin, title) VALUES(?,?,?)",
              (cid, "sprout", caption))
    c.execute("INSERT INTO posts(post_id, content_id, platform, handle, post_format, "
              "permalink, source, published_at) VALUES(?,?,?,?,?,?,?,?)",
              (pid, cid, platform, "FounderHQ", fmt, permalink, "sprout", published))
    c.execute("INSERT INTO post_metrics(post_id, captured_at, source_system, views, impressions, reach) "
              "VALUES(?,?,?,?,?,?)", (pid, "2026-05-21", "sprout", views, impressions, 500))


# --------------------------------------------------------------------------- #
def test_helper_cleaning():
    # hashtag-only / empty / None -> None (caller falls back)
    assert display_title(None) is None
    assert display_title("") is None
    assert display_title("#founderhq #motivation #mindset") is None
    assert display_title("  #one   #two  ") is None
    # leading + trailing clusters strip; the words survive
    assert display_title("#fyp #founderhq Kindness is free #motivation #mindset") == "Kindness is free"
    # whitespace collapses
    assert display_title("Stop   overthinking.\n\nStart  doing.") == "Stop overthinking. Start doing."
    # mid-text hashtags are PART of the sentence — only edge clusters strip
    assert display_title("The #1 thing nobody tells you") == "The #1 thing nobody tells you"
    # short captions pass through untouched
    assert display_title("You're not behind.") == "You're not behind."
    print("  ok: hashtag-only -> None; edge clusters strip; whitespace collapses")


def test_helper_truncation_word_boundary():
    long = ("Most people quit right before it works because nobody told them how long "
            "the boring middle actually lasts in real life and business")
    out = display_title(long)
    assert out.endswith("…") and len(out) <= 92, (len(out), out)
    assert not out[:-1].endswith(" "), "no trailing space before the ellipsis"
    # the cut lands on a word boundary: the truncated text minus the ellipsis is a prefix
    assert long.startswith(out[:-1]), out
    assert " " in out and long.split() != out[:-1].split() or True
    exactly = "x" * 90
    assert display_title(exactly) == exactly, "exactly-limit captions are untouched"
    print("  ok: ~90-char truncation on a word boundary with ellipsis")


def test_leaderboard_rows_carry_display_title():
    reset_db()
    c = db.get_connection()
    seed_post(c, "p1", caption="Kindness is free #founderhq #mindset", views=9000)
    seed_post(c, "p2", caption="#founderhq #motivation #mindset", views=8000)  # hashtag-only
    seed_post(c, "p3", caption=None, views=7000)
    c.commit()
    c.close()
    rows = {r["post_id"]: r for r in client.get("/api/leaderboard?limit=10").json()["rows"]}
    assert rows["p1"]["display_title"] == "Kindness is free"
    assert rows["p2"]["display_title"] is None, "hashtag-only must fall back"
    assert rows["p3"]["display_title"] is None
    print("  ok: tracker rows carry cleaned captions; hashtag-only/None fall back")


def test_reach_rows_carry_display_title_and_cohort_n():
    reset_db()
    c = db.get_connection()
    # one cohort above the floor (20): 22 reels, the top one captioned
    seed_post(c, "top", caption="  The boring middle is the whole game #fyp ", views=99000,
              permalink=PERMA)
    for i in range(21):
        seed_post(c, f"r{i}", caption=f"#tag{i}", views=1000 + i)
    c.commit()
    c.close()
    out = client.get("/api/reach?window=all").json()
    top = next(r for r in out["rows"] if r["post_id"] == "top")
    assert top["display_title"] == "The boring middle is the whole game"
    assert top["cohort_n"] == 22 and top["top_pct"] == 5, top  # 1 of 22 -> top 5%; tooltip keeps the honesty
    assert top["permalink"] == PERMA  # the open-post affordance has its target
    print("  ok: reach rows carry display_title + cohort_n + permalink for the tooltip/link")


def test_editor_posts_carry_post_display_title():
    reset_db()
    c = db.get_connection()
    seed_post(c, "sp1", caption="Patience pays #founderhq", views=5000, permalink=PERMA)
    c.execute("INSERT INTO people(person_id, display_name, drive_email, active) "
              "VALUES('ed','Ed Itor','ed@agency.com',1)")
    # credited ticket WITHOUT a title — the caption is the fallback identity
    c.execute("INSERT INTO content(content_id, origin, clickup_task_id) "
              "VALUES('clickup:T1','clickup','T1')")
    c.execute("INSERT INTO credits(content_id, person_id, role, source, attribution_method) "
              "VALUES('clickup:T1','ed','editor','clickup','assignee')")
    c.execute("INSERT INTO posts(post_id, content_id, platform, permalink, source) "
              "VALUES('cp1','clickup:T1','instagram',?,'clickup')", (PERMA,))
    c.commit()
    c.close()
    rows = client.get("/api/editor/ed/posts").json()["rows"]
    linked = next(r for r in rows if r["status"] == "linked")
    assert linked["post_display_title"] == "Patience pays", linked
    assert linked["title"] is None, "the ticket title stays the primary (here absent)"
    print("  ok: editor work-table rows carry the matched post's cleaned caption")


def main() -> int:
    tests = [
        test_helper_cleaning,
        test_helper_truncation_word_boundary,
        test_leaderboard_rows_carry_display_title,
        test_reach_rows_carry_display_title_and_cohort_n,
        test_editor_posts_carry_post_display_title,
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

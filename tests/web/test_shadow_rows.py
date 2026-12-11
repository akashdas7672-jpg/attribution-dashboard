"""A post is counted ONCE, however many rows carry it.

Run: ./.venv/bin/python tests/web/test_shadow_rows.py

THE MEASUREMENT THIS EXISTS FOR (production, 2026-09-25). On TikTok over 30
days /api/leaderboard returned 200 rows covering 135 distinct permalinks — 65
appearing TWICE, once under A.I.R.'s handle name and once under Sprout's:

    founderhq   FounderHQ(TM)   120 posts   9,903,098
    FounderHQ   (no brand)    121 posts   9,826,462

Same permalink, two rows, both counted. Every aggregate double-counted the main
accounts and Channels showed 56 rows for ~28 real channels.

The rows are legal: uq_posts_post_key_metric_src allows one metric-bearing row
per post_key, and ingest/sprout._upsert_post honours that by writing its row
WITHOUT a key when A.I.R. already holds one. That keeps the INDEX legal; it does
not remove the row, and nothing filtered it on read.

So the read side now applies the same rule the write side does: the key holder
is the post, a keyless row for the same permalink is its shadow.
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

_TMP = tempfile.mkdtemp(prefix="shadow_")
os.environ["ATTRIBUTION_DB_PATH"] = str(Path(_TMP) / "t.db")

from db import db  # noqa: E402
from web import api  # noqa: E402

CAP = "2026-06-08T00:00:00+00:00"
LINK = "https://www.tiktok.com/@founderhq/video/7199999999999999013"
FAILS: list[str] = []


def check(name: str, got, want) -> None:
    if got != want:
        FAILS.append(f"{name}: got {got!r}, want {want!r}")


def seed(rows):
    path = Path(os.environ["ATTRIBUTION_DB_PATH"])
    for sfx in ("", "-wal", "-shm"):
        f = Path(str(path) + sfx)
        if f.exists():
            f.unlink()
    db.init_db()
    c = db.get_connection()
    for pid, handle, brand, source, permalink, key, views in rows:
        c.execute(
            "INSERT INTO posts(post_id, content_id, platform, handle, handle_type, brand, "
            "portfolio, post_format, source, permalink, post_key, published_at) "
            "VALUES(?, NULL, 'tiktok', ?, 'main', ?, 'FounderHQ', 'TIKTOK_VIDEO', ?, ?, ?, ?)",
            (pid, handle, brand, source, permalink, key, "2026-06-05T12:00:00+00:00"))
        c.execute("INSERT INTO post_metrics(post_id, captured_at, source_system, views) "
                  "VALUES(?, ?, ?, ?)", (pid, CAP, "air" if source == "air" else "sprout", views))
    c.commit(); c.close()


# The production shape: A.I.R. holds the key, Sprout's row is keyless.
PAIR = [
    ("tiktok:air:700", "founderhq", "FounderHQ™", "air", LINK, "tt:7199999999999999013", 9_903_098),
    ("tiktok:sprout:700", "FounderHQ", None, "sprout", LINK, None, 9_826_462),
]


def test_a_shadow_is_not_a_second_post():
    seed(PAIR)
    lb = api.leaderboard(platform=None, format=None, start=None, end=None,
                         include_replies=False, limit=50)
    check("one row, not two", lb["count"], 1)
    check("the KEY HOLDER survives", lb["rows"][0]["post_id"], "tiktok:air:700")
    check("A.I.R.'s number, not Sprout's", lb["rows"][0]["views"], 9_903_098)
    print("  ok: two rows for one permalink count once — the key holder wins")


def test_channels_shows_one_channel_not_two():
    seed(PAIR)
    ch = api.channels(platform=None, format=None, start=None, end=None,
                      include_replies=False, limit=200)
    check("one channel", ch["count"], 1)
    check("A.I.R.'s handle name", ch["rows"][0]["handle"], "founderhq")
    check("and its brand", ch["rows"][0]["brand"], "FounderHQ™")
    check("posts counted once", ch["rows"][0]["posts"], 1)
    print("  ok: Channels shows the A.I.R.-named channel once, correctly branded")


def test_totals_are_not_doubled():
    seed(PAIR)
    sp = api.split(platform=None, format=None, start=None, end=None, include_replies=False)
    t = sp["tiers"]["founder_main"]
    check("posts not doubled", t["posts"], 1)
    check("views not summed across the pair", t["total_views"], 9_903_098)
    print("  ok: Overview totals count the post once")


def test_a_keyless_row_with_no_holder_still_counts():
    """The rule must not become 'drop every keyless row'. A post nobody else
    holds is a real post — that is the 645-row Pulse-only population, which
    includes A.I.R.'s long-form YouTube gap."""
    seed([("tiktok:sprout:900", "FounderHQ", None, "sprout",
           "https://www.tiktok.com/@founderhq/video/LONE", None, 5_000)])
    lb = api.leaderboard(platform=None, format=None, start=None, end=None,
                         include_replies=False, limit=50)
    check("the lone row survives", lb["count"], 1)
    check("with its views", lb["rows"][0]["views"], 5_000)
    print("  ok: a keyless row nobody shadows is still a post")


def test_a_clickup_link_row_does_not_shadow_a_post():
    """ClickUp rows share a permalink with the post ON PURPOSE — that pairing is
    the editor-coverage join. A ClickUp row holding the key must not delete the
    Sprout post it is linked to."""
    seed([("clickup:1", "FounderHQ", None, "clickup", LINK, "tt:7199999999999999013", None),
          ("tiktok:sprout:700", "FounderHQ", None, "sprout", LINK, None, 9_826_462)])
    lb = api.leaderboard(platform=None, format=None, start=None, end=None,
                         include_replies=False, limit=50)
    ids = {r["post_id"] for r in lb["rows"]}
    check("the sprout post survives", "tiktok:sprout:700" in ids, True)
    print("  ok: a ClickUp link row is not a shadow — it is the coverage join")


# --------------------------------------------------------------------------- #
# CHANNEL IDENTITY — added 2026-09-26 after the Channels tab showed @founderhq
# twice on TikTok, the second copy "unregistered".
CASE_SPLIT = [
    # A.I.R. writes the platform username and brands it.
    ("tiktok:air:1", "founderhq", "FounderHQ™", "air",
     "https://www.tiktok.com/@founderhq/video/1", "tt:1", 10_000_000),
    # Sprout writes a DISPLAY name — different casing, no brand.
    ("tiktok:sprout:2", "FounderHQ", None, "sprout",
     "https://www.tiktok.com/@founderhq/video/2", "tt:2", 2_900_000),
    # Same handle string, but this post has no brand stamped yet.
    ("tiktok:air:3", "founderhq", None, "air",
     "https://www.tiktok.com/@founderhq/video/3", "tt:3", 100_000),
    # A whitespace-only handle rendered as a blank row with real posts behind it.
    ("tiktok:air:4", "   ", None, "air",
     "https://www.tiktok.com/@x/video/4", "tt:4", 50_000),
]


def test_one_account_is_one_channel_whatever_the_casing():
    """THE BUG ON SCREEN. Channels showed:
        1  @founderhq   FOUNDERHQ        116 posts   10M
        2  @FounderHQ   unregistered    55 posts  2.9M
    Two causes, both here. The query grouped by (platform, handle, BRAND,
    portfolio), so one account split the moment some of its posts carried
    A.I.R.'s brand and some did not; and `handle` is case-sensitive, while
    A.I.R. writes the platform username and Sprout a display name.
    Identity is (platform, handle) case-folded, and nothing else.
    """
    seed(CASE_SPLIT)
    ch = api.channels(platform=None, format=None, start=None, end=None,
                      include_replies=False, limit=200)
    tt = [r for r in ch["rows"] if r["platform"] == "tiktok"]
    check("one channel, not three", len(tt), 1)
    check("all its posts counted once", tt[0]["posts"], 3)
    check("views summed across the casings", tt[0]["total_views"], 13_000_000)
    # A branded post brands the CHANNEL — brand belongs to the handle, not a post.
    check("no longer 'unregistered'", tt[0]["brand"], "FounderHQ™")
    print("  ok: one account is one channel — casing and partial branding cannot split it")


def test_a_blank_handle_is_not_a_channel():
    seed(CASE_SPLIT)
    ch = api.channels(platform=None, format=None, start=None, end=None,
                      include_replies=False, limit=200)
    check("no whitespace-only row", [r for r in ch["rows"] if not (r["handle"] or "").strip()], [])
    print("  ok: a whitespace-only handle is not rendered as a channel")


def test_split_and_channels_agree_on_the_count():
    """The Overview's "N channels" sub-label and the Channels row count are the
    same number BY CONSTRUCTION — they must use the identical identity rule."""
    seed(CASE_SPLIT)
    ch = api.channels(platform=None, format=None, start=None, end=None,
                      include_replies=False, limit=200)
    sp = api.split(platform=None, format=None, start=None, end=None, include_replies=False)
    tiers = sum(t["handles"] for t in sp["tiers"].values())
    check("split channel count == channels rows", tiers, ch["count"])
    print("  ok: /api/split and /api/channels count channels identically")


if __name__ == "__main__":
    for fn in (test_one_account_is_one_channel_whatever_the_casing,
               test_a_blank_handle_is_not_a_channel,
               test_split_and_channels_agree_on_the_count,
               test_a_shadow_is_not_a_second_post,
               test_channels_shows_one_channel_not_two,
               test_totals_are_not_doubled,
               test_a_keyless_row_with_no_holder_still_counts,
               test_a_clickup_link_row_does_not_shadow_a_post):
        fn()
    if FAILS:
        print("\nFAIL\n  " + "\n  ".join(FAILS))
        sys.exit(1)
    print("\nPASS")

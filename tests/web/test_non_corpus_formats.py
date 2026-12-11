"""Formats A.I.R.'s corpus does not contain are excluded UNCONDITIONALLY.

Run: ./.venv/bin/python tests/web/test_non_corpus_formats.py

THE MISDIAGNOSIS THIS PREVENTS (2026-09-25). The re-key plan reported 1,835
unmatched rows for the main Instagram handle and I read that as "A.I.R. is
missing 1,835 flagship posts". It was not: 1,823 of them are Instagram STORIES,
which A.I.R. excludes by design and Sprout reports. The arithmetic repeats on
the next handle down — Team FounderHQ's gap was 223 and its story count is 223,
exactly.

Two things made a format-scope difference look like a coverage gap:
  * the re-key diagnostic surfaces only three examples per handle, and all three
    happened to come from the nine non-story reels on that handle;
  * /api/diag/air-coverage — which compares every one of A.I.R.'s ~149k rows by
    key — put Pulse-only at 262 across ALL platforms, a number that cannot
    coexist with a 1,835-post gap, and the two were never reconciled.

So: stories and ads are held out of every panel, with NO toggle. A toggle would
mean a view could always be put back into a state A.I.R. cannot be reconciled
against, which is the whole failure mode.
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

_TMP = tempfile.mkdtemp(prefix="noncorpus_test_")
os.environ["ATTRIBUTION_DB_PATH"] = str(Path(_TMP) / "test.db")

from db import db  # noqa: E402
from web import api  # noqa: E402

CAP = "2026-06-08T00:00:00+00:00"

# (post_id, platform, format, views) — one row per format that matters here.
SEED = [
    ("keep1", "instagram", "INSTAGRAM_REEL", 5000),
    ("keep2", "instagram", "INSTAGRAM_MEDIA", 4000),
    ("keep3", "facebook", "FACEBOOK_POST", 3000),
    ("reply", "x", "TWITTER_REPLY", 2000),        # excluded, but TOGGLEABLE
    ("story", "instagram", "INSTAGRAM_STORY", 9_000_000),   # never, at any size
    ("ad", "facebook", "FACEBOOK_AD", 8_000_000),           # never
]

FAILS: list[str] = []


def check(name: str, got, want) -> None:
    if got != want:
        FAILS.append(f"{name}: got {got!r}, want {want!r}")


def seed() -> None:
    path = Path(os.environ["ATTRIBUTION_DB_PATH"])
    for sfx in ("", "-wal", "-shm"):
        p = Path(str(path) + sfx)
        if p.exists():
            p.unlink()
    db.init_db()
    conn = db.get_connection()
    for pid, plat, fmt, views in SEED:
        conn.execute(
            "INSERT INTO posts(post_id, content_id, platform, handle, handle_type, brand, "
            "portfolio, post_format, source, published_at) "
            "VALUES(?, NULL, ?, 'founderhq', 'main', 'FounderHQ™', 'FounderHQ', ?, 'air', ?)",
            (pid, plat, fmt, "2026-06-05T12:00:00+00:00"))
        conn.execute("INSERT INTO post_metrics(post_id, captured_at, source_system, views, impressions) "
                     "VALUES(?, ?, 'air', ?, ?)", (pid, CAP, views, views))
    conn.commit()
    conn.close()


def _ids(**kw):
    d = api.leaderboard(platform=None, format=None, start=None, end=None,
                        include_replies=False, limit=50, **kw)
    return {r["post_id"] for r in d["rows"]}


def test_stories_and_ads_never_appear():
    seed()
    ids = _ids()
    check("stories are out", "story" in ids, False)
    check("ads are out", "ad" in ids, False)
    check("real posts stay", {"keep1", "keep2", "keep3"} <= ids, True)
    print("  ok: stories and ads never appear, however large their numbers")


def test_the_replies_toggle_does_not_bring_them_back():
    seed()
    d = api.leaderboard(platform=None, format=None, start=None, end=None,
                        include_replies=True, limit=50)
    ids = {r["post_id"] for r in d["rows"]}
    # The toggle is for conversational formats and DOES restore those...
    check("the toggle restores replies", "reply" in ids, True)
    # ...but there is no toggle for a format A.I.R. does not have.
    check("stories stay out", "story" in ids, False)
    check("ads stay out", "ad" in ids, False)
    print("  ok: include_replies restores replies and nothing else — no escape hatch")


def test_asking_for_the_format_directly_returns_nothing():
    seed()
    for fmt in api.NON_CORPUS_FORMATS:
        d = api.leaderboard(platform=None, format=fmt, start=None, end=None,
                            include_replies=True, limit=50)
        check(f"explicit ?format={fmt}", d["rows"], [])
    print("  ok: naming the format explicitly still returns nothing")


def test_they_are_absent_from_every_panel_not_just_one():
    seed()
    ch = api.channels(platform=None, format=None, start=None, end=None,
                      include_replies=False, limit=200)
    # Every seeded row is the same handle; the story's 9M would dominate views.
    total = sum(r["total_views"] for r in ch["rows"])
    check("channels exclude them", total, 5000 + 4000 + 3000)
    sp = api.split(platform=None, format=None, start=None, end=None, include_replies=False)
    check("split excludes them", sp["tiers"]["founder_main"]["posts"], 3)
    print("  ok: channels and split agree — one exclusion, applied in the shared filter")


def test_the_list_is_what_air_actually_lacks():
    # Measured against A.I.R. on 2026-09-25: zero stories (its IG vocabulary is
    # reel/image/video/carousel across 38,785 rows) and zero ads.
    check("the two measured formats", sorted(api.NON_CORPUS_FORMATS),
          ["FACEBOOK_AD", "INSTAGRAM_STORY"])
    # These must stay disjoint: one is a toggle, the other is not, and merging
    # them would quietly give stories an escape hatch.
    check("disjoint from the toggleable set",
          set(api.NON_CORPUS_FORMATS) & set(api.EXCLUDED_FORMATS), set())
    print("  ok: the list holds only formats measured absent from A.I.R., and is disjoint from the toggle")


if __name__ == "__main__":
    for fn in (test_stories_and_ads_never_appear,
               test_the_replies_toggle_does_not_bring_them_back,
               test_asking_for_the_format_directly_returns_nothing,
               test_they_are_absent_from_every_panel_not_just_one,
               test_the_list_is_what_air_actually_lacks):
        fn()
    if FAILS:
        print("\nFAIL\n  " + "\n  ".join(FAILS))
        sys.exit(1)
    print("\nPASS")

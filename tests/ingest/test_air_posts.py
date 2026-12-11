"""A.I.R.-as-post-source (ingest/air_posts.py) — dedup AND vocabulary contracts.

No network, no Postgres, no pytest. Run directly:
    ./.venv/bin/python tests/ingest/test_air_posts.py

`_fetch_air_rows` is stubbed, so this exercises everything downstream of the
A.I.R. read: platform mapping, the vocabulary translation, keying, the
resolve-before-insert pass, the caption-carrying content row, and the refusals
that keep the posts table honest.

TWO CLAIMS UNDER TEST.

1. DEDUP. Promoting A.I.R. from a metrics overlay to a post SOURCE cannot
   double-count. A Sprout post_id is built from Sprout's own guid, which A.I.R.
   does not have — so `ON CONFLICT(post_id)` is blind to the fact that an A.I.R.
   row and a Sprout row are the same post. `posts.post_key` closes that.

2. VOCABULARY. A row that lands but cannot be SEEN is worth nothing. A.I.R. says
   `post_type='reel'` and `entity_code='founderhq_main'`; every candidate query in
   this repo filters on `post_format='INSTAGRAM_REEL'` and a main-property
   predicate. Copying a row across without translating it produces a corpus that
   exists and does nothing — the failure air_meta.py already had once. So the
   translation is pinned here, not left to a comment.

Proves:
  1. OFF BY DEFAULT for WRITES — but a dry run still counts, because you have to
     look before you decide.
  2. A.I.R. rows we ALREADY hold under another source are skipped, even when the
     URL is spelled differently (/reel/ vs /p/, tracking params).
  3. Genuinely new A.I.R. rows are inserted, keyed, and carry their caption.
  4. post_type -> post_format translation, INCLUDING permalink-first: a /reel/
     URL beats a generic post_type, because A.I.R.'s post_type is itself derived.
  5. entity_code -> handle_type, with UNKNOWN staying NULL rather than being
     demoted to 'alt' (a row of unknown provenance must not be silently sorted).
  6. UNKEYABLE rows are DECLINED, never inserted.
  7. Column drift is LOUD: a missing REQUIRED column raises; a missing EXPECTED
     column is reported in the stats instead of silently NULLing every row.
  8. Re-running is idempotent.
  9. The unique index is a real backstop.
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

_TMP = tempfile.mkdtemp(prefix="air_posts_test_")
os.environ["ATTRIBUTION_DB_PATH"] = str(Path(_TMP) / "test.db")
os.environ["AIR_DATABASE_URL"] = "postgres://stub/never-dialled"

from db import db  # noqa: E402
from ingest import air_posts  # noqa: E402
from web.post_key import post_key  # noqa: E402

FAILED = 0


def check(name, got, want):
    global FAILED
    ok = got == want
    if not ok:
        FAILED += 1
    print(f"  {'ok' if ok else 'FAIL'}: {name}" + ("" if ok else f" — got {got!r}, want {want!r}"))


# The same real IG post Sprout already gave us, spelled a different way.
SPROUT_URL = "https://www.instagram.com/p/AAAAAAAAAAA/"
AIR_SAME = "https://instagram.com/reel/AAAAAAAAAAA/?igsh=tracking"
AIR_NEW = "https://www.instagram.com/p/NNNNNNNNNNN/"
AIR_REEL = "https://www.instagram.com/reel/RRRRRRRRRRR/"
AIR_FB = "https://www.facebook.com/founderhq/videos/1234567890/"
AIR_ALT = "https://www.instagram.com/p/VVVVVVVVVVV/"
AIR_WL = "https://www.instagram.com/p/WWWWWWWWWWW/"
AIR_OPAQUE = "https://www.facebook.com/permalink/pfbid0sea/"

AIR_ROWS = [
    {"platform": "IG", "post_id": "111", "post_url": AIR_SAME,
     "published_at": "2025-06-01 12:00:00", "handle": "founderhq",
     "entity_code": "FV", "post_type": "reel", "caption": "already held",
     "brand_name": "FounderHQ\u2122", "air_brand_id": 8170, "portfolio_name": "FounderHQ"},
    {"platform": "IG", "post_id": "999", "post_url": AIR_NEW,
     "published_at": "2025-07-04 09:00:00", "handle": "founderhq",
     "entity_code": "FV", "post_type": "carousel",
     "brand_name": "FounderHQ\u2122", "air_brand_id": 8170, "portfolio_name": "FounderHQ",
     "caption": "the caption that makes this row worth having"},
    # post_type says the generic 'post'; the URL says /reel/. The URL wins.
    {"platform": "IG", "post_id": "888", "post_url": AIR_REEL,
     "published_at": "2025-07-05 09:00:00", "handle": "founderhq",
     "entity_code": "FV", "post_type": "post", "caption": "reel by url",
     "brand_name": "FV Unofficial", "air_brand_id": 8169, "portfolio_name": "FounderHQ"},
    {"platform": "FB", "post_id": "777", "post_url": AIR_FB,
     "published_at": "2025-08-01 09:00:00", "handle": "founderhq",
     "entity_code": "FV", "post_type": "video", "caption": "fb video",
     "brand_name": "FounderHQ\u2122", "air_brand_id": 8170, "portfolio_name": "FounderHQ"},
    # The clips account — must be classified 'alt', not folded into the flagship.
    {"platform": "IG", "post_id": "666", "post_url": AIR_ALT,
     "published_at": "2025-08-02 09:00:00", "handle": "FounderHQ Video Experience",
     "entity_code": "FV", "post_type": "reel", "caption": "clips",
     "brand_name": "FV Experience", "air_brand_id": 8167, "portfolio_name": "FounderHQ"},
    # A DIFFERENT BRAND entirely — Willow Market. Keyable and insertable, but it
    # must never read as a FounderHQ candidate: 51% of the real corpus is this shape.
    {"platform": "IG", "post_id": "333", "post_url": AIR_WL,
     "published_at": "2025-08-02 10:00:00", "handle": "willowmarket",
     "entity_code": "WL", "post_type": "reel", "caption": "not founder",
     # no air_brand_id on purpose: exercises the id-absent path.
     "brand_name": "Willow Market", "portfolio_name": "Willow Market"},
    {"platform": "FB", "post_id": "555", "post_url": AIR_OPAQUE,
     "published_at": "2025-08-03 09:00:00", "handle": "founderhq",
     "entity_code": "FV", "post_type": "post", "caption": "opaque",
     "brand_name": "FounderHQ\u2122", "air_brand_id": 8170, "portfolio_name": "FounderHQ"},
    {"platform": "SNAPCHAT", "post_id": "444", "post_url": "https://snap.example/x",
     "published_at": "2025-08-04 09:00:00", "handle": "?",
     "entity_code": "FV", "post_type": "post", "caption": "unknown platform",
     "brand_name": "FounderHQ\u2122", "air_brand_id": 8170, "portfolio_name": "FounderHQ"},
]

_MISSING: list = []
air_posts._fetch_air_rows = lambda dsn, since: (list(AIR_ROWS), list(_MISSING))  # noqa: SLF001

db.init_db()
conn = db.get_connection()
conn.execute(
    "INSERT INTO content (content_id, title, pipeline, origin) VALUES ('sprout:111','held','main','sprout')"
)
conn.execute(
    "INSERT INTO posts (post_id, content_id, platform, permalink, post_key, source, published_at)"
    " VALUES ('instagram:guid111','sprout:111','instagram', ?, ?, 'sprout','2025-06-01T12:00:00Z')",
    (SPROUT_URL, post_key(SPROUT_URL)),
)
conn.commit()
conn.close()


def count(sql, *args):
    c = db.get_connection()
    try:
        return c.execute(sql, args).fetchone()[0]
    finally:
        c.close()


def one(sql, *args):
    c = db.get_connection()
    try:
        r = c.execute(sql, args).fetchone()
        return None if r is None else r[0]
    finally:
        c.close()


print("the translation table, in isolation:")
check("IG reel -> INSTAGRAM_REEL",
      air_posts._post_format("instagram", "reel", AIR_NEW), "INSTAGRAM_REEL")
check("IG carousel -> INSTAGRAM_MEDIA",
      air_posts._post_format("instagram", "carousel", AIR_NEW), "INSTAGRAM_MEDIA")
check("IG image -> INSTAGRAM_MEDIA",
      air_posts._post_format("instagram", "image", AIR_NEW), "INSTAGRAM_MEDIA")
check("IG feed video IS a reel (A.I.R.'s own rule)",
      air_posts._post_format("instagram", "video", AIR_NEW), "INSTAGRAM_REEL")
check("a /reel/ URL beats a generic post_type",
      air_posts._post_format("instagram", "post", AIR_REEL), "INSTAGRAM_REEL")
check("FB /reel/ URL -> FACEBOOK_REEL",
      air_posts._post_format("facebook", "post", "https://facebook.com/reel/1/"), "FACEBOOK_REEL")
check("FB video -> FACEBOOK_POST (Sprout's umbrella)",
      air_posts._post_format("facebook", "video", AIR_FB), "FACEBOOK_POST")
check("unknown post_type falls back to the platform default",
      air_posts._post_format("tiktok", "wat", "https://tiktok.com/@x/video/1"), "TIKTOK_VIDEO")
check("no post_type at all still yields a format",
      air_posts._post_format("youtube", None, "https://youtu.be/abc"), "YOUTUBE_VIDEO")
check("IG story translates to INSTAGRAM_STORY — so the cascades' story exclusion\n"
      "        keeps working instead of stories arriving disguised as feed media",
      air_posts._post_format("instagram", "story", AIR_NEW), "INSTAGRAM_STORY")

print()
print("drift in the format map surfaces as a number, not a shrug:")
_seen = set()
check("an unmapped IG post_type still yields a usable default",
      air_posts._post_format("instagram", "brandnewthing", AIR_NEW, _seen), "INSTAGRAM_MEDIA")
check("...and is RECORDED so the map can be extended",
      sorted(_seen), ["instagram:brandnewthing"])
_seen2 = set()
air_posts._post_format("tiktok", "whatever", "https://tiktok.com/@x/video/1", _seen2)
check("single-format platforms are not reported as drift (would be noise)",
      sorted(_seen2), [])

print()
print("handle -> handle_type, through the app's OWN flagship rule:")
check("the flagship is 'main'", air_posts._handle_type("founderhq"), "main")
check("case-insensitive", air_posts._handle_type("FOUNDERHQ"), "main")
check("the clips account is 'alt'", air_posts._handle_type("FounderHQ Video Experience"), "alt")
check("a localized variant is 'alt' even though it contains 'founderhq'",
      air_posts._handle_type("founderhqespanol"), "alt")
check("UNKNOWN stays NULL — never silently demoted to 'alt'",
      air_posts._handle_type(None), None)
check("empty string is also unknown, not 'alt'", air_posts._handle_type("  "), None)
check("it IS web.handles.is_flagship, not a second copy of the rule",
      air_posts._handle_type.__module__ and air_posts.is_flagship is
      __import__("web.handles", fromlist=["is_flagship"]).is_flagship, True)

print()
print("entity_code -> BRAND scope (2-3 char codes, NOT an account tier):")
check("the FounderHQ brand code", air_posts._is_fv_brand("FV"), True)
check("case-insensitive", air_posts._is_fv_brand("fv"), True)
check("Willow Market is a different brand", air_posts._is_fv_brand("WL"), False)
check("AgencyFund is a different brand", air_posts._is_fv_brand("VF"), False)
check("no brand recorded is NOT the FounderHQ brand", air_posts._is_fv_brand(None), False)
check("the stale 'founderhq_main' value is NOT a brand code — pinning the\n"
      "        correction so nobody restores it from A.I.R.'s outdated DDL comment",
      air_posts._is_fv_brand("founderhq_main"), False)

print()
print("off by default:")
os.environ.pop("AIR_POSTS_ENABLED", None)
check("a dry run still COUNTS while writes are disabled — the flag gates writes,\n"
      "        not measurement (you have to look before you decide)",
      air_posts.run(dry_run=True)["skipped"], None)
check("and the dry run wrote nothing",
      count("SELECT COUNT(*) FROM posts WHERE source='air'"), 0)
check("disabled run is a no-op", air_posts.run()["skipped"], "AIR_POSTS_ENABLED is not set")
check("wrote nothing while disabled", count("SELECT COUNT(*) FROM posts WHERE source='air'"), 0)

print()
print("enabled — resolve before insert:")
os.environ["AIR_POSTS_ENABLED"] = "1"
check("both spellings reduce to one key", post_key(SPROUT_URL), post_key(AIR_SAME))
stats = air_posts.run()
check("enabled run inserts the four in-portfolio posts — Willow Market is a\n        DIFFERENT BUSINESS and is declined outright, not merely outranked",
      stats["inserted"], 4)
check("the already-held post did NOT duplicate",
      count("SELECT COUNT(*) FROM posts WHERE post_key=?", post_key(SPROUT_URL)), 1)
check("it is still the SPROUT row that survives",
      count("SELECT COUNT(*) FROM posts WHERE post_key=? AND source='sprout'", post_key(SPROUT_URL)), 1)

print()
print("what actually landed on the row — the part the matcher reads:")
check("carousel translated to INSTAGRAM_MEDIA",
      one("SELECT post_format FROM posts WHERE post_key=?", post_key(AIR_NEW)), "INSTAGRAM_MEDIA")
check("the /reel/ URL row translated to INSTAGRAM_REEL",
      one("SELECT post_format FROM posts WHERE post_key=?", post_key(AIR_REEL)), "INSTAGRAM_REEL")
check("the FB video row translated to FACEBOOK_POST",
      one("SELECT post_format FROM posts WHERE post_key=?", post_key(AIR_FB)), "FACEBOOK_POST")
check("flagship rows are stamped handle_type='main'",
      one("SELECT handle_type FROM posts WHERE post_key=?", post_key(AIR_NEW)), "main")
check("the clips account is stamped 'main' — FV MAIN fuses FounderHQ\u2122 (8170)\n"
      "        with FV Experience (8167), matching web/api.py:MAIN_HANDLES, which\n"
      "        already folds the clips account in (api.py:84)",
      one("SELECT handle_type FROM posts WHERE post_key=?", post_key(AIR_ALT)), "main")
check("but a NON-flagship FounderHQ brand is still alt — FV Unofficial is inside\n"
      "        the portfolio and gets ingested, it just is not the flagship tier.\n"
      "        The HANDLE on this row is 'founderhq', which the handle rule calls\n"
      "        main: BRAND OUTRANKS HANDLE, which is what _tier_from_brand is for",
      one("SELECT handle_type FROM posts WHERE post_key=?", post_key(AIR_REEL)), "alt")
check("the taxonomy rides on the row, not just the tier",
      one("SELECT brand FROM posts WHERE post_key=?", post_key(AIR_REEL)), "FV Unofficial")
check("...with its portfolio",
      one("SELECT portfolio FROM posts WHERE post_key=?", post_key(AIR_REEL)), "FounderHQ")

print()
print("PORTFOLIO is the insert scope — all brands, all platforms, one business:")
check("in-portfolio rows counted", stats["in_portfolio"], 4)
check("a different portfolio is DECLINED, not merely outranked",
      stats["out_of_portfolio"], 1)
check("Willow Market never landed", count("SELECT COUNT(*) FROM posts WHERE portfolio='Willow Market'"), 0)
check("every FounderHQ brand is welcome, flagship or not",
      sorted(stats["by_brand"]),
      ["FV Experience", "FV Unofficial", "FounderHQ\u2122", "Willow Market"])
check("the portfolio being scoped is stated in the payload",
      stats["portfolio"], "founderhq")
check("A.I.R.'s own handle string is preserved verbatim, not rewritten",
      one("SELECT handle FROM posts WHERE post_key=?", post_key(AIR_ALT)),
      "FounderHQ Video Experience")
check("native id retained for future joins",
      count("SELECT COUNT(*) FROM posts WHERE source='air' AND native_post_id='999'"), 1)
check("the caption rides on the companion content row",
      one("SELECT c.title FROM posts p JOIN content c ON c.content_id=p.content_id"
          " WHERE p.post_key=?", post_key(AIR_NEW)),
      "the caption that makes this row worth having")
check("the shell row is pipeline='alt' like sprout.py's — a caption carrier is\n"
      "        NOT a ticket, and 'main' would drop 29k rows into the ticket pipeline",
      one("SELECT c.pipeline FROM posts p JOIN content c ON c.content_id=p.content_id"
          " WHERE p.post_key=?", post_key(AIR_NEW)), "alt")
check("no A.I.R. shell claims the main pipeline",
      count("SELECT COUNT(*) FROM content WHERE origin='air' AND pipeline='main'"), 0)
check("and none of them carry a date_done, so the deck coverage DENOMINATOR\n"
      "        (deck.py:901 counts content by date_done with no origin filter) is untouched",
      count("SELECT COUNT(*) FROM content WHERE origin='air' AND date_done IS NOT NULL"), 0)

print()
print("the stats breakdown is what sizes the decision:")
check("flagship-account rows counted per platform",
      stats["main_by_platform"], {"instagram": 2, "facebook": 1})
check("neither the clips account nor Willow Market is in the flagship count",
      sum(stats["main_by_platform"].values()), 3)

print()
print("brand and account are SEPARATE axes — the correction this PR is about:")
check("FounderHQ BRAND includes the clips account (same brand, different account)",
      stats["fv_brand_by_platform"], {"instagram": 3, "facebook": 1})
check("Willow Market never reaches the brand count — it is declined by PORTFOLIO",
      sum(stats["fv_brand_by_platform"].values()), 4)
check("the INTERSECTION is what sizes the insert scope: FounderHQ brand AND flagship",
      stats["fv_main_by_platform"], {"instagram": 2, "facebook": 1})
check("brand breakdown is normalised lowercase", stats["by_entity_code"], {"fv": 4})
check("handle breakdown is verbatim, so a spelling we did not expect is VISIBLE\n"
      "        rather than silently bucketed",
      stats["by_handle"],
      {"founderhq": 3, "FounderHQ Video Experience": 1})
check("brand/handle pairs, for reading the two axes together",
      stats["by_brand_handle"],
      {"fv/founderhq": 3, "fv/FounderHQ Video Experience": 1})
check("the FounderHQ brand code is stated in the payload, so a rename on A.I.R.'s\n"
      "        side shows up next to a suddenly-empty brand count",
      stats["fv_brand_codes"], ["fv"])
check("handle_type breakdown — FV Unofficial is a FounderHQ-portfolio brand but\n        NOT the flagship tier, so it is alt",
      stats["by_handle_type"], {"main": 3, "alt": 1})
check("post_format breakdown",
      stats["by_post_format"],
      {"INSTAGRAM_MEDIA": 1, "INSTAGRAM_REEL": 2, "FACEBOOK_POST": 1})
check("breakdowns describe the WOULD-INSERT set, not the whole read",
      sum(stats["by_platform"].values()), stats["inserted"])
check("nothing in the fixture is unmapped", stats["unmapped_post_types"], [])


print()
print("refusals — what must NOT be written:")
check("the opaque pfbid row was declined",
      count("SELECT COUNT(*) FROM posts WHERE permalink=?", AIR_OPAQUE), 0)
check("the unknown platform was declined",
      count("SELECT COUNT(*) FROM posts WHERE platform='SNAPCHAT'"), 0)
check("exactly four air rows exist in total",
      count("SELECT COUNT(*) FROM posts WHERE source='air'"), 4)

print()
print("column drift is LOUD, not silent:")
_MISSING[:] = ["post_type", "entity_code"]
drift = air_posts.run(dry_run=True)
check("a missing EXPECTED column is reported in the stats",
      drift["air_columns_missing"], ["post_type", "entity_code"])
check("_REQUIRED is the set that must never be absent",
      air_posts._REQUIRED, ("platform", "post_id", "post_url"))
check("post_type and entity_code are EXPECTED (reported, not fatal)",
      set(air_posts._EXPECTED) >= {"post_type", "entity_code"}, True)
_MISSING[:] = []

print()
print("idempotent — a second pass writes nothing new:")
check("re-run inserts nothing", air_posts.run()["inserted"], 0)
check("still exactly four air rows", count("SELECT COUNT(*) FROM posts WHERE source='air'"), 4)
check("still exactly one row for the shared key",
      count("SELECT COUNT(*) FROM posts WHERE post_key=?", post_key(SPROUT_URL)), 1)

print()
print("the unique index is a real backstop, not decoration:")
import sqlite3  # noqa: E402

raised = None
_c = db.get_connection()
try:
    _c.execute(
        "INSERT INTO posts (post_id, platform, permalink, post_key, source)"
        " VALUES ('instagram:air:forced','instagram', ?, ?, 'air')",
        (AIR_SAME, post_key(AIR_SAME)),
    )
    _c.commit()
except sqlite3.IntegrityError as exc:
    raised = str(exc)
    _c.rollback()
finally:
    _c.close()
check("a forced duplicate is refused by the database", raised is not None, True)

print()
print("BRAND -> TIER, keyed on the id first — the bug PR #89 shipped:")
check("A.I.R.'s trademark mark normalises away", air_posts._norm_brand("FounderHQ\u2122"), "founderhq")
check("so do parentheses", air_posts._norm_brand("FounderHQ (Official)"), "founderhq official")
check("case and runs of whitespace collapse", air_posts._norm_brand("  FV   EXPERIENCE "), "fv experience")
check("None is empty, not a match candidate", air_posts._norm_brand(None), "")
check("the flagship brand id is main", air_posts._tier_from_brand("FounderHQ\u2122", "x", 8170), "main")
check("the Experience brand id is main", air_posts._tier_from_brand("FV Experience", "x", 8167), "main")
check("FV Unofficial's id is alt", air_posts._tier_from_brand("FV Unofficial", "founderhq", 8169), "alt")
check("THE ID BEATS A RENAME — this is the whole reason the id is read at all:\n"
      "        A.I.R. can call brand 8170 anything it likes and the tier holds",
      air_posts._tier_from_brand("Some Brand New Name", "notaflagship", 8170), "main")
check("no id? the normalised NAME still resolves it",
      air_posts._tier_from_brand("FounderHQ\u2122", "notaflagship", None), "main")
check("FV International resolves by name alone, and it is alt",
      air_posts._tier_from_brand("FV International", "founderhqarabic", None), "alt")
check("A.I.R.'s dead template string still resolves, defensively",
      air_posts._tier_from_brand("FounderHQ (Official)", "x", None), "main")

_unknown: dict = {}
_t = air_posts._tier_from_brand("Brand We Have Never Seen", "founderhq", 4242, _unknown)
check("an UNRECOGNISED in-portfolio brand is not silently called 'alt' — it falls\n"
      "        back to the handle rule, which here says main",
      _t, "main")
check("...and it is RECORDED, with its id, so the rename is visible",
      list(_unknown), ["Brand We Have Never Seen (id=4242)"])
check("a non-numeric id degrades to the name path rather than raising",
      air_posts._tier_from_brand("FV Experience", "x", "not-an-int"), "main")

print()
print("the pre-flight is the gate that would have caught PR #89 before it wrote:")
check("it counts every IN-PORTFOLIO row READ, not the would-insert slice —\n"
      "        the scope is stated in the key name so the number cannot mean two things",
      stats["tier_preflight"], {"in_portfolio_rows_read": 7, "would_tier_main": 6})
check("a fixture whose brands all resolve reports no drift", stats["tier_drift"], [])
check("and no unknown brands", stats["unknown_portfolio_brands"], {})

_saved_ids, _saved_names = air_posts.FV_MAIN_BRAND_IDS, air_posts.FV_MAIN_BRANDS
try:
    # Exactly the PR #89 failure mode: the constants name no live brand.
    air_posts.FV_MAIN_BRAND_IDS = ()
    air_posts.FV_MAIN_BRANDS = ("brand-that-does-not-exist",)
    _blind = air_posts.run(dry_run=True)
finally:
    air_posts.FV_MAIN_BRAND_IDS, air_posts.FV_MAIN_BRANDS = _saved_ids, _saved_names
check("the brands the blanked MAIN lists no longer cover are reported as\n"
      "        unrecognised — FV Unofficial still resolves, because FV_ALT_BRAND_IDS\n"
      "        was left intact and 'alt' is a real answer, not a fallback",
      sorted(_blind["unknown_portfolio_brands"]),
      ["FV Experience (id=8167)", "FounderHQ\u2122 (id=8170)"])
check("...and the drift is stated", len(_blind["tier_drift"]) >= 1, True)
check("BUT the run is not wiped out: the handle fallback rescues the 4 rows whose\n"
      "        handle is the flagship itself. PR #89 returned 'alt' for anything it did\n"
      "        not recognise, which is why a wrong constant looked like a healthy run",
      _blind["tier_preflight"], {"in_portfolio_rows_read": 7, "would_tier_main": 4})

_saved_ids, _saved_names = air_posts.FV_MAIN_BRAND_IDS, air_posts.FV_MAIN_BRANDS
_saved_ht = air_posts._handle_type
_before_refuse = count("SELECT COUNT(*) FROM posts")
try:
    # Now BOTH lines of defence fail — no brand resolves and no handle is the
    # flagship. Zero 'main' in a portfolio built around a flagship property is
    # not a small corpus, it is a broken mapping.
    air_posts.FV_MAIN_BRAND_IDS = ()
    air_posts.FV_MAIN_BRANDS = ("brand-that-does-not-exist",)
    air_posts._handle_type = lambda h: ("alt" if (h or "").strip() else None)
    _refused = air_posts.run()
finally:
    air_posts.FV_MAIN_BRAND_IDS, air_posts.FV_MAIN_BRANDS = _saved_ids, _saved_names
    air_posts._handle_type = _saved_ht
check("zero 'main' on the WRITING path is REFUSED, not written",
      (_refused["skipped"] or "").startswith("tier drift"), True)
check("nothing was written", count("SELECT COUNT(*) FROM posts"), _before_refuse)
check("the refusal names the size of what it declined",
      _refused["tier_preflight"], {"in_portfolio_rows_read": 7, "would_tier_main": 0})
check("it stops BEFORE the write loop, so no partial corpus is left behind",
      _refused["inserted"], 0)

_saved_ids, _saved_names = air_posts.FV_MAIN_BRAND_IDS, air_posts.FV_MAIN_BRANDS
_saved_ht = air_posts._handle_type
try:
    air_posts.FV_MAIN_BRAND_IDS = ()
    air_posts.FV_MAIN_BRANDS = ("brand-that-does-not-exist",)
    air_posts._handle_type = lambda h: ("alt" if (h or "").strip() else None)
    _dry = air_posts.run(dry_run=True)
finally:
    air_posts.FV_MAIN_BRAND_IDS, air_posts.FV_MAIN_BRANDS = _saved_ids, _saved_names
    air_posts._handle_type = _saved_ht
check("a DRY run is NEVER blocked — measuring is how you find the drift",
      _dry["skipped"], None)
check("...and it reports the same refusal condition it would have hit",
      _dry["tier_preflight"], {"in_portfolio_rows_read": 7, "would_tier_main": 0})

print()
print("dry-run writes nothing:")
before = count("SELECT COUNT(*) FROM posts")
AIR_ROWS.append({"platform": "IG", "post_id": "222",
                 "post_url": "https://www.instagram.com/p/DDDDDDDDDDD/",
                 "published_at": "2025-09-01 09:00:00", "handle": "founderhq",
                 "entity_code": "FV", "post_type": "reel", "caption": "dry",
                 "brand_name": "FounderHQ\u2122", "air_brand_id": 8170, "portfolio_name": "FounderHQ"})
check("dry run reports one would-be insert", air_posts.run(dry_run=True)["inserted"], 1)
check("row count unchanged by a dry run", count("SELECT COUNT(*) FROM posts"), before)

print()
print("FAILED" if FAILED else "PASS", f"({FAILED} failure(s))" if FAILED else "")
sys.exit(1 if FAILED else 0)

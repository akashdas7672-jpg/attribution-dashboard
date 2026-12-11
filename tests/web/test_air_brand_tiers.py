"""The four dashboard tiers ARE A.I.R.'s four FounderHQ brands (2026-09-24).

Run directly:  ./.venv/bin/python tests/web/test_air_brand_tiers.py

`web/handles.tier` used to guess a tier from a Sprout DISPLAY name against a
keyword list. Measured against A.I.R. on the day this changed, that guess was
wrong for real FV International handles — `founder_prime` on Facebook (58
posts in 30 days), `FounderHQ Chinese`, `founderhqchinese`, `perspectivaadiario` —
because "chinese" was not a keyword and an underscore broke an exact match. It
also cannot express "flagship on Instagram, Video Experience on Threads" for one
spelling of a handle, which A.I.R.'s per-handle brand can.

So the brand decides, and the heuristic is the fallback for rows A.I.R. has no
brand for. This file pins:
  • brand beats the name, in both directions (a name that would have guessed
    right, and three that would have guessed wrong);
  • the trademark mark and old spellings still resolve, by name and by id;
  • an UNKNOWN brand falls through to the heuristic rather than silently
    becoming `alt` — the failure mode that made the old bug invisible;
  • /api/split buckets by brand and reports how much of its answer came from
    A.I.R. rather than the guess;
  • /api/channels is one row per (platform, handle): an account live on four
    networks is four channels, not one row wearing one platform's icon.
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

_TMP = tempfile.mkdtemp(prefix="brandtiers_test_")
os.environ["ATTRIBUTION_DB_PATH"] = str(Path(_TMP) / "test.db")

from db import db  # noqa: E402
from web import api  # noqa: E402
from web import handles as H  # noqa: E402

CAP = "2026-06-08T00:00:00+00:00"

FOUNDER = "FounderHQ™"
VX = "FV Video Experience"
INTL = "FV International"
UNOF = "FV Unofficial"

# (platform, handle, brand, expected_tier, views, impressions)
# The four INTL rows are the handles A.I.R. actually brands FV International and
# the name heuristic actually gets wrong; `founderhqhindi` is the control that the
# heuristic would have got right, so a pass cannot come from the fallback alone.
SEED = [
    ("facebook",  "founder_prime",    INTL, "international",     580, 600),
    ("facebook",  "FounderHQ Chinese",    INTL, "international",     180, 200),
    ("instagram", "founderhqchinese",     INTL, "international",     720, 800),
    ("tiktok",    "perspectivaadiario", INTL, "international",      40,  50),
    ("instagram", "founderhqhindi",       INTL, "international",     570, 600),
    # One spelling, two brands, two platforms — the thing a name list cannot say.
    ("instagram", "founderprime",     FOUNDER, "founder_main",        5000, 6000),
    ("threads",   "founderprime",     VX,   "video_experience",  900, 1000),
    ("youtube",   "Early Days",          UNOF, "alt",               110, 120),
    # No brand at all (a Sprout-only row): the heuristic still answers.
    ("tiktok",    "Founder Pr-I-Me",  None, "founder_main",        3000, 3200),
    ("tiktok",    "Attention Economy", None, "alt",            400, 700),
]


def seed() -> None:
    path = Path(os.environ["ATTRIBUTION_DB_PATH"])
    for sfx in ("", "-wal", "-shm"):
        p = Path(str(path) + sfx)
        if p.exists():
            p.unlink()
    db.init_db()
    conn = db.get_connection()
    for i, (plat, handle, brand, _t, views, impr) in enumerate(SEED):
        pid = f"p{i}"
        conn.execute(
            "INSERT INTO posts(post_id, content_id, platform, handle, handle_type, brand, "
            "post_format, source, published_at) VALUES(?, NULL, ?, ?, 'alt', ?, ?, 'air', ?)",
            (pid, plat, handle, brand, f"{plat.upper()}_VIDEO", "2026-06-05T12:00:00Z"))
        conn.execute("INSERT INTO post_metrics(post_id, captured_at, source_system, views, impressions) "
                     "VALUES(?, ?, 'air', ?, ?)", (pid, CAP, views, impr))
    conn.commit()
    conn.close()


FAILS: list[str] = []


def check(name: str, got, want) -> None:
    if got != want:
        FAILS.append(f"{name}: got {got!r}, want {want!r}")


# --------------------------------------------------------------------------- #
def test_brand_beats_the_name():
    # The four the keyword list gets wrong.
    for handle in ("founder_prime", "FounderHQ Chinese", "founderhqchinese", "perspectivaadiario"):
        check(f"heuristic alone misses {handle}", H.tier(handle), "alt")
        check(f"brand fixes {handle}", H.tier(handle, INTL), "international")
    # One name, two brands — impossible for a flat name list.
    check("same name, flagship brand", H.tier("founderprime", FOUNDER), "founder_main")
    check("same name, VX brand", H.tier("founderprime", VX), "video_experience")
    print("  ok: A.I.R.'s brand decides, including where the name heuristic was wrong")


def test_trademark_old_names_and_ids():
    check("trademark mark", H.tier("x", FOUNDER), "founder_main")
    check("normalised name", H.tier("x", "FounderHQ (Official)"), "founder_main")
    check("old VX spelling", H.tier("x", "FV Experience"), "video_experience")
    check("unofficial", H.tier("x", UNOF), "alt")
    for bid, want in ((8170, "founder_main"), (8167, "video_experience"),
                      (8168, "international"), (8169, "alt")):
        check(f"brand id {bid}", H.tier("x", None, bid), want)
    # The id wins over a name that no longer matches — the whole reason ids are pinned.
    check("id survives a rename", H.tier("x", "Something Renamed", 8168), "international")
    print("  ok: ™, old spellings and brand ids all resolve; the id survives a rename")


def test_unknown_brand_falls_through_not_to_alt():
    # The old failure mode: an unrecognised brand quietly became `alt`, so a wrong
    # constant produced a plausible-looking dashboard instead of a visible error.
    check("unknown brand is not a tier", H.tier_from_brand("Some New Brand"), None)
    check("unknown brand uses the heuristic", H.tier("founderhqespanol", "Some New Brand"), "international")
    check("no brand at all", H.tier_from_brand(None), None)
    check("empty brand", H.tier_from_brand(""), None)
    print("  ok: an unknown brand falls through to the heuristic, never silently to alt")


def test_split_buckets_by_brand():
    seed()
    d = api.split(platform=None, format=None, start=None, end=None, include_replies=False)
    t = d["tiers"]
    # 5 International posts, all five from A.I.R.'s brand (one of which the
    # heuristic would also have found).
    check("international posts", t["international"]["posts"], 5)
    check("international channels", t["international"]["handles"], 5)
    check("international views", t["international"]["total_views"], 580 + 180 + 720 + 40 + 570)
    check("founder_main posts", t["founder_main"]["posts"], 2)       # IG brand row + the no-brand TT row
    check("video_experience posts", t["video_experience"]["posts"], 1)
    check("alt posts", t["alt"]["posts"], 2)
    # Provenance: 8 of the 10 channels were tiered by A.I.R., 2 by the heuristic.
    check("channels counted", d["tier_source"]["channels"], 10)
    check("tiered by A.I.R.", d["tier_source"]["from_air_brand"], 8)
    print("  ok: /api/split buckets by brand and reports how much came from A.I.R.")


def test_channels_are_platform_handle_pairs():
    seed()
    ch = api.channels(platform=None, format=None, start=None, end=None,
                      include_replies=False, limit=200)
    # 10 seeded rows, every (platform, handle) distinct -> 10 channels. Under the
    # old `GROUP BY p.handle` the two `founderprime` rows collapsed into one.
    check("row count", ch["count"], 10)
    pairs = sorted((r["platform"], r["handle"]) for r in ch["rows"])
    check("both founderprime accounts survive",
          [p for p in pairs if p[1] == "founderprime"],
          [("instagram", "founderprime"), ("threads", "founderprime")])
    by = {(r["platform"], r["handle"]): r for r in ch["rows"]}
    check("IG founderprime tier", by[("instagram", "founderprime")]["tier"], "founder_main")
    check("TH founderprime tier", by[("threads", "founderprime")]["tier"], "video_experience")
    check("IG row keeps its own views", by[("instagram", "founderprime")]["total_views"], 5000)
    check("TH row keeps its own views", by[("threads", "founderprime")]["total_views"], 900)
    # Provenance rides on the row so the UI can mark a handle A.I.R. does not hold.
    check("brand row is from A.I.R.", by[("instagram", "founderprime")]["tier_from_air"], True)
    check("brandless row is not", by[("tiktok", "Founder Pr-I-Me")]["tier_from_air"], False)
    print("  ok: /api/channels is one row per (platform, handle), each with its own brand")


def test_every_air_brand_maps_to_a_tier():
    # A brand A.I.R. holds that this map does not name would leave a tile empty.
    # The live check runs in ingest/air_replica._audit_brands; this pins the shape.
    check("four brand ids", sorted(H.AIR_BRAND_IDS), [8167, 8168, 8169, 8170])
    check("ids cover every tier", sorted(set(H.AIR_BRAND_IDS.values())), sorted(H.TIER_ORDER))
    for name, t in H.AIR_BRAND_TIERS.items():
        check(f"{name} is a real tier", t in H.TIER_ORDER, True)
        check(f"{name} is already normalised", H.norm_brand(name), name)
    print("  ok: the brand map covers all four tiers and holds only normalised keys")


if __name__ == "__main__":
    for fn in (test_brand_beats_the_name, test_trademark_old_names_and_ids,
               test_unknown_brand_falls_through_not_to_alt, test_split_buckets_by_brand,
               test_channels_are_platform_handle_pairs, test_every_air_brand_maps_to_a_tier):
        fn()
    if FAILS:
        print("\nFAIL\n  " + "\n  ".join(FAILS))
        sys.exit(1)
    print("\nPASS")

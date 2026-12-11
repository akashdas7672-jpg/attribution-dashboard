"""A.I.R.'s brand matrix, read LIVE — and what happens when it cannot be read.

Run: ./.venv/bin/python tests/web/test_air_taxonomy.py

The dashboard's tiers ARE A.I.R.'s brands, so Pulse reads them from A.I.R.
instead of restating them (operator, 2026-09-24: shared infra over replica
entities). That makes the FAILURE modes the thing worth testing, because the
happy path is just "A.I.R. answered":

  * a brand A.I.R. RENAMED must follow automatically — that is the whole point;
  * a brand A.I.R. ADDED must be reported as drift and counted somewhere, never
    silently dropped (a vanishing brand is invisible; a surprising number is not);
  * an A.I.R. OUTAGE must degrade cache -> file -> seed and SAY WHICH, because a
    seeded answer and a live one look identical until A.I.R. changes something;
  * the last-good file must survive a cold process, which is the case the file
    exists for;
  * nothing here may raise into a request handler.
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

_TMP = Path(tempfile.mkdtemp(prefix="airtax_test_"))
os.environ["ATTRIBUTION_DB_PATH"] = str(_TMP / "t.db")
os.environ["AIR_TAXONOMY_CACHE_PATH"] = str(_TMP / "air_taxonomy.json")
# config() reads these; the fake transport never uses them, but a missing one
# would fail the call for the wrong reason.
os.environ.setdefault("AIR_INTERNAL_TOKEN", "test-token")
os.environ.setdefault("AIR_CF_ACCESS_CLIENT_ID", "test-id")
os.environ.setdefault("AIR_CF_ACCESS_CLIENT_SECRET", "test-secret")

from matcher.air_client import AirScorerError  # noqa: E402
from web import air_taxonomy as AT  # noqa: E402
from web import handles as H  # noqa: E402

FAILS: list[str] = []


def check(name: str, got, want) -> None:
    if got != want:
        FAILS.append(f"{name}: got {got!r}, want {want!r}")


def air_says(*brands, fail=False):
    """Install a fake /api/internal/brands answer (or an outage)."""
    def _get(path, params=None):
        if fail:
            raise AirScorerError("A.I.R. unreachable for test")
        return {"count": len(brands), "brands": list(brands)}
    AT._get = _get  # noqa: SLF001


def reset(clear_file=True):
    AT._mem.update(fetched_at=0.0, brands=None, source=None, drift=[])  # noqa: SLF001
    if clear_file:
        Path(os.environ["AIR_TAXONOMY_CACHE_PATH"]).unlink(missing_ok=True)


def fv(bid, name, slug, portfolio="FounderHQ", pslug="founderhq"):
    return {"id": bid, "name": name, "slug": slug,
            "portfolio_name": portfolio, "portfolio_slug": pslug, "handle_count": 1}


FOUR = (
    fv(8170, "FounderHQ™", "founderhq"),
    fv(8167, "FV Video Experience", "fv-video-experience"),
    fv(8168, "FV International", "fv-international"),
    fv(8169, "FV Unofficial", "fv-unofficial"),
)
# Other portfolios A.I.R. holds. These must NOT land on the FounderHQ tier axis.
OTHER = (
    fv(5, "Willow Market", "willow-market", "Willow Market", "willow_market"),
    fv(6, "WillowText", "willowtext", "Willow Market", "willow_market"),
    fv(8166, "ValleyPals™", "valleypals", "ValleyPals", "valleypals"),
)


# --------------------------------------------------------------------------- #
def test_live_answer_wins_and_is_labelled():
    reset()
    air_says(*FOUR)
    ans = AT.brands()
    check("source", ans["source"], "air")
    check("count", len(ans["brands"]), 4)
    check("no drift", ans["drift"], [])
    check("tier map", AT.tier_map()["founderhq"], "founder_main")
    # A second read inside the TTL must not re-fetch.
    air_says(fail=True)
    check("cached", AT.brands()["source"], "cache")
    print("  ok: A.I.R.'s answer is used, labelled 'air', and cached within the TTL")


def test_a_rename_follows_automatically():
    """The reason this module exists. A.I.R. renames a brand; the dashboard
    follows with no Pulse deploy, because the NAME is A.I.R.'s to choose and
    the SLUG is what the tier slot is keyed on."""
    reset()
    air_says(*FOUR[:3], fv(8169, "FV Creators", "fv-unofficial"))
    m = AT.tier_map()
    check("renamed brand still tiers", m.get("fv creators"), "alt")
    check("old name is gone", "fv unofficial" in m, False)
    # The static fallback in web/handles could not have known this.
    check("the constant would have missed it", H.tier_from_brand("FV Creators"), None)
    check("the live map catches it", H.tier_from_brand("FV Creators", None, m), "alt")
    print("  ok: a brand A.I.R. renames follows downstream with no deploy")


def test_a_new_brand_is_reported_not_dropped():
    reset()
    air_says(*FOUR, fv(8171, "FV Sports", "fv-sports"))
    ans = AT.brands()
    check("five brands", len(ans["brands"]), 5)
    check("new brand counted somewhere", AT.tier_map()["fv sports"], "alt")
    check("drift reported", any("FV Sports" in d for d in ans["drift"]), True)
    print("  ok: a brand A.I.R. adds is reported as drift and still counted")


def test_a_missing_tier_slot_is_reported():
    reset()
    air_says(*FOUR[:2])   # no International, no Unofficial
    ans = AT.brands()
    check("two tiers unfilled", sum("will read zero" in d for d in ans["drift"]), 2)
    print("  ok: a tier slot no A.I.R. brand fills is reported, not left to look like a zero")


def test_outage_degrades_to_file_then_seed_and_says_which():
    # 1. a good fetch writes the last-good file
    reset()
    air_says(*FOUR)
    AT.brands()
    check("file written", Path(os.environ["AIR_TAXONOMY_CACHE_PATH"]).is_file(), True)
    # 2. a COLD process (no memory) with A.I.R. down reads the file
    reset(clear_file=False)
    air_says(fail=True)
    ans = AT.brands()
    check("file source", ans["source"], "file")
    check("still four brands", len(ans["brands"]), 4)
    check("error surfaced", "unreachable" in (ans["error"] or ""), True)
    check("age is real", isinstance(ans["age_s"], int), True)
    # 3. no memory, no file, A.I.R. down -> the bootstrap seed, labelled
    reset()
    air_says(fail=True)
    ans = AT.brands()
    check("seed source", ans["source"], "seed")
    check("seed covers every tier", sorted({b["tier"] for b in ans["brands"]}),
          sorted(H.TIER_ORDER))
    check("seed admits the error", "unreachable" in (ans["error"] or ""), True)
    print("  ok: outage degrades air -> file -> seed, each labelled, never raising")


def test_a_corrupt_cache_file_is_ignored():
    reset()
    Path(os.environ["AIR_TAXONOMY_CACHE_PATH"]).write_text("{not json")
    air_says(fail=True)
    check("falls to seed", AT.brands()["source"], "seed")
    reset(clear_file=False)
    Path(os.environ["AIR_TAXONOMY_CACHE_PATH"]).write_text(json.dumps({"brands": []}))
    check("empty brand list is not an answer", AT.brands()["source"], "seed")
    print("  ok: a corrupt or empty cache file is ignored rather than served")


def test_other_portfolios_get_their_own_tier_never_founderhqs():
    """THE CROSS-PORTFOLIO CONTAMINATION GUARD.

    A brand outside the FounderHQ portfolio resolves to TIER_OTHER — not to None,
    and never to `alt`. None was the bug: `tier()` fell through to the name
    heuristic, which answers `alt` for anything it does not recognise, so every
    ValleyPals brand landed in FounderHQ's "FV Unofficial" column. Measured live
    before the fix: Instagram `valleypals` 43.2M views, `quoteoftheday` (World of
    VF) 12.8M, `valleypalscards` (Cards & Comics) 1.4M — 58.8M of a 68.4M "alt"
    total that belonged to another portfolio.

    The brand must be IN the map for this to hold. A brand missing from the map
    is indistinguishable from a brand nobody recognises, and falls through.
    """
    reset()
    air_says(*FOUR, *OTHER)
    ans = AT.brands()
    check("all brands carried", len(ans["brands"]), 7)
    by = {b["name"]: b for b in ans["brands"]}
    check("Willow Market is 'other'", by["Willow Market"]["tier"], "other")
    check("ValleyPals is 'other'", by["ValleyPals™"]["tier"], "other")
    check("FounderHQ brand keeps its tier", by["FounderHQ™"]["tier"], "founder_main")
    check("no drift from other portfolios", ans["drift"], [])
    # EVERY brand is in the map — that is what stops the fall-through.
    m = AT.tier_map()
    check("every brand is mapped", sorted(m),
          ["founderhq", "fv international", "fv unofficial", "fv video experience",
           "valleypals", "willow market", "willowtext"])
    # And none of them can be mistaken for a FounderHQ tier.
    for name in ("Willow Market", "WillowText", "ValleyPals™"):
        check(f"{name} is not a FounderHQ tier", H.tier("x", name, None, m), "other")
    # The contamination path itself: a handle name the heuristic WOULD call alt,
    # carrying a known non-FounderHQ brand, must not come back as alt.
    check("a known brand never guesses", H.tier("Some Clip Page", "ValleyPals™", None, m), "other")
    print("  ok: a non-FounderHQ brand is 'other' — it can never land in a FounderHQ column")


def test_portfolio_hierarchy_mirrors_air():
    reset()
    air_says(*FOUR, *OTHER)
    pfs = AT.portfolios()
    check("three portfolios", [p["name"] for p in pfs],
          ["FounderHQ", "ValleyPals", "Willow Market"])   # default leads, then alphabetical
    check("FounderHQ has four brands", len(pfs[0]["brands"]), 4)
    wl = next(p for p in pfs if p["name"] == "Willow Market")
    check("Willow Market has two brands", sorted(b["name"] for b in wl["brands"]),
          ["Willow Market", "WillowText"])
    check("brand -> portfolio", AT.brand_portfolio_map()["willowtext"], "Willow Market")
    check("default selection", AT.status()["default_selected"], ["FounderHQ"])
    print("  ok: Portfolio -> Brand hierarchy mirrors A.I.R., default selection is FounderHQ")


def test_status_never_raises():
    reset()
    air_says(fail=True)
    st = AT.status()
    check("status has a source", st["source"], "seed")
    check("status names the cache", st["cache_path"].endswith("air_taxonomy.json"), True)
    print("  ok: status() answers during an outage instead of raising")


if __name__ == "__main__":
    for fn in (test_live_answer_wins_and_is_labelled,
               test_a_rename_follows_automatically,
               test_a_new_brand_is_reported_not_dropped,
               test_a_missing_tier_slot_is_reported,
               test_outage_degrades_to_file_then_seed_and_says_which,
               test_a_corrupt_cache_file_is_ignored,
               test_other_portfolios_get_their_own_tier_never_founderhqs,
               test_portfolio_hierarchy_mirrors_air,
               test_status_never_raises):
        fn()
    if FAILS:
        print("\nFAIL\n  " + "\n  ".join(FAILS))
        sys.exit(1)
    print("\nPASS")

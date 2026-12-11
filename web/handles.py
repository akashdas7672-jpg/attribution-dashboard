"""Handle tiers — the ONE definition of which account is Founder's flagship.

WHY THIS IS ITS OWN MODULE
--------------------------
These constants lived in `web/api.py`, and every other consumer that needed them
kept a hand-maintained copy, each with the same stated reason:

    web/deck_facebook.py:242   "Copy ON PURPOSE of web/api.py:FOUNDER_MAIN_HANDLES
                                (importing web.api here would be a cycle — api
                                attaches the deck modules)."
    web/deck_sentinels.py:43   "web.api.FOUNDER_MAIN_HANDLES twin"
    web/second_chances.py:98   "matching api.FOUNDER_MAIN_HANDLES"
    ingest/candidates.py:33    MAIN_HANDLES — ONE string, not four

The cycle is real, so the copies were the rational local move; the cost was that
`ingest/candidates.MAIN_HANDLES` has quietly held a NARROWER list than the app's
for as long as it has existed, and the only thing standing between the rest and
the same fate is a drift test remembering to exist.

This module removes the REASON for the copies. It is a leaf: standard library
only, no `web` or `db` imports, so an ingest script or a cron job can import it
without dragging the FastAPI app in. Same shape as `web/post_key.py`.

`web/api.py` imports and re-exports these, so it stays the public name every
existing caller already uses and nothing has to change at once.

WHAT THE TIERS MEAN (2026-09-24: A.I.R.'S BRANDS ARE THE DEFINITION)
--------------------------------------------------------------------
The four tiers are not a Pulse invention — they are A.I.R.'s four FounderHQ
portfolio brands, one for one:

  founder_main        = A.I.R. brand 8170 "FounderHQ™"
  video_experience = A.I.R. brand 8167 "FV Video Experience"
  international    = A.I.R. brand 8168 "FV International"
  alt              = A.I.R. brand 8169 "FV Unofficial"

So `tier()` asks A.I.R. first, through the `posts.brand` column the replica
writes (ingest/air_replica.py), and only falls back to the name heuristic below
for a row A.I.R. has no brand for.

WHY THE NAME HEURISTIC IS NO LONGER THE DEFINITION. It reads a Sprout DISPLAY
name and guesses. Measured against A.I.R. on 2026-09-24, it mis-tiers real
FV International handles because it can only match a keyword list:

    founder_prime   (FB, 58 posts/30d)  -> guessed alt, A.I.R. says International
    FounderHQ Chinese   (FB, 18 posts/30d)  -> guessed alt ("chinese" not a keyword)
    founderhqchinese    (IG, 72 posts/30d)  -> guessed alt
    perspectivaadiario(TT)                -> guessed alt

and it cannot express "flagship on Instagram, Video Experience on Threads" for
one spelling of a handle, which A.I.R.'s per-handle brand can. A keyword list is
a proxy for a fact A.I.R. already holds; this module now uses the fact.

THE FALLBACK (unchanged, and now only a fallback):
  1. International   — any language/region marker (keyword OR non-Latin script)
  2. founder_main       — exact, case-insensitive match to Founder's English flagship
  3. video_experience— the plain English "FounderHQ Video Experience" channel
  4. alt             — everything else (clips, shows, fan/topic pages)

International is checked FIRST, so a localized variant beats the base channel
name: "founderhqespanol" contains "founderhq" but is not the flagship.
"""
from __future__ import annotations

from typing import Optional

TIER_FOUNDER_MAIN = "founder_main"
TIER_VIDEO_EXPERIENCE = "video_experience"
TIER_INTERNATIONAL = "international"
TIER_ALT = "alt"
# A brand A.I.R. HOLDS that is not on the FounderHQ axis at all — ValleyPals,
# Willow Market, World of VF, Cards & Comics, WillowText, JMG. It is NOT `alt`.
#
# WHY THIS EXISTS (2026-09-25). `tier()` fell through to the name heuristic
# whenever a brand produced no FounderHQ tier, and that heuristic answers `alt`
# for anything it does not recognise. So every ValleyPals brand landed in
# FounderHQ's "FV Unofficial" column: measured live, Instagram `valleypals`
# (43.2M views), `quoteoftheday` / World of VF (12.8M), `valleypalscards` /
# Cards & Comics — 58.8M of a 68.4M "alt" total that belonged to another
# portfolio entirely. The default FounderHQ filter hid it; selecting any other
# portfolio would have shown its brands under FounderHQ's labels.
#
# This is the same defect as "Willow Market mixed into FounderHQ", one portfolio
# over, and the fix is the same: a known brand never guesses.
TIER_OTHER = "other"
TIER_ORDER: tuple[str, ...] = (
    TIER_FOUNDER_MAIN, TIER_VIDEO_EXPERIENCE, TIER_INTERNATIONAL, TIER_ALT,
)

# Founder's English flagship — every display-name form of @founderhq / @founderprime
# across platforms. Stored lowercase; compare with handle.lower().
#
# A plain `set`, not a frozenset, purely so existing callers that do
# `isinstance(..., set)` or mutate a copy behave exactly as they did in api.py.
FOUNDER_MAIN_HANDLES: set[str] = {
    "founder prime", "founder pr-i-me", "founderhq", "founderprime",
}
VIDEO_EXPERIENCE_HANDLES: set[str] = {"founderhq video experience"}

# Language/region markers — lowercased substring match. Catches the lowercase
# threads forms (founderhqespanol / founderhqbrazil / founderhqarabic) too.
INTL_KEYWORDS: tuple[str, ...] = (
    "español", "espanol", "brasil", "brazil", "français", "francais",
    "arabic", "بالعربي", "عربي", "hindi", "deutsch", "italiano", "latam",
)


# ---------------------------------------------------------------------------
# A.I.R.'s brand taxonomy — the DEFINITION of a tier (see module docstring).
# ---------------------------------------------------------------------------
# ⚠️ THESE CONSTANTS ARE THE OFFLINE FALLBACK, NOT THE DEFINITION (2026-09-24).
# The dashboard reads the LIVE matrix from A.I.R. via `web/air_taxonomy.py`
# (`/api/internal/brands`), which is what A.I.R. publishes for downstream
# products precisely so they stop keeping copies like this one. These stay
# because this module is a stdlib-only LEAF — ingest scripts and cron jobs
# import it with no network and still need an answer — and because a cold
# container that has never reached A.I.R. has to render something.
#
# Keyed by the normalised brand name, because `posts.brand` carries A.I.R.'s
# brand NAME (ingest/air_replica.py writes `b.name`). The id is recorded beside
# each entry: it is the only field a rename cannot invalidate, and
# `ingest/air_replica` asserts this table against A.I.R.'s live `brands` rows on
# every run, so a rename or a re-seed surfaces as reported drift instead of a
# silently re-tiered dashboard.
AIR_BRAND_IDS: dict[int, str] = {
    8170: TIER_FOUNDER_MAIN,           # FounderHQ™
    8167: TIER_VIDEO_EXPERIENCE,    # FV Video Experience
    8168: TIER_INTERNATIONAL,       # FV International
    8169: TIER_ALT,                 # FV Unofficial
}
AIR_BRAND_TIERS: dict[str, str] = {
    "founderhq": TIER_FOUNDER_MAIN,
    "fv video experience": TIER_VIDEO_EXPERIENCE,
    "fv international": TIER_INTERNATIONAL,
    "fv unofficial": TIER_ALT,
    # Older spellings A.I.R. has used for the same four brands. Kept so a
    # re-seed of the names cannot empty a tile; every one resolves to the same
    # tier its id does.
    "founderhq official": TIER_FOUNDER_MAIN,
    "fv experience": TIER_VIDEO_EXPERIENCE,
    "founderhq video experience": TIER_VIDEO_EXPERIENCE,
    "founderhq international": TIER_INTERNATIONAL,
    "founderhq unofficial": TIER_ALT,
}


def norm_brand(name: Optional[str]) -> str:
    """Comparable form of an A.I.R. brand name.

    "FounderHQ™" -> "founderhq"; "FounderHQ (Official)" -> "founderhq official".
    The trademark mark and the parentheses are decoration that has already
    changed once, and matching THROUGH them is the difference between a rename
    costing a comment and a rename costing an entire tier.

    (Moved here from `ingest/air_posts._norm_brand`, which now imports it — the
    ingest and the dashboard must agree on what a brand name means, and two
    copies of this function is exactly how they would stop agreeing.)
    """
    s = (name or "").lower()
    kept = "".join(c if (c.isalnum() or c.isspace()) else " " for c in s)
    return " ".join(kept.split())


def tier_from_brand(brand: Optional[str], brand_id=None,
                    brand_tiers: Optional[dict] = None) -> Optional[str]:
    """The tier A.I.R.'s brand says, or None when A.I.R. named no brand we know.

    `brand_tiers` is A.I.R.'s LIVE answer — {normalised brand name -> tier}, as
    `web.air_taxonomy.tier_map()` builds it from A.I.R.'s own `/api/internal/brands`.
    When it is supplied it WINS, because a brand A.I.R. renamed or added today is
    in it and cannot be in the constants below. The constants remain as the
    offline fallback (this module is a stdlib-only leaf that ingest scripts and
    cron jobs import without a network, and it must keep answering for them).

    None is NOT `alt`. A row whose brand we cannot resolve has to fall through
    to the name heuristic and be COUNTED as having done so, because the size of
    that fallback population is the one honest measure of how much of the
    dashboard still runs on a guess.
    """
    n = norm_brand(brand)
    if brand_tiers and n and n in brand_tiers:
        return brand_tiers[n]
    try:
        bid = int(brand_id) if brand_id is not None else None
    except (TypeError, ValueError):
        bid = None
    if bid is not None and bid in AIR_BRAND_IDS:
        return AIR_BRAND_IDS[bid]
    return AIR_BRAND_TIERS.get(n) if n else None


def has_intl_script(handle: str) -> bool:
    """True if any character is in a non-Latin script block we localize into
    (Arabic for now) — catches handles written entirely in-script with no Latin
    keyword, e.g. "المؤسس الأول" (= "Founder Prime" in Arabic)."""
    for ch in handle:
        o = ord(ch)
        if 0x0600 <= o <= 0x06FF or 0x0750 <= o <= 0x077F or 0x08A0 <= o <= 0x08FF:
            return True
    return False


def is_international(handle: str) -> bool:
    low = handle.lower()
    return any(kw in low for kw in INTL_KEYWORDS) or has_intl_script(handle)


def tier(handle: Optional[str], brand: Optional[str] = None,
         brand_id=None, brand_tiers: Optional[dict] = None) -> str:
    """Four-way handle tier. A.I.R.'s BRAND first; the name heuristic only when
    A.I.R. named no brand for the row.

    `brand` is `posts.brand` — A.I.R.'s own answer for that post's handle, which
    is platform-correct by construction (one spelling of a handle can be the
    flagship on Instagram and the Video Experience on Threads; a flat name list
    cannot say that, and A.I.R.'s per-handle brand can).

    Callers that hold no brand keep working unchanged: the signature is
    additive, and the heuristic below is exactly what it always was.
    """
    t = tier_from_brand(brand, brand_id, brand_tiers)
    if t is not None:
        return t
    # A brand A.I.R. KNOWS but that carries no FounderHQ tier is `other`, never a
    # guess. Falling through here is what put another portfolio's brands into
    # FounderHQ's columns; the heuristic below is only for rows with NO brand.
    if brand and brand_tiers and norm_brand(brand) in brand_tiers:
        return TIER_OTHER
    if not handle:
        return TIER_ALT
    if is_international(handle):
        return TIER_INTERNATIONAL
    low = handle.lower()
    if low in FOUNDER_MAIN_HANDLES:
        return TIER_FOUNDER_MAIN
    if low in VIDEO_EXPERIENCE_HANDLES:
        return TIER_VIDEO_EXPERIENCE
    return TIER_ALT


def is_flagship(handle: Optional[str], brand: Optional[str] = None,
                brand_id=None) -> bool:
    """True only for Founder's English flagship. NOT true for the Video Experience
    clips account or any localized variant — those are separate populations
    (the flagship reaches ~120K-870K in feed where FVVE clips reach ~0.6K-1.6K,
    a ~70x gap), and conflating them is what this tier exists to prevent."""
    return tier(handle, brand, brand_id) == TIER_FOUNDER_MAIN

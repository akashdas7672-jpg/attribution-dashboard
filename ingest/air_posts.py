"""A.I.R. as a POST source — the candidate corpus behind link recovery.

WHY
---
`ingest/air_meta.py` reads the same table but is a METRICS OVERLAY: it matches
A.I.R. rows onto posts we already have and writes `post_metrics`. It never
creates a post. So every post A.I.R. holds that Sprout never carried is invisible
to the matcher, no matter how good the matcher gets.

Measured 2026-08-21 by `/api/diag/air-posts-preview?since=2025-01-01` against the
production database: 88,270 A.I.R. rows, 57,009 already held (the dedup key
earning its keep), 29,083 genuinely new, 2,178 unkeyable and declined.

SCOPE: `--since 2025-01-01` by default. The ticket corpus does not reach past
2024, and every extra candidate is another chance for the matcher to pick the
wrong post. Depth we cannot use costs precision we can.

THE DEDUP CONTRACT — the whole reason this is safe
--------------------------------------------------
A Sprout post_id is `f"{platform}:{guid}"`, built from SPROUT'S OWN guid, which
A.I.R. does not have. So `ON CONFLICT(post_id)` cannot see that an A.I.R. row and
a Sprout row are the same post: it would fork one real post into two rows, and
`LATEST_METRICS_CTE` groups by `post_id`, so BOTH would survive the collapse and
every aggregate would silently double-count.

`posts.post_key` (web/post_key.py, persisted + uniquely indexed for metric-bearing
sources) is what makes that impossible. This module:

  1. NEVER inserts a row whose key we already hold — resolution happens in ONE
     Python pass over a prebuilt key index, not a per-row correlated lookup.
  2. NEVER inserts a row it cannot key. An abstaining URL (opaque FB `pfbid`,
     `/share/` slugs) has no dedup protection, so inserting it would risk exactly
     the duplicate the key exists to prevent. Those are counted and skipped.
  3. Treats the unique index as a BACKSTOP, not the mechanism.

THE VOCABULARY CONTRACT — why a row has to be TRANSLATED, not just copied
-------------------------------------------------------------------------
A.I.R.'s `post_performance` and our `posts` describe the same posts in different
words. Copying a row across without translating it produces rows that exist and
are still invisible, because every downstream candidate query filters on OUR
vocabulary. Verified against A.I.R.'s own DDL (db-schema/full_schema.sql:385):

  A.I.R. `post_type`   lowercase, platform-specific: reel/carousel/image/video,
                       FB reel/photo/video/text/link, YT short/regular
  our  `post_format`   Sprout constants: INSTAGRAM_REEL, INSTAGRAM_MEDIA,
                       FACEBOOK_REEL, FACEBOOK_POST, ...

  A.I.R. `handle`      the account name, e.g. 'founderhq'
  A.I.R. `entity_code` a BRAND code — see below
  our  `handle_type`   'main' | 'alt'

`_post_format()` and `_handle_type()` below are that translation. Without them a
run inserts tens of thousands of rows that no cascade can see — the exact
failure `air_meta.py` had when a full-name-only platform filter silently matched
nothing for weeks.

ENTITY_CODE IS A BRAND, NOT AN ACCOUNT TIER (corrected 2026-08-21)
------------------------------------------------------------------
A.I.R.'s `db-schema/full_schema.sql:385` documents entity_code as
"e.g., 'founderhq_main', 'founderhq_video_experience'". THAT COMMENT IS STALE. The
first production run keyed off it and produced `main_by_platform: {}` — zero
flagship rows out of 29,083. What the live column actually holds, measured:

    FV 14,162 | (null) 9,347 | VF 4,661 | WL 782 | JMG 121 | wineshq 6
    sniffysniffyclips 4

`lineage_rollup.py:203` states the real rule — "Always 2-3 uppercase chars; 'FV'
fallback if a name has no letters" — and `handles.entity_code` is a foreign key
into an `entities` table at the BRAND level. So entity_code separates FounderHQ
from Willow Market from AgencyFund. It does NOT separate the flagship account
from the clips account.

Which means the two fields do different jobs and BOTH are needed:

  * entity_code -> BRAND SCOPE. 14,921 of 29,083 rows (51%) are a different
    brand or no brand at all, and have no business being candidates for a
    FounderHQ editor's ticket. Reported per-brand so that scope is a decision
    made on numbers.
  * handle -> ACCOUNT TIER, resolved through `web/handles.py` — the app's OWN
    flagship definition, not a second vocabulary invented for A.I.R. Reusing it
    is the point: a tier rule that lives in one place cannot drift from the one
    the dashboard already enforces.

COLUMN DRIFT IS LOUD NOW. The first cut of this module asked for `air_post_type`
and `permalink`; the real columns are `post_type` and `post_url`. Because the
column list was intersected with `information_schema` and the miss was silent,
every row would have been written with `post_format = NULL` and nothing would
have said so. `_REQUIRED` now raises and `_EXPECTED` is reported in the stats
(and therefore on the preview endpoint), so a rename in A.I.R. surfaces as a
number you can see instead of a corpus that quietly does nothing.

WRITES: only our own SQLite. A.I.R.'s connection is opened `readonly=True`, so a
write would fail at the driver before it ever reached A.I.R.

OFF BY DEFAULT: `AIR_POSTS_ENABLED` must be truthy to WRITE. Counting is never
gated — see `run()`.

Usage:
  python -m ingest.air_posts --dry-run           # count only, write nothing
  python -m ingest.air_posts --since 2025-01-01  # the default window
"""
from __future__ import annotations

import json

import argparse
import os
import sys
from datetime import datetime, timezone
from typing import Optional

from db import db
# The ONE parser for A.I.R.'s stored JSON tag columns. Imported rather
# than re-implemented so the coverage counters below cannot disagree with
# what matcher/ticket_adapter will actually hand the scorer.
from web import duration as duration_rule
from web.handles import is_flagship, norm_brand
from web.post_key import post_key

SOURCE = "air"
DEFAULT_SINCE = "2025-01-01"

# A.I.R. stores platform as two-letter codes ('FB', 'IG', …) as well as full
# names — the same defensive mapping air_meta.py needed after a full-name-only
# filter silently matched nothing for weeks.
_PLAT_MAP = {
    "fb": "facebook", "facebook": "facebook",
    "ig": "instagram", "instagram": "instagram",
    "yt": "youtube", "youtube": "youtube",
    "tt": "tiktok", "tiktok": "tiktok",
    "th": "threads", "threads": "threads",
    "x": "x", "twitter": "x",
    "li": "linkedin", "linkedin": "linkedin",
}

# Without these the run is meaningless: no id, no platform, no URL means no key
# and therefore no row. Missing -> raise, do not degrade.
_REQUIRED = ("platform", "post_id", "post_url")

# Present in A.I.R.'s DDL and load-bearing for the matcher. A miss here does not
# stop the run, but it is counted, printed, and returned in the stats so the
# preview endpoint shows it rather than hiding it behind a plausible number.
_EXPECTED = ("post_type", "entity_code", "published_at", "handle", "caption")

# Nice to have; absence is unremarkable.
#
# THE STRUCTURED-SIGNAL COLUMNS ARE _OPTIONAL, NOT _EXPECTED, DELIBERATELY.
# They are added by A.I.R.'s db_adapter migrations (:1453 caption_description,
# :1528 tags, :1545 hashtags, :1546 mentions) rather than its base DDL, and
# url_dead by admin_routes.py:12941. Listing them as _EXPECTED would print a
# drift warning on any A.I.R. deployment that has not run those migrations —
# noise, not signal. Absent, they read NULL and the matcher degrades to exactly
# the behaviour it had before this PR: caption-only tags, no description lift,
# no dead-URL filter. Present, `_fetch` reports them in `have` like any other.
_OPTIONAL = ("source", "duration_seconds", "sprout_guid",
             "hashtags", "mentions", "tags", "caption_description", "url_dead")

_WANTED = _REQUIRED + _EXPECTED + _OPTIONAL

# --------------------------------------------------------------------------- #
# Vocabulary translation — A.I.R.'s words -> ours.
# --------------------------------------------------------------------------- #

# (our platform, A.I.R. post_type) -> our post_format. A.I.R.'s post_type is the
# NETWORK's notion; our post_format is Sprout's constant for the same idea, and
# the format filters in ingest/title_candidates.py compare against the latter.
_FORMAT_MAP = {
    ("instagram", "reel"): "INSTAGRAM_REEL",
    ("instagram", "video"): "INSTAGRAM_REEL",   # modern IG feed video IS a reel
    ("instagram", "story"): "INSTAGRAM_STORY",
    ("instagram", "carousel"): "INSTAGRAM_MEDIA",
    ("instagram", "image"): "INSTAGRAM_MEDIA",
    ("instagram", "photo"): "INSTAGRAM_MEDIA",
    ("instagram", "post"): "INSTAGRAM_MEDIA",
    ("facebook", "reel"): "FACEBOOK_REEL",
    ("facebook", "video"): "FACEBOOK_POST",
    ("facebook", "photo"): "FACEBOOK_POST",
    ("facebook", "image"): "FACEBOOK_POST",
    ("facebook", "text"): "FACEBOOK_POST",
    ("facebook", "link"): "FACEBOOK_POST",
    ("facebook", "post"): "FACEBOOK_POST",
    # Both surfaced as `unmapped_post_types` on the 2026-08-21 production preview
    # (carousel 545 rows, event 1). The platform default already produced the
    # right answer — Sprout has no FB carousel or event format, everything
    # non-reel collapses to FACEBOOK_POST — so this pins intent, not behaviour,
    # and stops a correct mapping being reported as drift every run.
    ("facebook", "carousel"): "FACEBOOK_POST",
    ("facebook", "event"): "FACEBOOK_POST",
}

# Platform default when post_type is absent, unknown, or the platform carries a
# single format anyway. Sprout's own vocabulary, verbatim.
_FORMAT_DEFAULT = {
    "instagram": "INSTAGRAM_MEDIA",
    "facebook": "FACEBOOK_POST",
    "youtube": "YOUTUBE_VIDEO",
    "tiktok": "TIKTOK_VIDEO",
    "threads": "THREADS_POST",
    "x": "TWEET",
    "linkedin": "LINKEDIN_PERSONAL_POST",
}

# The FounderHQ BRAND code(s). Not an account tier — see the docstring. Compared
# lowercased. Used to scope which brand's posts are candidates at all; the
# flagship-vs-clips question is answered by the handle, one field down.
_FV_BRAND_CODES = ("fv",)


def _post_format(platform: str, post_type: Optional[str], url: Optional[str],
                 unmapped: Optional[set] = None) -> str:
    """Our post_format for an A.I.R. row.

    PERMALINK FIRST. A `/reel/` URL is unambiguous; `post_type` is a derived
    field on A.I.R.'s side (fetch_sprout.py:_derive_fb_post_type et al) and can
    fall through to a generic value. Where the URL settles it, trust the URL.

    `unmapped` collects (platform, post_type) pairs the table does not cover.
    The platform default absorbs them so a new A.I.R. post_type can never break
    an ingest — but absorbing silently is how a mapping rots, so the pairs are
    reported. On the platforms that matter this is a real distinction, not
    bookkeeping: an IG value that should have become INSTAGRAM_REEL and instead
    defaults to INSTAGRAM_MEDIA is a candidate the reel-format filter drops.
    """
    u = (url or "").lower()
    if "/reel/" in u or "/reels/" in u:
        if platform == "instagram":
            return "INSTAGRAM_REEL"
        if platform == "facebook":
            return "FACEBOOK_REEL"
    pt = (post_type or "").strip().lower()
    if pt:
        hit = _FORMAT_MAP.get((platform, pt))
        if hit:
            return hit
        # Only IG/FB have a multi-valued map; elsewhere one format is the truth
        # and "unmapped" would be noise rather than drift.
        if unmapped is not None and platform in ("instagram", "facebook"):
            unmapped.add(f"{platform}:{pt}")
    return _FORMAT_DEFAULT.get(platform, "")


def _handle_type(handle: Optional[str]) -> Optional[str]:
    """'main' | 'alt' from the HANDLE, via the app's own flagship definition.

    `web.handles.is_flagship` is the same rule `_flagship_handle_clause` applies
    on the dashboard, and it is deliberately strict: the Video Experience clips
    account and every localized variant resolve to 'alt', because the flagship
    reaches ~120K-870K in feed where FVVE clips reach ~0.6K-1.6K and mixing the
    two populations is what that tier exists to prevent.

    NULL when A.I.R. gave no handle, and NULL is NOT 'alt'. A row whose
    provenance we do not know must not be silently promoted into, or demoted out
    of, the flagship cohort — a consumer scoping to the main property has to
    require 'main' explicitly rather than inferring it from the absence of a
    marker.
    """
    if not (handle or "").strip():
        return None
    return "main" if is_flagship(handle) else "alt"


# Moved to web/handles.py (a stdlib-only leaf) so the ingest and the dashboard
# cannot disagree about what a brand name means. Same function, ONE definition.
_norm_brand = norm_brand


def _tier_from_brand(brand_name: Optional[str], handle: Optional[str],
                     brand_id=None, unknown: Optional[dict] = None) -> Optional[str]:
    """'main' | 'alt' from the BRAND, falling back to the handle rule.

    Brand is the better signal because it is platform-correct by construction:
    `founderprime` is the Video Experience on Instagram and Threads, and a
    flat handle list cannot express "flagship here, clips there".

    Resolution order, most durable first:
      1. brand id  — survives a rename, which is how this broke the first time
      2. normalised brand name — survives a re-seed of the ids
      3. `web.handles.is_flagship` on the handle — the app's own rule, and a
         better answer than silence when A.I.R. has no brand for the handle

    A brand we recognise as NEITHER main nor alt is recorded in `unknown` and
    then handed to the handle rule. The previous version returned 'alt' for
    everything it did not recognise, which is why a wrong constant produced a
    plausible-looking run instead of an error.
    """
    try:
        bid = int(brand_id) if brand_id is not None else None
    except (TypeError, ValueError):
        bid = None
    if bid is not None:
        if bid in FV_MAIN_BRAND_IDS:
            return "main"
        if bid in FV_ALT_BRAND_IDS:
            return "alt"
    n = _norm_brand(brand_name)
    if n:
        if n in FV_MAIN_BRANDS:
            return "main"
        if n in FV_ALT_BRANDS:
            return "alt"
        if unknown is not None:
            _bump(unknown, f"{brand_name} (id={bid if bid is not None else '?'})")
    return _handle_type(handle)


def _brand(entity_code: Optional[str]) -> Optional[str]:
    """Normalised brand code, or None when A.I.R. recorded no brand."""
    ec = (entity_code or "").strip().lower()
    return ec or None


def _is_fv_brand(entity_code: Optional[str]) -> bool:
    return _brand(entity_code) in _FV_BRAND_CODES


def _dsn() -> str:
    return (os.environ.get("AIR_DATABASE_URL") or "").strip()


def enabled() -> bool:
    return (os.environ.get("AIR_POSTS_ENABLED") or "").strip().lower() in ("1", "true", "yes", "on")


# The portfolio Pulse credits. Every brand inside it, every platform.
# Compared case-insensitively against portfolios.name.
AIR_PORTFOLIO = "founderhq"

# Brands inside that portfolio that ARE the flagship tier for Pulse's main/alt
# split. Mirrors web/api.py:MAIN_HANDLES, which already folds the clips account
# in: `founder_main U video_experience == MAIN_HANDLES exactly` (api.py:84). Every
# OTHER FounderHQ-portfolio brand — FV Unofficial, FV International — is 'alt',
# which is the same answer the app already gives for those handles.
#
# NAMED AS A.I.R. NAMES THEM TODAY, not as A.I.R.'s templates spell them.
# Verified 2026-08-22 three ways: the live join (/api/diag/air-posts-preview
# `by_brand`) returns exactly four FounderHQ-portfolio brands whose counts sum to
# `in_portfolio`; A.I.R.'s fix_x_handles.py:22-23 pins id 8170 = "FounderHQ™"
# (@founderhq) and id 8167 = "FV Experience" (@founderhqtv); link_posts.py:1294
# names the portfolio's brands "FounderHQ™, FV Experience, FV Unofficial".
#
# The first cut of this constant took its strings from A.I.R.'s TEMPLATE
# literals — "FounderHQ (Official)", "FounderHQ Video Experience" — and matched
# nothing: all 17,711 in-portfolio rows tiered 'alt' and `fv_main_by_platform`
# came back {}. Those literals are dead inside A.I.R. itself (admin_routes.py
# :5405 compares `b.name AS brand_name` to 'FounderHQ (Official)', a value the
# brands table no longer holds), so they were never evidence of anything.
#
# IDS ARE PRIMARY — a rename cannot move them. Names are the fallback for a
# re-seed. A portfolio brand matching NEITHER list is reported in
# `unknown_portfolio_brands` and falls through to the handle rule, because
# silently defaulting an unrecognised brand is precisely the bug above.
# The TWO-WAY split written to `posts.handle_type` (main = Founder's own properties,
# alt = everything else). The FOUR-WAY tier the dashboard renders is a different
# partition and lives in web/handles.AIR_BRAND_IDS — FV International is `alt`
# here and its own tier there, which is the point of keeping both.
FV_MAIN_BRAND_IDS = (8170, 8167)       # FounderHQ™, FV Video Experience
FV_ALT_BRAND_IDS = (8169, 8168)        # FV Unofficial, FV International

FV_MAIN_BRANDS = ("founderhq", "fv experience",
                  "founderhq official", "founderhq video experience",
                  "fv video experience")
FV_ALT_BRANDS = ("fv unofficial", "founderhq unofficial",
                 "fv international", "founderhq international")


def _fetch_air_rows(dsn: str, since: str) -> tuple[list[dict], list[str]]:
    """Read candidate posts from A.I.R. (read-only). Returns (rows, missing).

    `missing` lists the _EXPECTED columns A.I.R. did not have, so the caller can
    report drift instead of quietly producing NULL-valued rows.
    """
    import psycopg2  # local import: optional path
    import psycopg2.extras

    conn = psycopg2.connect(dsn, connect_timeout=20)
    try:
        conn.set_session(readonly=True, autocommit=True)
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_name = 'post_performance'"
            )
            have = {r["column_name"] for r in cur.fetchall()}
            absent_required = [c for c in _REQUIRED if c not in have]
            if absent_required:
                raise RuntimeError(
                    "A.I.R. post_performance is missing required column(s) "
                    f"{absent_required}; saw {sorted(have)[:20]}…"
                )
            missing = [c for c in _EXPECTED if c not in have]
            cols = [c for c in _WANTED if c in have]
            where = ["post_id IS NOT NULL"]
            params: list = []
            if "published_at" in have:
                where.append("published_at >= %s")
                params.append(since)
            # PORTFOLIO COMES FROM THE HANDLE REGISTRY, not only from the row.
            # `post_performance.handle` is NOT NULL and always populated;
            # `post_performance.brand_id` is SPARSE — measured 2026-08-21, 9,405
            # of 29,317 candidate rows carried no brand on the row at all,
            # including obviously-FounderHQ accounts (founderhqhindi, FounderHQ
            # Chinese, founderhqbrazil, founderhqarabic). Those are not unknown
            # content; they are handles whose brand placement has not been
            # reviewed in A.I.R.'s admin yet.
            #
            # `handles` maps (platform, handle_name) -> brand -> portfolio for
            # every registered handle, so COALESCE lets the row's own brand win
            # and falls back to the registry. Treating the sparse column as the
            # only source would have discarded a third of the corpus as
            # "no portfolio" when A.I.R. knows perfectly well whose it is.
            has_handles = _table_exists(cur, "handles")
            join, sel = "", ""
            if has_handles:
                join = (" LEFT JOIN handles h"
                        "   ON lower(h.handle_name) = lower(pp.handle)"
                        "  AND h.platform = pp.platform")
                sel = ", h.brand_id AS handle_brand_id"
            if _table_exists(cur, "brands"):
                join += (" LEFT JOIN brands b ON b.id = COALESCE(pp.brand_id"
                         + (", h.brand_id" if has_handles else "") + ")")
                # b.id too: the id is what FV_MAIN_BRAND_IDS keys off, and it
                # is the only brand field a rename cannot invalidate.
                sel += ", b.id AS air_brand_id, b.name AS brand_name"
                if _table_exists(cur, "portfolios"):
                    join += " LEFT JOIN portfolios pf ON pf.id = b.portfolio_id"
                    sel += ", pf.name AS portfolio_name"
            qualified = ", ".join(f"pp.{c}" for c in cols)
            cur.execute(
                f"SELECT {qualified}{sel} FROM post_performance pp{join}"
                f" WHERE {' AND '.join(w.replace('post_id', 'pp.post_id', 1) if w.startswith('post_id') else w for w in where)}",
                params,
            )
            return [dict(r) for r in cur.fetchall()], missing
    finally:
        conn.close()


def _stored_list_nonempty(raw) -> bool:
    """True when a stored JSON-array column carries at least one non-blank entry.
    NULL / unparseable / non-list / all-blank -> False. Never raises."""
    if not raw:
        return False
    try:
        val = json.loads(raw) if isinstance(raw, str) else raw
    except (ValueError, TypeError):
        return False
    return isinstance(val, (list, tuple)) and any(str(x).strip() for x in val)


def _table_exists(cur, name: str) -> bool:
    """Is this table present in A.I.R. right now? Asked rather than assumed —
    the checked-in schema file has been wrong about A.I.R.'s shape three times."""
    cur.execute("SELECT 1 FROM information_schema.tables WHERE table_name = %s", (name,))
    return bool(cur.fetchall())


def in_portfolio(portfolio_name: Optional[str]) -> bool:
    return (portfolio_name or "").strip().lower() == AIR_PORTFOLIO


def _url_of(row: dict) -> Optional[str]:
    for k in ("post_url", "permalink"):
        v = row.get(k)
        if v:
            return str(v)
    return None


def _bump(d: dict, k) -> None:
    d[k] = d.get(k, 0) + 1


def run(since: str = DEFAULT_SINCE, dry_run: bool = False) -> dict:
    """Insert A.I.R.-only posts as matcher candidates. Returns a stats dict.

    THE WRITE FLAG GATES WRITES, NOT COUNTING. A dry run touches nothing — it
    reads A.I.R. and our own key index and reports what it *would* do — so
    gating it behind `AIR_POSTS_ENABLED` would only stop us from measuring
    before deciding. That is backwards: the whole point of the flag is that you
    look first. So `enabled()` is checked only on the writing path.

    The breakdowns (`by_entity_code`, `by_post_type`, `by_post_format`,
    `by_handle_type`) describe the WOULD-INSERT set, not the whole A.I.R. read.
    Sizing the flagship-property IG/FB slice is the decision this feeds, and
    counting rows we already hold would flatter it.
    """
    stats: dict = {"since": since, "dry_run": dry_run, "enabled": enabled(),
                   "air_rows": 0, "inserted": 0, "already_held": 0,
                   "unkeyable": 0, "unknown_platform": 0, "rejected": 0,
                   "keys_held_before": 0, "by_platform": {},
                   "by_entity_code": {}, "by_post_type": {},
                   "by_post_format": {}, "by_handle_type": {},
                   "by_handle": {}, "by_brand_handle": {},
                   "main_by_platform": {}, "fv_brand_by_platform": {},
                   "fv_main_by_platform": {},
                   "air_columns_missing": [], "unmapped_post_types": [],
                   "by_brand": {}, "by_portfolio": {},
                   "in_portfolio": 0, "out_of_portfolio": 0, "no_portfolio": 0,
                   "portfolio_by_platform": {},
                   "fv_brand_codes": list(_FV_BRAND_CODES),
                   "portfolio": AIR_PORTFOLIO,
                   "fv_main_brand_ids": list(FV_MAIN_BRAND_IDS),
                   "with_duration": 0,
                   # Coverage of A.I.R.'s structured text signals on the rows we
                   # actually insert. These are the numbers that say whether the
                   # tag channel is worth scoring at all, rather than whether the
                   # column merely exists — a table full of empty JSON arrays and
                   # an absent column look identical from a schema probe.
                   "with_hashtags": 0, "with_tags": 0,
                   "with_caption_description": 0,
                   # Rows A.I.R. has marked dead. Counted at ingest so the size
                   # of the population is visible; EXCLUDED at candidate time
                   # (title_candidates.candidates_for), not here, because a post
                   # that dies after we ingest it must also disappear.
                   "url_dead": 0,
                   "unknown_portfolio_brands": {}, "tier_drift": [],
                   "tier_preflight": {"in_portfolio_rows_read": 0,
                                      "would_tier_main": 0},
                   "skipped": None}
    if not dry_run and not enabled():
        stats["skipped"] = "AIR_POSTS_ENABLED is not set"
        print("[air_posts] AIR_POSTS_ENABLED is not set — skipping (no rows written).")
        return stats
    dsn = _dsn()
    if not dsn:
        stats["skipped"] = "AIR_DATABASE_URL is not set"
        print("[air_posts] AIR_DATABASE_URL is not set — skipping (no rows written).")
        return stats

    rows, missing = _fetch_air_rows(dsn, since)
    stats["air_rows"] = len(rows)
    stats["air_columns_missing"] = missing
    print(f"[air_posts] A.I.R. rows since {since}: {len(rows)}")
    if missing:
        # Loud, because the silent version of this cost a whole corpus.
        print(f"[air_posts] WARNING: A.I.R. is missing expected column(s) {missing} — "
              "rows will carry NULL there and the matcher may not see them.")

    # ---- PRE-FLIGHT TIER CHECK ------------------------------------------
    # Runs before a single row is written, over EVERY in-portfolio row read
    # (not just the would-insert slice) — a bigger sample for the one question
    # that matters here, and a scope stated once so the counter cannot mean two
    # things in two places.
    #
    # The check is the invariant a wrong constant violates: a portfolio built
    # around a flagship property cannot contain zero flagship posts. When #89
    # shipped with template-derived brand names, every other number in this
    # stats dict looked healthy — 17,711 in portfolio, 0 unaccounted for — and
    # ONLY the empty `main_by_platform` said anything was wrong. Nothing read
    # that field, so nothing objected. Now it objects, and on the writing path
    # it refuses: a mis-tiered corpus is worse than no corpus, because the
    # matcher would rank the flagship's own posts below clip accounts and every
    # link it then proposed would carry that error invisibly.
    pre_unknown: dict = {}
    pre_in = pre_main = 0
    for r in rows:
        if not in_portfolio(r.get("portfolio_name")):
            continue
        pre_in += 1
        if _tier_from_brand(r.get("brand_name"), r.get("handle"),
                            r.get("air_brand_id"), pre_unknown) == "main":
            pre_main += 1
    stats["unknown_portfolio_brands"] = pre_unknown
    stats["tier_preflight"] = {"in_portfolio_rows_read": pre_in,
                               "would_tier_main": pre_main}
    if pre_unknown:
        stats["tier_drift"].append(
            "in-portfolio brand(s) match neither FV_MAIN_BRAND_IDS/FV_MAIN_BRANDS "
            "nor FV_ALT_BRAND_IDS/FV_ALT_BRANDS: " + ", ".join(sorted(pre_unknown)))
    if pre_in and not pre_main:
        stats["tier_drift"].append(
            f"{pre_in} in-portfolio rows read and ZERO would tier 'main' — "
            "FV_MAIN_BRAND_IDS / FV_MAIN_BRANDS no longer match A.I.R.'s brands table")
    for msg in stats["tier_drift"]:
        print(f"[air_posts] TIER DRIFT: {msg}")
    if pre_in and not pre_main and not dry_run:
        stats["skipped"] = ("tier drift: {} in-portfolio rows and none would tier "
                            "'main'".format(pre_in))
        print("[air_posts] REFUSING TO WRITE — every in-portfolio row would land "
              "'alt'. Fix FV_MAIN_BRAND_IDS / FV_MAIN_BRANDS against A.I.R.'s "
              "live brands table, re-run --dry-run, then re-enable.")
        return stats

    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    conn = db.get_connection()
    try:
        # ONE pass to build the key index. A correlated lookup per row would be
        # O(rows x posts) UDF calls and would not finish on this dataset.
        have_keys = {
            r[0] for r in conn.execute(
                "SELECT post_key FROM posts WHERE post_key IS NOT NULL"
            )
        }
        stats["keys_held_before"] = len(have_keys)
        print(f"[air_posts] keys already held: {len(have_keys)}")

        inserted = skipped_have = skipped_unkeyable = skipped_platform = rejected = 0
        unmapped: set = set()
        for r in rows:
            plat = _PLAT_MAP.get(str(r.get("platform") or "").strip().lower())
            if not plat:
                skipped_platform += 1
                continue
            url = _url_of(r)
            key = post_key(url) if url else None
            if key is None:
                # No key means no dedup protection. Inserting would risk the exact
                # duplicate post_key exists to prevent, so we decline and count it.
                skipped_unkeyable += 1
                continue
            if key in have_keys:
                skipped_have += 1
                continue

            native = str(r["post_id"])
            post_id = f"{plat}:air:{native}"
            content_id = f"air:{plat}:{native}"
            caption = r.get("caption")
            published = r.get("published_at")
            published = published.isoformat() if hasattr(published, "isoformat") else published
            entity_code = r.get("entity_code")
            post_type = r.get("post_type")
            handle = r.get("handle")
            brand_name = r.get("brand_name")
            air_brand_id = r.get("air_brand_id")
            duration = duration_rule.secs(r.get("duration_seconds"))
            portfolio_name = r.get("portfolio_name")
            # Carried VERBATIM: A.I.R. stores these as JSON arrays and
            # A.I.R.'s parse_stored_tag_column (served, see matcher/air_client) is the one parser for
            # them. Re-parsing here would put a second reader on the same bytes
            # and hand us two vocabularies to keep in step.
            hashtags = r.get("hashtags")
            mentions = r.get("mentions")
            tags = r.get("tags")
            caption_description = r.get("caption_description")
            # Postgres BOOLEAN -> SQLite INTEGER. NULL stays NULL: "A.I.R. has
            # never checked this URL" and "A.I.R. checked and it is alive" are
            # different facts, and only the second one is a reason to relax.
            url_dead = r.get("url_dead")
            url_dead = None if url_dead is None else int(bool(url_dead))
            if url_dead:
                stats["url_dead"] += 1

            _bump(stats["by_brand"], brand_name or "(no brand)")
            _bump(stats["by_portfolio"], portfolio_name or "(no portfolio)")
            if in_portfolio(portfolio_name):
                stats["in_portfolio"] += 1
                _bump(stats["portfolio_by_platform"], plat)
            elif portfolio_name:
                # A different business — ValleyPals, Willow Market, Joe
                # Morgan. Never a candidate for a FounderHQ editor's ticket,
                # so it is not merely outranked, it is not offered at all.
                stats["out_of_portfolio"] += 1
                continue
            else:
                # Registered nowhere we can see. Counted and DECLINED: the
                # scope is a portfolio, and "we could not tell" is not that
                # portfolio. Reported as its own bucket so the size of the
                # untriaged tail is visible instead of silently absorbed.
                stats["no_portfolio"] += 1
                continue
            fmt = _post_format(plat, post_type, url, unmapped)
            # `unknown=None` on purpose. The unknown-brand ledger is owned by
            # the pre-flight below, whose scope is EVERY in-portfolio row read;
            # this loop only sees would-insert rows. Two writers would give one
            # counter two scopes and two answers.
            htype = _tier_from_brand(brand_name, handle, air_brand_id, None)
            brand = _brand(entity_code)
            fv = _is_fv_brand(entity_code)

            if duration is not None:
                stats["with_duration"] += 1
            # An EMPTY json array is not coverage: count a stored list only when
            # it carries at least one non-blank entry. (The scorer that reads
            # these columns is A.I.R.'s own, over the wire — see matcher/air_client.)
            if _stored_list_nonempty(hashtags):
                stats["with_hashtags"] += 1
            if _stored_list_nonempty(tags):
                stats["with_tags"] += 1
            if (caption_description or "").strip():
                stats["with_caption_description"] += 1
            _bump(stats["by_platform"], plat)
            _bump(stats["by_entity_code"], (brand or "(null)"))
            _bump(stats["by_post_type"], f"{plat}:{(post_type or '(null)')}")
            _bump(stats["by_post_format"], fmt or "(none)")
            _bump(stats["by_handle_type"], htype or "(unknown)")
            _bump(stats["by_handle"], (handle or "(null)"))
            _bump(stats["by_brand_handle"], f"{brand or '(null)'}/{handle or '(null)'}")
            if htype == "main":
                _bump(stats["main_by_platform"], plat)
            if fv:
                _bump(stats["fv_brand_by_platform"], plat)
                # The intersection is the number that actually sizes PR #85:
                # FounderHQ brand AND the flagship account. Anything else is a
                # candidate that can only ever be a wrong answer for a
                # FounderHQ editor's ticket.
                if htype == "main":
                    _bump(stats["fv_main_by_platform"], plat)

            if dry_run:
                inserted += 1
                have_keys.add(key)
                continue
            try:
                # The companion content row carries the CAPTION — the matcher's
                # strongest text signal and the reason these rows are worth
                # having at all, beyond mere existence.
                conn.execute(
                    # pipeline='alt', matching ingest/sprout.py:454 for ITS shell
                    # rows. These are provenance carriers for a post's caption,
                    # not tickets, and db/schema.sql:46-48 is explicit that the
                    # alt pipeline is what keeps such rows "out of every
                    # main-pipeline surface: orphan candidates, needs-asset,
                    # review". Writing 'main' here (as the first cut did) put
                    # 29,083 caption shells into the ticket pipeline and relied
                    # on every consumer ALSO filtering origin='clickup' to stay
                    # correct — true of today's consumers, one new query away
                    # from being false.
                    "INSERT INTO content (content_id, title, pipeline, origin, permalink_missing)"
                    " VALUES (?,?, 'alt', ?, 0) ON CONFLICT(content_id) DO NOTHING",
                    (content_id, caption, SOURCE),
                )
                conn.execute(
                    "INSERT INTO posts (post_id, content_id, platform, handle, handle_type,"
                    " brand, portfolio, post_format, permalink, post_key,"
                    " native_post_id, source, published_at, ingested_at, duration_secs,"
                    " hashtags, mentions, tags, caption_description, url_dead)"
                    " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (post_id, content_id, plat, r.get("handle"), htype,
                     brand_name, portfolio_name, fmt,
                     url, key, native, SOURCE, published, now, duration,
                     hashtags, mentions, tags, caption_description, url_dead),
                )
            except Exception as exc:  # noqa: BLE001 — the unique index is the backstop
                # A duplicate that slipped past the in-memory index (race, or a bug
                # here) is REFUSED by uq_posts_post_key_metric_src. Count it and
                # carry on: one bad row must not abort a 40k-row ingest.
                rejected += 1
                if rejected <= 5:
                    print(f"  [air_posts] rejected {post_id} ({key}): {exc}")
                continue
            have_keys.add(key)
            inserted += 1

        if not dry_run:
            conn.commit()
    finally:
        conn.close()

    stats.update(inserted=inserted, already_held=skipped_have,
                 unkeyable=skipped_unkeyable, unknown_platform=skipped_platform,
                 rejected=rejected, unmapped_post_types=sorted(unmapped))
    if unmapped:
        # A value A.I.R. emits that _FORMAT_MAP has never seen. Not fatal — the
        # platform default caught it — but the mapping is now behind the data.
        print(f"[air_posts] WARNING: unmapped IG/FB post_type(s) {sorted(unmapped)} "
              "— defaulted; extend _FORMAT_MAP.")
    verb = "would insert" if dry_run else "inserted"
    print("=" * 64)
    print(f"[air_posts] {verb:<14}: {inserted}")
    print(f"[air_posts] already held  : {skipped_have}")
    print(f"[air_posts] unkeyable     : {skipped_unkeyable}  (no dedup key -> declined)")
    print(f"[air_posts] unknown plat  : {skipped_platform}")
    print(f"[air_posts] rejected by DB: {rejected}")
    print(f"[air_posts] flagship acct : {sum(stats['main_by_platform'].values())}")
    print(f"[air_posts] FounderHQ brand : {sum(stats['fv_brand_by_platform'].values())}")
    print(f"[air_posts] FV + flagship : {sum(stats['fv_main_by_platform'].values())}")
    print(f"[air_posts] with duration : {stats['with_duration']}  (the post half of the duration signal)")
    print(f"[air_posts] in portfolio  : {stats['in_portfolio']}  ({AIR_PORTFOLIO})")
    print(f"[air_posts] other portfolio: {stats['out_of_portfolio']}  (declined)")
    print(f"[air_posts] no portfolio  : {stats['no_portfolio']}  (declined — untriaged)")
    print(f"[air_posts] tier pre-flight: {stats['tier_preflight']['would_tier_main']}"
          f" of {stats['tier_preflight']['in_portfolio_rows_read']} in-portfolio rows"
          f" read would tier 'main'")
    if stats["tier_drift"]:
        print(f"[air_posts] TIER DRIFT    : {len(stats['tier_drift'])} — see above")
    print("=" * 64)
    return stats


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--since", default=DEFAULT_SINCE, help=f"ISO date floor (default {DEFAULT_SINCE})")
    ap.add_argument("--dry-run", action="store_true", help="count only, write nothing")
    args = ap.parse_args()
    run(since=args.since, dry_run=args.dry_run)
    return 0


if __name__ == "__main__":
    sys.exit(main())

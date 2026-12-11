"""Read-only JSON API over attribution.db for the local dashboard.

ALL ranking / filtering / main-vs-alt / format logic lives here — the frontend is
a thin set of panels that each fetch one endpoint. The database is opened read-only
(PRAGMA query_only — the WAL-safe equivalent of mode=ro), so this process never
writes the data.

Run:
  uvicorn web.api:app --reload --port 8000      # from the repo root
  (or)  ./.venv/bin/python -m uvicorn web.api:app --reload --port 8000

Endpoints:
  GET /api/health
  GET /api/filters
  GET /api/leaderboard
  GET /api/channels
  GET /api/editors
  GET /api/editor/{person_id}/posts
  GET /api/split
  GET /api/post/{post_id}
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from time import perf_counter
from typing import Any, Optional

from contextlib import contextmanager

import requests
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from web import auth as web_auth
from web import credit as web_credit
from web.effective import (
    effective_views_sql,
    effective_views_value,
    views_are_impressions_sql,
    views_are_impressions_value,
)

# ======================================================================== #
# EDITABLE CONFIG — the knobs you'll tune as the data understanding grows.
# ======================================================================== #

# Handles treated as the "main" Founder channels. Everything else is "alt".
# Single source of truth — edit this list, both the split panel and every row's
# handle_type update automatically.
MAIN_HANDLES: set[str] = {
    "Founder Pr-I-Me",
    "FounderHQ",
    "Founder Prime",
    "FounderHQ Video Experience",
    # Same primary accounts, stored lowercase by some sources. Listed as their
    # own literals because matching stays exact/case-sensitive (no .lower()):
    # "founderhq" != "FounderHQ" under set membership, so both forms must be present.
    "founderhq",
    "founderprime",
}

# ---- Four-way handle tiers (Overview "View A" + per-row `tier`) --------- #
# Refines the 2-way main/alt split into four tiers WITHOUT touching _segment or
# MAIN_HANDLES (the fallback web/ui keeps reading main/alt). Checked in ORDER —
# a language/region marker wins over the base channel name, so a localized
# "FounderHQ Video Experience Español" lands in INTERNATIONAL, not VIDEO_EXPERIENCE:
#   1. International — any language/region marker (keyword OR non-Latin script)
#   2. Founder's Main  — exact (case-insensitive) match to Founder's English flagship
#   3. Video Exp.   — the plain English "FounderHQ Video Experience" channel
#   4. Alt          — everything else (clips, shows, fan/topic pages)
# founder_main ∪ video_experience == MAIN_HANDLES exactly (none carry a marker), so
# the four tiers reconcile to the old split: founder_main+video_experience == main,
# international+alt == alt.
# The tier definitions now live in web/handles.py — a LEAF module (stdlib only)
# so ingest scripts and cron jobs can import them without pulling in this app.
# That import cycle is the stated reason deck_facebook.py, deck_sentinels.py and
# second_chances.py each keep a hand-copied twin, and why
# ingest/candidates.MAIN_HANDLES has quietly held ONE string where this holds
# four. Re-exported here so every existing `from web.api import ...` caller is
# untouched; the values are byte-identical to what this block used to define.
from web.handles import (  # noqa: E402,F401  (public re-export — same names, one definition)
    FOUNDER_MAIN_HANDLES,
    INTL_KEYWORDS,
    TIER_ALT,
    TIER_FOUNDER_MAIN,
    TIER_INTERNATIONAL,
    TIER_ORDER,
    TIER_VIDEO_EXPERIENCE,
    VIDEO_EXPERIENCE_HANDLES,
)
from web.handles import has_intl_script as _has_intl_script  # noqa: E402
from web.handles import is_international as _is_international  # noqa: E402
from web.handles import tier as _tier  # noqa: E402
from web.handles import tier_from_brand as _tier_from_brand  # noqa: E402
from web.handles import norm_brand  # noqa: E402,F401  (public re-export)

# Formats kept out of default leaderboards/rankings (still queryable via
# ?include_replies=true). These are conversational, not original content.
EXCLUDED_FORMATS: tuple[str, ...] = ("TWITTER_REPLY", "RETWEET_COMMENT")

# FORMATS A.I.R.'S CORPUS DOES NOT CONTAIN. Excluded UNCONDITIONALLY — there is
# no toggle, because A.I.R. has no such rows at all and any view that showed them
# would be reporting a population A.I.R. cannot be reconciled against.
#
# WHY THESE TWO, MEASURED 2026-09-25:
#   INSTAGRAM_STORY  A.I.R. holds ZERO stories (its IG post_type vocabulary is
#                    reel / image / video / carousel and nothing else, across all
#                    38,785 IG rows). Stories are ephemeral and A.I.R. excludes
#                    them by design. Sprout reports them, so Pulse ingested
#                    2,395 of them across 14 channels.
#   FACEBOOK_AD      A.I.R. holds ZERO ads (zero rows anywhere match an ad type).
#                    15 rows here, on 2 channels.
#
# THIS IS THE FIX FOR A MISDIAGNOSIS, AND THE NUMBERS ARE THE PROOF. The re-key
# plan reported 1,835 unmatched rows for the main Instagram handle, which was
# read (by me) as "A.I.R. is missing 1,835 flagship posts". It is not: 1,823 of
# those 1,835 are stories. The same arithmetic holds on the next handle down —
# Team FounderHQ's gap was 223 and its story count is 223, exactly. The re-key
# diagnostic surfaces only three examples per handle and all three happened to
# be drawn from the nine non-story reels, which is how a sample of three turned
# a format-scope difference into a phantom coverage gap.
#
# The independent check that should have caught it sooner: /api/diag/air-coverage
# compares every one of A.I.R.'s ~149k rows by key and put Pulse-only at 262
# across ALL platforms — a number that cannot coexist with a 1,835-post gap.
NON_CORPUS_FORMATS: tuple[str, ...] = ("INSTAGRAM_STORY", "FACEBOOK_AD")

# Statuses where a Drive asset SHOULD already exist — the "needs asset link"
# hygiene scope. By "ready to post" the work product is finished somewhere, so
# a missing asset link is pure debt (the matcher can't see or credit the
# creative); earlier statuses (standby, in progress) legitimately predate the
# asset and are never counted — a standby created an hour ago isn't a gap.
# Status vocabulary lives in web/vocab.py — ONE definition, imported not restated.
# Re-exported here so the many existing `api.ASSET_EXPECTED_STATUSES` readers keep
# working while the definition moves to a single place.
from web.vocab import (  # noqa: E402
    ASSET_EXPECTED_STATUSES,
    PUBLISHED_STATUSES,
    SCOPE_PILOT,
    STATUS_COMPLETE,
    matches_status,
    normalize_status,
    status_sql,
)

# A post_format is "video" (ranked by views) when its name carries any of these
# tokens; otherwise it's ranked by impressions. Substring match keeps this robust
# to new network labels (e.g. INSTAGRAM_REEL, YOUTUBE_SHORT, TIKTOK_VIDEO).
VIDEO_FORMAT_TOKENS: tuple[str, ...] = ("REEL", "SHORT", "VIDEO")

DEFAULT_LIMIT = 50
MAX_LIMIT = 200
#: The Posts browser pages through the corpus rather than showing a top-N, so it
#: needs a higher ceiling than the 200-row panels. Still a CAP, not a default:
#: every caller states its own page size and the browser asks for one screenful.
BROWSE_MAX_LIMIT = 500

# Insights Layer 1 (within-cohort reach ranking) tunables.
# COHORT_FLOOR: a (platform x format) cohort needs at least this many in-window posts
# before we mint a percentile; below it, we show a raw "rank N of M · thin" instead.
# LOW_SIGNAL_SPREAD: p90/p50 below this means the cohort is near-uniform (e.g. Stories,
# LinkedIn) — reach barely separates winners from the median, so the "#1" is closer to
# noise than signal. Such cohorts are flagged low-signal (greyed), not hidden.
COHORT_FLOOR = 20
LOW_SIGNAL_SPREAD = 8.0
REACH_WINDOWS = {"7": "-7 days", "30": "-30 days", "90": "-90 days", "all": None}

# ======================================================================== #

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DB_PATH = PROJECT_ROOT / "attribution.db"


def db_path() -> Path:
    override = os.environ.get("ATTRIBUTION_DB_PATH")
    return Path(override).expanduser() if override else DEFAULT_DB_PATH


@contextmanager
def db_conn():
    """Open a fresh read-only connection for the lifetime of one `with` block.

    Opened INSIDE the endpoint body (not as a yield-dependency) on purpose: with
    sync endpoints, FastAPI runs dependency setup and the endpoint in separate
    threadpool tasks that may land on different threads, and SQLite forbids using
    a connection across threads. Creating + using + closing the connection within
    the endpoint's own thread sidesteps that entirely.
    """
    path = db_path()
    if not path.exists():
        raise HTTPException(status_code=503, detail=f"database not found: {path}")
    # WAL-safe read-only. A `mode=ro` URI connection cannot create the -shm file that
    # WAL requires and fails with "unable to open database file" whenever the -wal/-shm
    # sidecars are absent (e.g. right after WAL is enabled, before any write). Open
    # normally and enforce read-only at the engine level with PRAGMA query_only: SQLite
    # may manage the shared-memory index, but every write to the data is rejected
    # ("attempt to write a readonly database"). Query results are identical to mode=ro.
    conn = sqlite3.connect(f"file:{path}", uri=True)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only = ON;")
    # week_day() must exist on every serving connection — the Sun–Sat surfaces
    # (deck, posting board, drivers) window by it (db.db single-sources it; the
    # import is local to keep api's module import surface unchanged).
    from db import db as _db  # noqa: PLC0415
    _db.register_week_day(conn)
    # post_key() must exist on every serving connection for the SAME reason: the
    # A.I.R.-duplicate rule in _post_filters uses it on every post-level panel, and a
    # missing UDF is an OperationalError at query time rather than a wrong number.
    # Four endpoints registered it ad hoc; registering it here makes that unnecessary
    # and means a new panel cannot forget it.
    conn.create_function("post_key", 1, post_key, deterministic=True)
    try:
        yield conn
    finally:
        conn.close()


# SQL fragments shared across endpoints ----------------------------------- #

# One current row per post, MULTI-SOURCE-SAFE: take each post's latest snapshot
# PER source_system, then MAX-merge the sources per column (the precedence-aware
# rewrite db/schema.sql:296 deferred). The old shape read v_post_metrics_latest
# (per-post latest capture ACROSS sources), so the day air_meta started landing
# 'meta' rows at today's midnight, any post whose Sprout snapshot was older had
# its views/impressions/reach/engagements EVICTED by the meta row's NULLs —
# 2,014 posts (-257M impressions) on the 2026-07-09 prod copy. Reading
# post_metrics directly (not a new view) keeps the web tier deploy-gap-safe: it
# serves correctly against a DB that predates the next ingest's init_db.
# Which metric source speaks for a post when more than one has captured it.
# LOWER RANKS FIRST; only the best-ranked source present for a post is read.
#
# WHY THIS IS A RANK AND NOT A MAX (fixed 2026-09-24). This CTE used to take
# MAX(views) ACROSS sources, which silently picked whichever provider counts most
# generously — and the providers do not count the same thing. Measured on the day
# it was fixed: TikTok @uncalt over 30 days read 2.3M in Pulse and 1,371,059 in
# A.I.R., because Sprout's TikTok "views" and A.I.R.'s native figure are different
# metrics and MAX took Sprout's. A dashboard that is downstream of A.I.R. has to
# report A.I.R.'s number, and a cross-source MAX is not a number either system
# would recognise. This is the like-for-like rule the operator set, in SQL.
#
# 'air' (A.I.R.'s current state) outranks everything. 'meta' is A.I.R.-sourced
# too (ingest/air_meta) and comes next. 'air_daily' carries ONLY lifetime views,
# so it ranks below the full-metric sources and speaks solely when nothing else
# has the post. Sprout/Publer/manual are the legacy tail.
METRIC_SOURCE_RANK = ("air", "meta", "sprout", "publer", "youtube", "export", "manual", "air_daily")
SOURCE_RANK_SQL = ("CASE m.source_system "
                   + " ".join(f"WHEN '{s}' THEN {i}" for i, s in enumerate(METRIC_SOURCE_RANK))
                   + " ELSE 99 END")


def latest_metrics_cte(sources=None, exclude=None) -> str:
    """The `lm` CTE: latest capture per source, then the BEST-RANKED source PER FIELD.

    Per FIELD, not per row, and that distinction is load-bearing. A.I.R.'s Meta
    overlay (`ingest/air_meta`) carries accurate FB/IG figures for SOME columns
    and nothing for others; taking its row wholesale would blank the columns only
    the older snapshot has. So each column independently takes the value from the
    best-ranked source that actually HAS one — a merge, never an eviction, which
    is what `tests/web/test_editors_coverage` has always required.

    ⚠️ WHY THIS IS A WALL OF `MAX(CASE WHEN pri = n ...)` AND NOT `FIRST_VALUE`.
    The obvious spelling is one FIRST_VALUE window per column ordered by
    `(field IS NULL), pri`. It is also 8 DIFFERENT sort orders over the same
    partition, and SQLite cannot share a sort between them: /api/split went to
    21.8 SECONDS for a 2KB answer, twice per page load. `(post_id,
    source_system)` is unique after the latest-per-source join, so each `pri`
    appears at most once per post — which makes a plain COALESCE over
    per-rank MAXes exactly equivalent, in ONE grouped pass with no sort at all.
    The trailing `MAX(field)` catches any source_system outside the rank list
    (pri 99), so an unrecognised source still contributes rather than vanishing.

    `sources` / `exclude` restrict which metric sources take part. The product uses
    the unrestricted form (LATEST_METRICS_CTE); the A.I.R. parity diagnostic
    (web/diag_air_parity.py) builds the same query with A.I.R.'s sources only and
    without them, so "what changes per editor when A.I.R.'s metrics replace Sprout's"
    is measured by the product's own matcher, never by a second one. Literal SQL
    lists: the source names are code constants, never user input."""
    def _lit(vals):
        return ", ".join("'" + str(v).replace("'", "''") + "'" for v in vals)
    where = ""
    if sources:
        where = f" WHERE source_system IN ({_lit(sources)})"
    elif exclude:
        where = f" WHERE source_system NOT IN ({_lit(exclude)})"
    return f"""
WITH ps AS (
    SELECT m.*, {SOURCE_RANK_SQL} AS pri
    FROM post_metrics m
    JOIN (SELECT post_id, source_system, MAX(captured_at) AS mc
          FROM post_metrics{where} GROUP BY post_id, source_system) l
      ON l.post_id = m.post_id AND l.source_system = m.source_system
     AND l.mc = m.captured_at
),
lm AS (
  SELECT post_id,
         COALESCE(
           MAX(CASE WHEN pri = 0 THEN views END),
           MAX(CASE WHEN pri = 1 THEN views END),
           MAX(CASE WHEN pri = 2 THEN views END),
           MAX(CASE WHEN pri = 3 THEN views END),
           MAX(CASE WHEN pri = 4 THEN views END),
           MAX(CASE WHEN pri = 5 THEN views END),
           MAX(CASE WHEN pri = 6 THEN views END),
           MAX(CASE WHEN pri = 7 THEN views END),
           MAX(views)) AS views,
         COALESCE(
           MAX(CASE WHEN pri = 0 THEN impressions END),
           MAX(CASE WHEN pri = 1 THEN impressions END),
           MAX(CASE WHEN pri = 2 THEN impressions END),
           MAX(CASE WHEN pri = 3 THEN impressions END),
           MAX(CASE WHEN pri = 4 THEN impressions END),
           MAX(CASE WHEN pri = 5 THEN impressions END),
           MAX(CASE WHEN pri = 6 THEN impressions END),
           MAX(CASE WHEN pri = 7 THEN impressions END),
           MAX(impressions)) AS impressions,
         COALESCE(
           MAX(CASE WHEN pri = 0 THEN reach END),
           MAX(CASE WHEN pri = 1 THEN reach END),
           MAX(CASE WHEN pri = 2 THEN reach END),
           MAX(CASE WHEN pri = 3 THEN reach END),
           MAX(CASE WHEN pri = 4 THEN reach END),
           MAX(CASE WHEN pri = 5 THEN reach END),
           MAX(CASE WHEN pri = 6 THEN reach END),
           MAX(CASE WHEN pri = 7 THEN reach END),
           MAX(reach)) AS reach,
         COALESCE(
           MAX(CASE WHEN pri = 0 THEN likes END),
           MAX(CASE WHEN pri = 1 THEN likes END),
           MAX(CASE WHEN pri = 2 THEN likes END),
           MAX(CASE WHEN pri = 3 THEN likes END),
           MAX(CASE WHEN pri = 4 THEN likes END),
           MAX(CASE WHEN pri = 5 THEN likes END),
           MAX(CASE WHEN pri = 6 THEN likes END),
           MAX(CASE WHEN pri = 7 THEN likes END),
           MAX(likes)) AS likes,
         COALESCE(
           MAX(CASE WHEN pri = 0 THEN comments END),
           MAX(CASE WHEN pri = 1 THEN comments END),
           MAX(CASE WHEN pri = 2 THEN comments END),
           MAX(CASE WHEN pri = 3 THEN comments END),
           MAX(CASE WHEN pri = 4 THEN comments END),
           MAX(CASE WHEN pri = 5 THEN comments END),
           MAX(CASE WHEN pri = 6 THEN comments END),
           MAX(CASE WHEN pri = 7 THEN comments END),
           MAX(comments)) AS comments,
         COALESCE(
           MAX(CASE WHEN pri = 0 THEN shares END),
           MAX(CASE WHEN pri = 1 THEN shares END),
           MAX(CASE WHEN pri = 2 THEN shares END),
           MAX(CASE WHEN pri = 3 THEN shares END),
           MAX(CASE WHEN pri = 4 THEN shares END),
           MAX(CASE WHEN pri = 5 THEN shares END),
           MAX(CASE WHEN pri = 6 THEN shares END),
           MAX(CASE WHEN pri = 7 THEN shares END),
           MAX(shares)) AS shares,
         COALESCE(
           MAX(CASE WHEN pri = 0 THEN saves END),
           MAX(CASE WHEN pri = 1 THEN saves END),
           MAX(CASE WHEN pri = 2 THEN saves END),
           MAX(CASE WHEN pri = 3 THEN saves END),
           MAX(CASE WHEN pri = 4 THEN saves END),
           MAX(CASE WHEN pri = 5 THEN saves END),
           MAX(CASE WHEN pri = 6 THEN saves END),
           MAX(CASE WHEN pri = 7 THEN saves END),
           MAX(saves)) AS saves,
         COALESCE(
           MAX(CASE WHEN pri = 0 THEN engagements END),
           MAX(CASE WHEN pri = 1 THEN engagements END),
           MAX(CASE WHEN pri = 2 THEN engagements END),
           MAX(CASE WHEN pri = 3 THEN engagements END),
           MAX(CASE WHEN pri = 4 THEN engagements END),
           MAX(CASE WHEN pri = 5 THEN engagements END),
           MAX(CASE WHEN pri = 6 THEN engagements END),
           MAX(CASE WHEN pri = 7 THEN engagements END),
           MAX(engagements)) AS engagements,
         MAX(captured_at) AS captured_at
  FROM ps
  GROUP BY post_id
)
"""


LATEST_METRICS_CTE = latest_metrics_cte()

# True when the post_format is a video format.
IS_VIDEO_SQL = "(" + " OR ".join(
    f"p.post_format LIKE '%{tok}%'" for tok in VIDEO_FORMAT_TOKENS
) + ")"

# Format-aware ranking value: views for video, impressions otherwise.

# Effective views (web/effective.py): static formats (IG Carousel/BSU ->
# INSTAGRAM_MEDIA) have no video-view metric, so their "views" read as
# impressions — derived here at query time, never written back. Used by EVERY
# views-reading surface (leaderboard, channels, split, editors, post detail);
# the paired flag drives the UI's honesty marker.
EFFECTIVE_VIEWS_SQL = effective_views_sql("lm", "p")

# ONE ranking number, for every format: effective views (A.I.R.'s unified reach
# metric). This used to branch — video by views, everything else by impressions —
# which made "Top performers" a merge of two incomparable orderings and was the
# reason a LinkedIn post could rank high while its Views column read "—".
# A.I.R. does not keep two metrics, so neither does the ranking.
RANK_VALUE_SQL = f"COALESCE({EFFECTIVE_VIEWS_SQL}, 0)"
VIEWS_FLAG_SQL = views_are_impressions_sql("lm", "p")


# post_key now lives in web/post_key.py so db/db.py can register it as a SQLite
# UDF during migration without importing the web app (see that module's docstring).
# Re-exported here because ~10 call sites do `from web.api import post_key` and
# `api.post_key` — this stays the address everything already knows.
from web.post_key import post_key  # noqa: E402,F401  (public re-export)


def _main_handle_clause(prefix: str = "p.") -> tuple[str, list]:
    """A `<col> IN (?, ?, ...)` clause + params for the main-handle set."""
    if not MAIN_HANDLES:
        return ("0", [])  # nothing is "main"
    placeholders = ", ".join("?" for _ in MAIN_HANDLES)
    return (f"{prefix}handle IN ({placeholders})", list(MAIN_HANDLES))


def _flagship_handle_clause(prefix: str = "p.") -> tuple[str, list]:
    """A `LOWER(<col>) IN (?, ?, ...)` clause + params for Founder's English FLAGSHIP tier ONLY
    (FOUNDER_MAIN_HANDLES) — a strict subset of _main_handle_clause that EXCLUDES the
    "FounderHQ Video Experience" clips account and every localized/international variant.

    Matched case-insensitively (FOUNDER_MAIN_HANDLES is stored lowercase). Used by the weekly-deck
    performer cohort: the flagship's in-feed posts reach ~120K-870K while FVVE clips reach
    ~0.6K-1.6K — a ~70x gap, two distinct populations — so a single cohort mixes them and a
    FVVE clip surfaces as the "bottom performer". Scoping to the flagship tier is the principled
    cohort (not a reach floor); it leaves the post counts / WoW totals (full main-handle) untouched."""
    if not FOUNDER_MAIN_HANDLES:
        return ("0", [])
    placeholders = ", ".join("?" for _ in FOUNDER_MAIN_HANDLES)
    return (f"LOWER({prefix}handle) IN ({placeholders})", sorted(FOUNDER_MAIN_HANDLES))


# Which A.I.R. portfolio the dashboard opens on. Every portfolio is INGESTED
# (ingest/air_replica), so this is a selection, never a scope of collection.
DEFAULT_PORTFOLIO = "FounderHQ"


def _segment(handle: Optional[str]) -> str:
    return "main" if handle in MAIN_HANDLES else "alt"


def _air_brand_tiers() -> tuple[dict, dict]:
    """A.I.R.'s LIVE brand -> tier map, plus where the answer came from.

    The dashboard's tiers ARE A.I.R.'s brands, so the mapping is read from
    A.I.R. (`web/air_taxonomy` -> `/api/internal/brands`) rather than restated
    here. Cached with a TTL and a last-good file, so this is one cheap call per
    request at worst and usually none.

    Never raises. An A.I.R. outage degrades to the cached or seeded answer and
    says so in `meta`, because a dashboard that renders nothing is worse than a
    dashboard that renders an hour-old taxonomy and admits it.
    """
    try:
        from web import air_taxonomy  # noqa: PLC0415 — optional dep (requests), keep api importable

        ans = air_taxonomy.brands()
        return ({norm_brand(b["name"]): b["tier"] for b in ans["brands"] if b.get("name")},
                {"source": ans["source"], "age_s": ans["age_s"], "drift": ans["drift"]})
    except Exception as exc:  # noqa: BLE001 — taxonomy is never worth a 500
        return ({}, {"source": "unavailable", "age_s": None,
                     "drift": [f"{type(exc).__name__}: {exc}"]})


def _is_video(post_format: Optional[str]) -> bool:
    fmt = (post_format or "").upper()
    return any(tok in fmt for tok in VIDEO_FORMAT_TOKENS)


# Content identity: posts are recognizable by what they SAY (it's all Founder's
# handles anyway). One cleaner used by every caption-titled surface.
_TAIL_HASHTAGS = re.compile(r"(?:\s*#[^\s#]+)+\s*$")
_LEAD_HASHTAGS = re.compile(r"^\s*(?:#[^\s#]+\s*)+")
DISPLAY_TITLE_LIMIT = 90


def display_title(caption: Optional[str], limit: int = DISPLAY_TITLE_LIMIT) -> Optional[str]:
    """The post caption cleaned for display, or None (caller falls back).

    Strips leading/trailing hashtag clusters, collapses whitespace, truncates at
    ~`limit` chars on a word boundary with an ellipsis. Hashtag-only / empty
    captions return None — '#founderhq #motivation #mindset' is not a title."""
    if not caption:
        return None
    s = re.sub(r"\s+", " ", str(caption)).strip()
    s = _TAIL_HASHTAGS.sub("", s)
    s = _LEAD_HASHTAGS.sub("", s)
    s = s.strip(" -–—·|,")
    if not s:
        return None
    if len(s) > limit:
        cut = s[: limit + 1]
        sp = cut.rfind(" ")
        # break on a word when one exists in the back half; never mid-word
        s = (cut[:sp] if sp > limit // 2 else s[:limit]).rstrip(" ,;:·–—-") + "…"
    return s


def _dedup_linked_posts(raw: Optional[str]) -> list[dict]:
    """Parse the json_group_array of {post_id, title} from /api/editors into a deduped
    list (first non-null title wins per post_id) — the post→ticket-title source the
    Tracker uses to show the ClickUp name on linked rows."""
    seen: set[str] = set()
    out: list[dict] = []
    for it in json.loads(raw or "[]"):
        pid = it.get("post_id")
        if pid and pid not in seen:
            seen.add(pid)
            out.append({"post_id": pid, "title": it.get("title")})
    return out


def _portfolio_clause(portfolios: Optional[str], alias: str = "p") -> tuple[list[str], list[Any]]:
    """Restrict to one or more A.I.R. PORTFOLIOS. `portfolios` is a comma-separated
    list of A.I.R. portfolio names; the empty string means every portfolio.

    THE UNATTRIBUTED RULE. `posts.portfolio` is A.I.R.'s answer, and it is NULL on
    a row A.I.R.-derived ingest has not reached (a Sprout-only row awaiting the
    re-key). Those rows are included with the DEFAULT portfolio and only with it,
    because excluding them would silently drop most of the dashboard's history on
    the day this shipped, and spreading them across every selection would put the
    same posts in two portfolios at once. The count is reported next to every
    answer (`portfolio_scope.unattributed`) and it shrinks to zero as the replica
    and the re-key finish — which is the honest version of this compromise, and
    the number to watch before Gate 4 closes.
    """
    names = [n.strip() for n in (portfolios or "").split(",") if n.strip()]
    if not names:
        return ([], [])                       # every portfolio, unattributed included
    ph = ", ".join("?" for _ in names)
    clause = f"LOWER({alias}.portfolio) IN ({ph})"
    params: list[Any] = [n.lower() for n in names]
    if any(n.lower() == DEFAULT_PORTFOLIO.lower() for n in names):
        clause = f"({clause} OR {alias}.portfolio IS NULL)"
    return ([clause], params)


def _post_filters(
    platform: Optional[str],
    post_format: Optional[str],
    start: Optional[str],
    end: Optional[str],
    include_replies: bool,
    alias: str = "p",
    portfolios: Optional[str] = None,
) -> tuple[list[str], list[Any]]:
    """The SHARED post-level filter every panel applies, so the date range (and
    platform/format/reply toggle) mean the same thing across split, channels,
    leaderboard, AND the editor tracker. Date comparison is on the YYYY-MM-DD prefix so
    `end` is inclusive of the whole day and the time component is ignored. `alias` lets
    a panel filter a differently-named posts table (e.g. the Sprout side `sp` of the
    editor->metrics join). Returns (clauses, params)."""
    a = alias
    where: list[str] = []
    params: list[Any] = []
    pw, pp_ = _portfolio_clause(portfolios, a)
    where.extend(pw)
    params.extend(pp_)
    if platform:
        where.append(f"{a}.platform = ?")
        params.append(platform)
    if post_format:
        where.append(f"{a}.post_format = ?")
        params.append(post_format)
    if start:
        where.append(f"substr({a}.published_at, 1, 10) >= ?")
        params.append(start)
    if end:
        where.append(f"substr({a}.published_at, 1, 10) <= ?")
        params.append(end)
    if not include_replies and EXCLUDED_FORMATS:
        placeholders = ", ".join("?" for _ in EXCLUDED_FORMATS)
        where.append(f"COALESCE({a}.post_format, '') NOT IN ({placeholders})")
        params.extend(EXCLUDED_FORMATS)
    if NON_CORPUS_FORMATS:
        # No `include_replies` escape: A.I.R. has none of these, so surfacing them
        # can only ever reintroduce a divergence nobody can reconcile.
        ph = ", ".join("?" for _ in NON_CORPUS_FORMATS)
        where.append(f"COALESCE({a}.post_format, '') NOT IN ({ph})")
        params.extend(NON_CORPUS_FORMATS)
    where.append(_shadow_row_clause(a))
    where.append(_unreportable_row_clause(a))
    return where, params


def _unreportable_row_clause(alias: str = "p") -> str:
    """Exclude rows that are not a post: no permalink AND no metric, ever.

    A row with neither a URL nor a single captured metric cannot be displayed,
    cannot be linked to a ticket, and cannot contribute a number. It is a
    placeholder, and counting it inflates every all-time total by exactly the
    amount nobody can see.

    MEASURED (production, 2026-09-29): 2,661 such rows, ALL of them `kliper`,
    every one with a NULL permalink and a NULL post_format, spanning 2026-05-10
    to 2026-06-04 with 2,661 distinct clip ids — the residue of a writer that
    stopped. They join no metrics (0 reach `lm`), so they never appeared in the
    leaderboard or any metric view; what they DID do is count, adding 2,661 to
    the 105,452-row all-time population behind "posts in range".

    STATED AS A PROPERTY, NOT A SOURCE LIST. `source = 'kliper'` would be a
    second taxonomy to maintain and would go stale the moment another writer
    leaves the same residue; "no URL and no metric" is the actual disqualifier
    and it selects exactly the same 2,661 rows today.

    READ-SIDE ON PURPOSE. The rows are NOT deleted here: the Gate 4 clean-up
    (docs/LIVE-LINK-MATCHER-2026-08-24.md 14.2) retires the Kliper/Sprout/Publer
    writers and their data behind an R2 export, and a destructive pass without a
    captured before-state is what DATA-STANDARDS rule 9 forbids. This stops them
    being counted today and leaves the deletion to the pass that exports first.
    """
    a = alias
    return (
        f"NOT ({a}.permalink IS NULL AND NOT EXISTS ("
        f"  SELECT 1 FROM post_metrics pm WHERE pm.post_id = {a}.post_id))"
    )


def _shadow_row_clause(alias: str = "p") -> str:
    """Exclude SHADOW rows: a second row for a post another row already holds.

    THE MEASUREMENT (production, 2026-09-25). On TikTok over 30 days,
    /api/leaderboard returned 200 rows covering 135 distinct permalinks — 65 of
    them appearing TWICE, once under A.I.R.'s handle name and once under Sprout's:

        founderhq              FounderHQ(TM)    120 posts   9,903,098
        FounderHQ              (no brand)     121 posts   9,826,462

    Same permalink, two rows, both counted. Every aggregate on the dashboard was
    double-counting the main accounts, and Channels showed 56 rows for ~28 real
    channels.

    WHY THE ROWS EXIST. `uq_posts_post_key_metric_src` allows ONE metric-bearing
    row per post_key, and ingest/sprout._upsert_post honours that by writing its
    row WITHOUT a key when A.I.R. already holds one. That keeps the INDEX legal —
    it does not remove the row, and nothing was filtering it out on read.

    THE RULE, READ-SIDE. The key holder is the post; a keyless row for the same
    POST is its shadow.

    MATCHED ON THE DERIVED KEY, NOT THE RAW PERMALINK (fixed 2026-09-29). This
    clause used to compare `sh.permalink = p.permalink`, reasoning that "the shadow
    exists precisely because both rows reduced to the same permalink". That premise
    is FALSE for the majority of shadows, because the two writers spell the same
    post's URL differently:

        sprout  https://www.facebook.com/249999999999010/posts/1699999999999023
        air     https://www.facebook.com/1499999999999035/posts/1699999999999023
        sprout  https://www.instagram.com/reel/DFakeFak045/
        air     https://www.instagram.com/p/DFakeFak045/

    Facebook exposes a post under either page id; Instagram under /p/ or /reel/.
    Both are valid and both reduce to ONE post_key -- which is the whole reason
    post_key() exists. Measured on production 2026-09-29: of 38,456 legacy rows,
    23,342 have a twin by exact permalink but 30,191 have one by derived key, so
    permalink matching missed 6,849. Live effect on /api/leaderboard over a 60-day
    window: 200 rows carrying only 146 distinct posts -- 54 of the top 200 were
    listed twice, once with views and once without, which is what the Overview's
    "Top performers" table was showing.

    The UDF the old comment was avoiding is now registered on every serving
    connection in db_conn(), for exactly this reason. The inner probe reads
    `sh.post_key`, which is indexed (idx_posts_post_key), so the derived value is
    computed once per candidate row and then looked up.

    This is a display-time fix by deliberate choice (operator, 2026-09-25).
    `posts.handle` is load-bearing in eleven name-string call sites — deck
    scoping, sentinels, second chances, moment pairs, bsu_select — and rewriting
    it to A.I.R.'s spelling would silently change what every deck scopes to. The
    shadows disappear for real when Gate 3's re-key lands; until then they simply
    stop being counted twice.
    """
    a = alias
    return (
        f"NOT ({a}.post_key IS NULL AND {a}.permalink IS NOT NULL AND EXISTS ("
        f"  SELECT 1 FROM posts sh WHERE sh.post_key = post_key({a}.permalink)"
        f"    AND sh.post_key IS NOT NULL AND sh.post_id <> {a}.post_id"
        f"    AND sh.source IN ('sprout','air')))"
    )


def _content_date_sql(alias: str = "c") -> str:
    """The content row's OWN date — the axis every ticket-grain editor stat windows on.

    The Sprout post's `published_at` dates a *metric*; it cannot date an UNLINKED ticket
    (there is no post). So the ticket-grain stats (total content, ClickUp coverage) need a
    content-side date, and `credits` carries none. This COALESCE is dense where it matters
    because the sparsity is structural, not random (measured 2026-07-22 on the Jul-20
    snapshot, 11,988 editor-credited content rows):

      • `sprout:` content (9,955) — 100% reachable via their own post's published_at;
        went_live_at/date_done are 0% by construction (they never touch ClickUp).
      • `clickup:` content (2,033) — 82.4% carry went_live_at (ClickUp completed / first
        publish); only 522 have a post-side date.
      • COMPLETED credited tickets — 939/939 = **100%** dated. That is the coverage bar's
        entire population, so the bar windows exactly, with no silent dropouts.

    Overall 11,721/11,988 = 97.8% resolve to a date. The 2.2% that do not are counted and
    surfaced as `undated`, never quietly swept out of every window.
    """
    a = alias
    return f"""COALESCE({a}.went_live_at, {a}.date_done,
      (SELECT MIN(p.published_at) FROM posts p
        WHERE p.content_id = {a}.content_id AND p.published_at IS NOT NULL),
      {a}.created_at)"""


def _content_window(
    start: Optional[str], end: Optional[str], alias: str = "c"
) -> tuple[list[str], list[Any]]:
    """The ticket-grain half of the date range, on the content-date axis.

    Mirrors `_post_filters`' date handling (YYYY-MM-DD prefix compare, `end` inclusive of
    the whole day) so "last 30 days" means the same span on both axes. Returns
    (clauses, params); empty when no range is set, so unfiltered callers are untouched.

    Why a SECOND axis rather than reusing the post axis for everything: the coverage bar's
    numerator must be a SUBSET of its denominator. Window the denominator by ticket date
    and the numerator by post date and a ticket that went live before the window but
    published inside it counts in the numerator only — the bar reads over 100%. Both sides
    therefore share this one axis. Measured drift between the axes is small (475 linked +
    completed tickets: median 1 day apart, 88.8% within 7 days, 0.8% beyond 30).
    """
    where: list[str] = []
    params: list[Any] = []
    if start or end:
        cdate = _content_date_sql(alias)
        if start:
            where.append(f"substr({cdate}, 1, 10) >= ?")
            params.append(start)
        if end:
            where.append(f"substr({cdate}, 1, 10) <= ?")
            params.append(end)
    return where, params


def _editor_match_cte(sp_where: str, scope_person: bool = False) -> str:
    """The canonical editor → credited-content → Live-Link → Sprout-post matcher.

    SINGLE SOURCE OF TRUTH for the coverage join — used by BOTH /api/editors
    (per-editor aggregates) and /api/editor/{id}/posts (per-post rows). The
    post_key() join is byte-identical on both sides; do not re-derive it elsewhere.

      ec     editor's credited content (all-time — the honest denominator)
      reach  the credit's own content row PLUS any sibling sharing clickup_task_id
             (bridges the content_id divergence for file-link tickets)
      link   each credited content's Live Link, as a post_key, via any reachable
             ClickUp post's permalink
      mp     metric-bearing Sprout posts keyed by post_key (FILTERED by sp_where)
      matched  credited content joined to its metrics where the post_keys agree

    `sp_where` is the filtered sprout-side predicate (so linked-ness honors the same
    date/platform/replies window as every panel). `scope_person=True` adds
    `AND person_id = ?` to `ec` — the SAME matcher, narrowed to one editor (its `?`
    binds FIRST, before the sp_where params). Returns the CTE block that FOLLOWS
    `LATEST_METRICS_CTE` (begins at `ec AS (...)`, ends at the `matched` CTE)."""
    person = " AND person_id = ?" if scope_person else ""
    return f"""
    ec AS (  -- editor -> credited content (all-time, the solid denominator)
      SELECT DISTINCT person_id, content_id FROM credits
      WHERE LOWER(role) = 'editor'{person}
    ),
    reach AS (  -- content rows reachable from each credit: the credit's OWN row, PLUS any
                -- sibling row sharing content.clickup_task_id. This bridges the content_id
                -- divergence — a file-link ticket's Live-Link post lands on a drive_file_id
                -- content row that shares clickup_task_id with the credit's clickup:<task_id>
                -- row, so credit -> ticket -> all that ticket's content rows -> their posts.
      SELECT person_id, content_id AS credit_content, content_id AS reach_content FROM ec
      UNION
      SELECT ec.person_id, ec.content_id AS credit_content, sib.content_id AS reach_content
      FROM ec
      JOIN content cc  ON cc.content_id = ec.content_id AND cc.clickup_task_id IS NOT NULL
      JOIN content sib ON sib.clickup_task_id = cc.clickup_task_id
    ),
    link AS (  -- each credited content's Live Link, via any reachable content's ClickUp post
      SELECT DISTINCT reach.person_id, reach.credit_content AS content_id, post_key(cp.permalink) AS link
      FROM reach
      JOIN posts cp ON cp.content_id = reach.reach_content AND cp.permalink IS NOT NULL
    ),
    mp AS (  -- metric-bearing Sprout posts, keyed by (platform, post_id) (filtered).
             -- views are EFFECTIVE views (web/effective.py): static formats carry
             -- impressions, so carousel/BSU work counts in editor sums and rows.
      SELECT post_key(sp.permalink) AS link, sp.post_id,
             {effective_views_sql("lm", "sp")} AS views,
             {views_are_impressions_sql("lm", "sp")} AS views_are_impressions,
             lm.impressions, lm.reach, lm.engagements
      FROM posts sp
      JOIN lm ON lm.post_id = sp.post_id
      WHERE {sp_where}
    ),
    matched AS (  -- editor content joined to its metrics, by EITHER path:
      -- (1) the post_key Live-Link bridge (ClickUp content -> Sprout post), and
      -- (2) an EXACT content_id self-match for `sprout:` content — a credit on a Sprout
      --     post reaches its OWN metrics by id (via mp, already sp_where-filtered),
      --     bypassing post_key. (Historically FB always abstained; post_key now keys
      --     numeric FB shapes as fb:p:/fb:v:, but opaque pfbid permalinks still abstain,
      --     so this path remains the only bridge for those sprout: rows.)
      -- Scoped to `sprout:` so human ClickUp-content numbers are untouched by construction;
      -- joining mp (not a second sp_where) adds ZERO new bind params. UNION (not ALL)
      -- dedups the identical row when a Sprout post matches via BOTH paths (e.g. threads/X,
      -- whose permalinks post_key DOES resolve) — so no metric is double-counted.
      SELECT link.person_id, link.content_id, mp.post_id,
             mp.views, mp.views_are_impressions,
             mp.impressions, mp.reach, mp.engagements
      FROM link JOIN mp ON mp.link = link.link AND link.link IS NOT NULL
      UNION
      SELECT ec.person_id, ec.content_id, mp.post_id,
             mp.views, mp.views_are_impressions,
             mp.impressions, mp.reach, mp.engagements
      FROM ec
      JOIN posts sp2 ON sp2.content_id = ec.content_id AND ec.content_id LIKE 'sprout:%'
      JOIN mp ON mp.post_id = sp2.post_id
    )"""


# ======================================================================== #
# App
# ======================================================================== #
app = FastAPI(title="Attribution Dashboard API", version="1.0", docs_url="/api/docs")


@app.on_event("startup")
def _load_env_on_startup() -> None:
    """Load .env deterministically when the server boots, so env-derived config
    is present from the FIRST request. db.py also calls load_dotenv(), but it is
    imported lazily (db_conn() opens sqlite3 directly without importing it), so
    without this the first /api/filters can read the environment before .env is
    loaded — which made the reformat capability flag (META_SYSTEM_USER_TOKEN)
    read False locally until some later code path happened to import db.py.

    Bare TestClient(app) does not run the lifespan, so the test suite — which
    sets its own env explicitly — is unaffected. On Railway there is no .env
    (vars are injected) and load_dotenv() never overrides, so this is a no-op."""
    try:
        from dotenv import load_dotenv  # noqa: PLC0415
        load_dotenv()
    except Exception:  # noqa: BLE001 — env loading must never block startup
        pass
    # Daily Sprout-snapshot scheduler — hosted only (maybe_start gates on
    # RAILWAY_ENVIRONMENT), started AFTER .env so the gate reads a loaded
    # environment. Never raises; a laptop / bare TestClient run is a no-op (the
    # lifespan does not run under TestClient, and the gate refuses off-Railway).
    try:
        from web import scheduler  # noqa: PLC0415
        scheduler.maybe_start()
    except Exception:  # noqa: BLE001 — the scheduler must never block startup
        pass
    # Daily trend-pull scheduler (Slice B) — same gates, same never-raise rule.
    try:
        from web import trend_scheduler  # noqa: PLC0415
        trend_scheduler.maybe_start()
    except Exception:  # noqa: BLE001
        pass
    # Daily off-site backup scheduler — same gates, same never-raise rule.
    try:
        from web import backup_scheduler  # noqa: PLC0415
        backup_scheduler.maybe_start()
    except Exception:  # noqa: BLE001 — the scheduler must never block startup
        pass

    # Weekly transcript-sweep scheduler — same gates, same never-raise rule.
    try:
        from web import transcript_scheduler  # noqa: PLC0415
        transcript_scheduler.maybe_start()
    except Exception:  # noqa: BLE001
        pass
    # Weekly X-CSV sweep scheduler — same gates, same never-raise rule.
# Google-OAuth session auth in front of every route (open when unconfigured on a
# laptop, fail-closed on Railway) — see web/auth.py for the enforcement model.
web_auth.install(app)


def _writes_enabled() -> bool:
    """WRITE_ENABLED feature flag, read per request. Default OFF: a deployment
    is read-only unless the flag is explicitly set."""
    return (os.environ.get("WRITE_ENABLED") or "").strip().lower() in ("1", "true", "yes")


def _require_writes() -> None:
    if not _writes_enabled():
        raise HTTPException(status_code=403,
                            detail="Writes are disabled on this deployment (WRITE_ENABLED is off).")


@app.get("/api/health")
def health(counts: bool = False) -> dict:
    """LIVENESS. Always 200 so platform healthchecks pass while the volume is
    still unseeded; ok/db_ready tell the truth about the data.

    🔴 IT MUST NOT SCAN. This ran `SELECT COUNT(*) FROM post_metrics` on every
    call — a FULL SCAN of 7.67M rows — plus a COUNT over posts. On a warm
    container that was tolerable; on a COLD one, over a network-attached volume,
    with an empty page cache, it was slow enough that Railway's healthcheck
    timed out. On 2026-10-03 FOUR consecutive deploys failed this way:

        18:01:25  Starting Healthcheck  Path: /api/health  Retry window: 2m0s
        18:01:45  Uvicorn running on http://0.0.0.0:8080     <- app IS up
        18:01:46  Attempt #2 failed with service unavailable
        18:02:56  1/1 replicas never became healthy!

    The app was listening for 70+ seconds while every probe failed, and the
    outage took production down with it. A liveness probe that gets SLOWER as
    the database grows is a time bomb: it passes until the table is big enough,
    then fails forever.

    So the default is a trivially cheap round-trip that proves the file is open
    and queryable, and nothing more. `?counts=1` restores the row counts for a
    human or a diagnostic — never for a platform probe.
    """
    try:
        with db_conn() as conn:
            conn.execute("SELECT 1").fetchone()
            if counts:
                posts = conn.execute("SELECT COUNT(*) FROM posts").fetchone()[0]
                metrics = conn.execute("SELECT COUNT(*) FROM post_metrics").fetchone()[0]
                return {"ok": True, "db_ready": True, "db": str(db_path()),
                        "posts": posts, "metric_rows": metrics}
    except HTTPException as exc:  # db_conn 503s on a missing file (unseeded volume)
        return {"ok": False, "db_ready": False, "db": str(db_path()), "detail": str(exc.detail)[:200]}
    except sqlite3.Error as exc:
        return {"ok": False, "db_ready": False, "db": str(db_path()), "detail": str(exc)[:200]}
    return {"ok": True, "db_ready": True, "db": str(db_path())}


@app.get("/api/filters")
def filters() -> dict:
    """Distinct platforms + formats (over posts that have a metrics snapshot),
    so the UI dropdowns only offer values that return data."""
    with db_conn() as conn:
        platforms = [
            r[0] for r in conn.execute(
                """
                SELECT DISTINCT p.platform
                FROM posts p JOIN v_post_metrics_latest m ON m.post_id = p.post_id
                WHERE p.platform IS NOT NULL ORDER BY p.platform
                """
            ).fetchall()
        ]
        formats = [
            r[0] for r in conn.execute(
                """
                SELECT DISTINCT p.post_format
                FROM posts p JOIN v_post_metrics_latest m ON m.post_id = p.post_id
                WHERE p.post_format IS NOT NULL ORDER BY p.post_format
                """
            ).fetchall()
        ]
        # Date bounds (YYYY-MM-DD) so the UI can default to a sensible, data-backed
        # range on load instead of guessing from the wall clock.
        bounds = conn.execute(
            """
            SELECT MIN(substr(p.published_at, 1, 10)) AS dmin,
                   MAX(substr(p.published_at, 1, 10)) AS dmax
            FROM posts p JOIN v_post_metrics_latest m ON m.post_id = p.post_id
            WHERE p.published_at IS NOT NULL
            """
        ).fetchone()
        # Earliest published_at over ALL posts (NOT joined to metrics) — the date picker's
        # floor. Metric coverage (date_min) starts later, so a range between published_min
        # and date_min has content but no metrics: the UI's "no data that far back" case.
        pub_min = conn.execute(
            "SELECT MIN(substr(published_at, 1, 10)) FROM posts WHERE published_at IS NOT NULL"
        ).fetchone()[0]
        # Portfolios actually PRESENT in the data, so the picker can mark a
        # portfolio A.I.R. has but this deployment has not ingested yet.
        present = {r[0] for r in conn.execute(
            "SELECT DISTINCT portfolio FROM posts WHERE portfolio IS NOT NULL"
        ).fetchall()}
    # Per-deployment reformat (Track B) capability — booleans only, no secrets.
    # Lets the Insights reformat panel say "YouTube works here / Instagram needs
    # the Meta token" honestly up front instead of only on a failed click.
    from web import analyze as _wa  # noqa: PLC0415
    return {
        "platforms": platforms,
        "formats": formats,
        "date_min": bounds["dmin"],
        "date_max": bounds["dmax"],
        "published_min": pub_min,
        "main_handles": sorted(MAIN_HANDLES),
        "excluded_formats": list(EXCLUDED_FORMATS),
        "non_corpus_formats": list(NON_CORPUS_FORMATS),
        "analyze": _wa.capabilities(),
        # A.I.R.'s Portfolio -> Brand hierarchy, live, and which of it the
        # dashboard opens on. The picker renders THIS — Pulse names no
        # portfolio or brand of its own.
        **_portfolio_options(present),
    }


def _portfolio_options(present: set) -> dict:
    """The portfolio picker's options, from A.I.R.'s live hierarchy.

    Falls back to whatever the posts table actually holds if A.I.R. cannot be
    reached, so the picker never empties — a filter you cannot change is worse
    than a filter listing one stale name.
    """
    try:
        from web import air_taxonomy  # noqa: PLC0415

        pfs = air_taxonomy.portfolios()
        default = list(air_taxonomy.DEFAULT_PORTFOLIOS)
        source = air_taxonomy.status()["source"]
    except Exception:  # noqa: BLE001
        pfs = [{"name": n, "slug": "", "brands": []} for n in sorted(present)]
        default = [DEFAULT_PORTFOLIO]
        source = "unavailable"
    return {
        "portfolios": [
            {"name": p["name"], "slug": p["slug"], "in_data": p["name"] in present,
             "brands": [{"name": b["name"], "tier": b.get("tier")} for b in p["brands"]]}
            for p in pfs
        ],
        "portfolio_default": default,
        "portfolio_source": source,
    }


@app.get("/api/leaderboard")
def leaderboard(
    platform: Optional[str] = None,
    format: Optional[str] = Query(None, description="exact post_format"),
    start: Optional[str] = Query(None, description="published_at >= (ISO date)"),
    end: Optional[str] = Query(None, description="published_at <= (ISO date)"),
    include_replies: bool = False,
    # Comma-separated A.I.R. portfolio names; empty/None = every portfolio.
    # A PLAIN default, not Query(...), so the endpoint stays callable as an
    # ordinary function — which is how every test in tests/web calls it.
    portfolios: Optional[str] = None,
    limit: int = Query(DEFAULT_LIMIT, ge=1, le=BROWSE_MAX_LIMIT),
    # ── the Posts browser's params (2026-09-29) ──────────────────────────────
    # The Overview panel ignores every one of these and behaves exactly as before;
    # the Posts screen needs the SAME query with a search box, a ticket filter and
    # paging, and a second endpoint would be a second definition of "a post".
    # PLAIN defaults, not Query(...) — the same rule `portfolios` above states: every
    # test in tests/web calls this as an ordinary function, and a Query object then
    # arrives as the value and fails on first use.
    offset: int = 0,
    q: Optional[str] = None,           # search: caption, handle, or TICKET title
    ticket: Optional[str] = None,      # 'linked' | 'unlinked'
    brand: Optional[str] = None,
    sort: Optional[str] = None,        # views|published|handle|platform|format
    order: Optional[str] = None,       # asc|desc
    editor: Optional[str] = None,      # person_id — the EDITOR credited on the claiming ticket
) -> dict:
    """Top posts, ranked on A.I.R.'s `views`. Also the Posts browser's query:
    `q` / `ticket` / `brand` / `sort` / `order` / `offset` narrow and order the SAME
    row set, so the browser and the Overview panel can never disagree about what a
    post is or which ones exist."""
    fwhere, params = _post_filters(platform, format, start, end, include_replies,
                                   portfolios=portfolios)
    where = ["lm.post_id IS NOT NULL", *fwhere]

    # TICKET-ASSIGNED is the post_key bridge, not the editor credit. A ticket's
    # Live Link lands as a `clickup` posts row carrying the same post_key, which is
    # exactly the join _editor_match_cte walks; testing it directly answers "does a
    # ticket claim this post" without building the whole editor CTE to filter on.
    # A post can be ticketed and still have no editor credit (an unassigned ticket),
    # so the two questions are genuinely different and this is the one asked here.
    _ticket_exists = ("EXISTS (SELECT 1 FROM posts ck WHERE ck.source = 'clickup'"
                      "   AND ck.post_key IS NOT NULL"
                      "   AND ck.post_key = COALESCE(p.post_key, post_key(p.permalink)))")
    if (ticket or "").strip().lower() == "linked":
        where.append(_ticket_exists)
    elif (ticket or "").strip().lower() == "unlinked":
        where.append(f"NOT {_ticket_exists}")

    if brand:
        where.append("LOWER(p.brand) = ?")
        params.append(brand.strip().lower())

    # EDITOR = the person credited on the ticket that claims this post, which is the
    # "who made this" the Editors screen already reports. NOT content.created_by:
    # that is the ClickUp ticket's AUTHOR, and its top values are bots
    # (clickbot@clickup.com, services+agency@clickup.com), so filtering on it would
    # answer a different question than the one asked.
    if (editor or "").strip():
        where.append(
            "EXISTS (SELECT 1 FROM posts ck3"
            "          JOIN credits cr3 ON cr3.content_id = ck3.content_id"
            "         WHERE ck3.source = 'clickup'"
            "           AND ck3.post_key = COALESCE(p.post_key, post_key(p.permalink))"
            "           AND LOWER(cr3.role) = 'editor' AND cr3.person_id = ?)")
        params.append(editor.strip())

    # SEARCH spans what a human would type: the post's own caption, its handle, and
    # the TICKET's name — a ticket is found by its title far more often than by the
    # post's words, and the two live in different rows.
    if (q or "").strip():
        needle = f"%{q.strip().lower()}%"
        where.append(
            "(LOWER(COALESCE(cap.title, '')) LIKE ?"
            " OR LOWER(COALESCE(p.handle, '')) LIKE ?"
            " OR EXISTS (SELECT 1 FROM posts ck2 JOIN content cc2 ON cc2.content_id = ck2.content_id"
            "             WHERE ck2.source = 'clickup'"
            "               AND ck2.post_key = COALESCE(p.post_key, post_key(p.permalink))"
            "               AND LOWER(COALESCE(cc2.title, '')) LIKE ?))")
        params.extend([needle, needle, needle])

    # ORDER: a fixed whitelist, never the caller's string. `rank_value DESC` stays
    # the default so the Overview panel is byte-identical to before.
    _SORTS = {"views": "views", "published": "p.published_at", "handle": "p.handle",
              "platform": "p.platform", "format": "p.post_format"}
    _col = _SORTS.get((sort or "").strip().lower())
    _dir = "ASC" if (order or "").strip().lower() == "asc" else "DESC"
    order_by = f"{_col} {_dir}, rank_value DESC" if _col else "rank_value DESC"

    sql = f"""
    {LATEST_METRICS_CTE}
    SELECT p.post_id, p.platform, p.handle, p.brand, p.post_format, p.permalink, p.published_at,
           cap.title AS caption,
           {EFFECTIVE_VIEWS_SQL} AS views, lm.impressions, lm.reach,
           {VIEWS_FLAG_SQL} AS views_are_impressions,
           {IS_VIDEO_SQL} AS is_video,
           {RANK_VALUE_SQL} AS rank_value,
           -- THE TICKET THAT CLAIMS THIS POST, carried on the row itself. The
           -- Overview badge reads T.postTitle, inverted from /api/editors' matched
           -- posts — which only covers posts whose ticket also carries an EDITOR
           -- credit, and only for the editors that payload returned. The Posts
           -- browser pages the whole corpus, so it needs the ticket per row or the
           -- expand card would be empty on exactly the rows worth expanding.
           tkc.clickup_task_id AS ticket_task_id,
           tkc.clickup_url     AS ticket_url,
           tkc.title           AS ticket_title,
           tkc.clickup_status  AS ticket_status,
           tkc.created_by      AS ticket_created_by,
           ed.person_id        AS editor_id,
           edp.display_name    AS editor_name
    FROM posts p
    JOIN lm ON lm.post_id = p.post_id
    LEFT JOIN posts tk ON tk.source = 'clickup'
                      AND tk.post_key IS NOT NULL
                      AND tk.post_key = COALESCE(p.post_key, post_key(p.permalink))
    LEFT JOIN content tkc ON tkc.content_id = tk.content_id
    LEFT JOIN credits ed ON ed.content_id = tkc.content_id AND LOWER(ed.role) = 'editor'
    LEFT JOIN people  edp ON edp.person_id = ed.person_id
    LEFT JOIN content cap ON cap.content_id = p.content_id
    WHERE {' AND '.join(where)}
    ORDER BY {order_by}
    LIMIT ? OFFSET ?
    """
    params.extend([limit, max(0, int(offset or 0))])
    with db_conn() as conn:
        rows = conn.execute(sql, params).fetchall()
    return {
        "count": len(rows),
        "offset": offset,
        "rows": [
            {
                "post_id": r["post_id"],
                "platform": r["platform"],
                "handle": r["handle"],
                "handle_type": _segment(r["handle"]),
                "tier": _tier(r["handle"], r["brand"]),
                "post_format": r["post_format"],
                "is_video": bool(r["is_video"]),
                "rank_metric": "views",   # one metric for every format
                # caption-as-identity: cleaned for display, None -> caller falls back
                "display_title": display_title(r["caption"]),
                "views": r["views"],
                "views_are_impressions": bool(r["views_are_impressions"]),
                "impressions": r["impressions"],
                "reach": r["reach"],
                "permalink": r["permalink"],
                "published_at": r["published_at"],
                # The claiming ticket, or nulls. `ticket_task_id` present == this
                # post is assigned; the Posts browser reads exactly that.
                "ticket_task_id": r["ticket_task_id"],
                "ticket_url": r["ticket_url"],
                "ticket_title": r["ticket_title"],
                "ticket_status": r["ticket_status"],
                "ticket_created_by": r["ticket_created_by"],
                "editor_id": r["editor_id"],
                "editor_name": r["editor_name"],
            }
            for r in rows
        ],
    }


@app.get("/api/channels")
def channels(
    platform: Optional[str] = None,
    format: Optional[str] = Query(None, description="exact post_format"),
    start: Optional[str] = Query(None, description="published_at >= (ISO date)"),
    end: Optional[str] = Query(None, description="published_at <= (ISO date)"),
    include_replies: bool = False,
    # Comma-separated A.I.R. portfolio names; empty/None = every portfolio.
    # A PLAIN default, not Query(...), so the endpoint stays callable as an
    # ordinary function — which is how every test in tests/web calls it.
    portfolios: Optional[str] = None,
    limit: int = Query(DEFAULT_LIMIT, ge=1, le=MAX_LIMIT),
) -> dict:
    """CHANNELS ranked by total views, with post counts. A channel is a
    (platform, handle) pair. Honors the SAME date/platform/format filters as
    every other panel.

    THE GRAIN IS (platform, handle), NOT handle (fixed 2026-09-24). This query
    used to `GROUP BY p.handle` and hand the UI a `GROUP_CONCAT(DISTINCT
    p.platform)` to pick an icon from, which meant one row stood for an account
    on up to six networks and was labelled with whichever platform sorted first.
    Measured on production the day it was fixed: 143 real channels rendered as
    108 rows, so 35 channels were not merely mislabelled, they were invisible,
    and "FounderHQ Video Experience" was a single row summing Facebook, Instagram,
    TikTok, X and YouTube under a Facebook icon. Posting on Instagram and
    posting on YouTube are different acts by different people; they do not share
    a row.

    `brand` rides along because A.I.R.'s brand is per HANDLE and is what decides
    the tier — see web/handles.tier.
    """
    fwhere, params = _post_filters(platform, format, start, end, include_replies,
                                   portfolios=portfolios)
    # TRIM: a whitespace-only handle rendered as a blank row with 260 posts
    # behind it. NULL was already excluded; empty was not.
    where = ["lm.post_id IS NOT NULL", "TRIM(COALESCE(p.handle, '')) <> ''", *fwhere]

    # COALESCE every metric to 0 BEFORE summing (non-video rows have NULL views),
    # and CAST the totals to INTEGER so the ranking + JSON never see NULL/float.
    # Views are EFFECTIVE views (static formats contribute impressions) — the ONE
    # cross-platform view number; see the `total_impressions` note below.
    sql = f"""
    {LATEST_METRICS_CTE}
    SELECT p.platform                                      AS platform,
           -- IDENTITY IS (platform, handle) CASE-INSENSITIVELY, and NOTHING ELSE.
           -- This grouped by brand and portfolio too, which split ONE account
           -- into a branded row and an unbranded one the moment some of its
           -- posts carried A.I.R.'s brand and some did not. Measured 2026-09-26:
           --   Founder Prime | FounderHQ   | 408 posts
           --   Founder Prime | (none)    | 266 posts     <- same account
           -- and separately `founderhq` vs `FounderHQ`, because A.I.R. writes the
           -- platform username and Sprout writes a display name with different
           -- casing. 24 of 200 rows were the same account twice.
           -- MAX() picks the display casing and the brand deterministically; a
           -- branded post brands the channel, which is right — brand is a
           -- property of the HANDLE, not of an individual post.
           MAX(p.handle)                                    AS handle,
           MAX(p.brand)                                     AS brand,
           MAX(p.portfolio)                                 AS portfolio,
           COUNT(DISTINCT p.post_id)                       AS posts,
           CAST(SUM(COALESCE({EFFECTIVE_VIEWS_SQL}, 0)) AS INTEGER) AS total_views,
           CAST(SUM(COALESCE(lm.impressions, 0)) AS INTEGER) AS total_impressions,
           MAX(p.published_at)                             AS last_post_at
    FROM posts p
    JOIN lm ON lm.post_id = p.post_id
    WHERE {' AND '.join(where)}
    GROUP BY p.platform, LOWER(TRIM(p.handle))
    ORDER BY total_views DESC, posts DESC, handle
    LIMIT ?
    """
    params.append(limit)
    brand_tiers, tier_meta = _air_brand_tiers()
    with db_conn() as conn:
        rows = conn.execute(sql, params).fetchall()

    return {
        "count": len(rows),
        "tier_source": tier_meta,
        "rows": [
            {
                "handle": r["handle"],
                "handle_type": _segment(r["handle"]),
                "tier": _tier(r["handle"], r["brand"], None, brand_tiers),
                "brand": r["brand"],
                "portfolio": r["portfolio"],
                "tier_from_air": _tier_from_brand(r["brand"], None, brand_tiers) is not None,
                "platform": r["platform"],
                "posts": int(r["posts"] or 0),
                "total_views": int(r["total_views"] or 0),
                # Kept in the payload, no longer a column in the UI. On FB/IG/TT/YT
                # A.I.R. does not populate impressions at all (measured 2026-09-24:
                # mean 0 across 5,795 posts in 30 days); on X and LinkedIn it is
                # views, byte for byte, because those networks report only
                # impressions. `total_views` above already folds impressions in for
                # static formats (web/effective.py). So a second column restated
                # the first, or restated zero, on every platform — which is what
                # the Channels table showed. One number, one meaning.
                "total_impressions": int(r["total_impressions"] or 0),
                "last_post_at": r["last_post_at"],
            }
            for r in rows
        ],
    }


# Per-process cache for the coverage bar's NUMERATOR pass — the expensive half (the
# ~100k-post_key editor matcher). It caches the (person, completed+linked content, date)
# TRIPLES rather than a count, so the date window is applied downstream as a cheap Python
# filter and a range flip never re-pays the matcher. Linked-ness is all-time state (a
# ticket that ever matched a post stays matched), so the pass itself is date-independent;
# it does depend on `include_replies`, which is therefore part of the token.
_editors_linked_cache: dict = {"token": None, "pairs": []}


@app.get("/api/editors")
def editors(
    platform: Optional[str] = None,
    format: Optional[str] = Query(None, description="exact post_format"),
    start: Optional[str] = Query(None, description="published_at >= (ISO date)"),
    end: Optional[str] = Query(None, description="published_at <= (ISO date)"),
    include_replies: bool = False,
    limit: int = Query(MAX_LIMIT, ge=1, le=MAX_LIMIT),
) -> dict:
    """The Editor Impact Tracker: one row per editor.

    THREE STATS, THREE POPULATIONS, EACH LABELLED FOR ITS OWN UNIVERSE. The card used to
    put all three in one visual row under an overloaded word ("linked"), mixing ticket
    grain with content grain and a windowed number with two frozen all-time ones. Nothing
    was miscomputed; the comparison was the lie. Each stat now states which universe it
    counts, and ALL THREE respect the selected range:

      content_count    ALL content attributed to them — ClickUp tickets AND `sprout:`
                       auto-credits. The broad number, and the one where automated agents
                       (Larry, Perplexity) legitimately live: the label says "all
                       attributed content", so a high count reads as legible, not broken.
      completed_count  Their COMPLETED TICKETS — ticket grain only. With `completed_linked`
                       (the subset carrying a matched Live Link) this is the ClickUp
                       coverage bar. Only completed tickets can carry a Live Link, which is
                       what keeps the denominator honest.
      impressions      Actual impressions from metric-bearing linked content (with
                       views/reach/engagement and `linked_items`, its item count).

    TWO DATE AXES, each the semantically correct one for its stat — see `_content_window`.
    The ticket-grain pair windows on the CONTENT date (a ticket that never published still
    has a date); the metric sums window on the matched post's `published_at` (a metric is a
    property of a post). Both sides of the coverage bar share ONE axis, so the numerator
    stays a subset of the denominator and the bar can never exceed 100%.

    The matcher itself is the same everywhere — editor -> credits -> ClickUp content -> its
    Live Link (a clickup post's permalink) -> the SAME permalink on a Sprout post -> that
    post's metrics. Most tickets have no Live Link yet, so coverage is intentionally sparse
    (often 0 of N today). It fills in automatically as Live Links are added upstream.
    """
    # Filters apply to the SPROUT (metric-bearing) side of the join — alias `sp`.
    fwhere, fparams = _post_filters(platform, format, start, end, include_replies, alias="sp")
    sp_where = " AND ".join(["lm.post_id IS NOT NULL", *fwhere])
    # The ticket-grain (content-date) half of the window, shared by the main SELECT's
    # "Total content" union and the ticket-grain aggregates below — one axis, one place.
    cwhere, cparams = _content_window(start, end, alias="c")

    # is_automated is a NEWER column. The read API runs PRAGMA query_only and NEVER applies
    # migrations (those run on the next ingest's init_db) — so a hosted DB can serve requests
    # right after a deploy but BEFORE the next sync adds the column.
    #
    # D3 (gate audit 2026-07-23) — this used to degrade to the literal 0, i.e. "everyone is
    # human", which is the one answer the guarantee forbids: an automated agent (Larry,
    # Perplexity Computers) would rank on the leaderboard as a person with no badge, and
    # silently, because a missing column looks exactly like a corpus of humans.
    #
    # It now FAILS CLOSED to UNKNOWN, not to automated. Treating unresolvable as automated
    # would badge 21 real humans as machines to catch 2 agents (measured 2026-07-27) — trading
    # a machine-as-human error for a human-as-machine one, which is the direction that hurts
    # people. Unknown asserts neither: is_automated is NULL, the payload flags
    # provenance_unverified, and the UI shows its own distinct badge. Agents still never
    # render as human; nobody is called a machine on a metadata gap.
    with db_conn() as _sc:
        _has_automated = any(row["name"] == "is_automated"
                             for row in _sc.execute("PRAGMA table_info(people)"))
    automated_expr = "pe.is_automated" if _has_automated else "NULL"

    # "Total content" windows on the CONTENT date — but a piece of content is "active in the
    # range" if it EITHER carries an in-range content date OR drove an in-range matched post.
    # Windowing on the content date ALONE drops the second case: a ticket that went live before
    # the range but whose Live-Link post published inside it (a re-share) would count 0 content
    # while showing real in-range impressions — and since the list gates row visibility on this
    # number, the whole editor would vanish (slice-1 review, rafael.hart: 0 content / 252,676
    # impressions in a June week). Counting EITHER axis keeps linked_items ⊆ content_count, so
    # no active editor can drop and "Total content" never reads below its own linked basis.
    # `matched` is already the post-date-windowed matcher; `ec` is all credited content.
    # Same window as `cwhere`, aliased to the subquery's `cc` (identical params → cparams).
    ccwhere, _ = _content_window(start, end, alias="cc")
    content_active = "(" + " AND ".join(["1=1", *ccwhere]) + ")"
    # The editor→content→Live-Link→post matcher is shared with /api/editor/{id}/posts.
    sql = f"""
    {LATEST_METRICS_CTE},
    {_editor_match_cte(sp_where)}
    SELECT pe.person_id, pe.display_name, pe.drive_email, {automated_expr} AS is_automated,
           (SELECT COUNT(DISTINCT eca.content_id)
              FROM ec eca JOIN content cc ON cc.content_id = eca.content_id
             WHERE eca.person_id = pe.person_id
               AND ({content_active}
                    OR EXISTS (SELECT 1 FROM matched mm
                                WHERE mm.person_id = eca.person_id
                                  AND mm.content_id = eca.content_id)))
                                                          AS content_count,
           COUNT(DISTINCT matched.content_id)             AS linked_items,
           CAST(COALESCE(SUM(matched.views), 0)       AS INTEGER) AS views,
           CAST(COALESCE(SUM(matched.impressions), 0) AS INTEGER) AS impressions,
           CAST(COALESCE(SUM(matched.reach), 0)       AS INTEGER) AS reach,
           CAST(COALESCE(SUM(matched.engagements), 0) AS INTEGER) AS engagement,
           GROUP_CONCAT(DISTINCT matched.post_id)         AS linked_post_ids,
           -- (post_id, ticket title) per linked post, so the Tracker can show the ClickUp
           -- ticket name on linked rows. (web/ui still reads linked_post_ids -- kept intact.)
           json_group_array(json_object('post_id', matched.post_id, 'title', mct.title))
             FILTER (WHERE matched.post_id IS NOT NULL)    AS linked_posts_json,
           -- windowed post-grain numerator for the banner (same value every row —
           -- a scalar over the already-materialized matched CTE, so the post-grain
           -- stat costs no extra matcher pass)
           (SELECT COUNT(DISTINCT m2.post_id) FROM matched m2) AS matched_posts_win
    FROM people pe
    LEFT JOIN matched ON matched.person_id = pe.person_id
    LEFT JOIN content mct ON mct.content_id = matched.content_id
    WHERE pe.person_id IN (SELECT DISTINCT person_id FROM credits WHERE LOWER(role) = 'editor')
    GROUP BY pe.person_id, pe.display_name, pe.drive_email
    ORDER BY views DESC, linked_items DESC, pe.display_name ASC
    LIMIT ?
    """
    # The coverage bar's NUMERATOR pass: completed credited tickets with >= 1 matched
    # metric-bearing post. Linked-ness is a STATE, not a windowed activity — a ticket that
    # ever matched a post stays matched — so the matcher runs unwindowed and the range is
    # applied to the ticket POPULATION downstream (see `_content_window`). Emitting the
    # (person, content, date) triples rather than a count is what lets a range flip stay a
    # Python filter instead of another ~100k-post_key pass.
    #
    # `sp_where_alltime` carries the SAME reply exclusion the windowed `linked_items` half
    # applies. It used to pass a bare "lm.post_id IS NOT NULL": the bar counted reply-format
    # matches that `linked_items` excluded, so bar and stat could silently disagree. Measured
    # identical on the 2026-07-20 snapshot (Larry 0/0, Corey 20/20, Bram 126/126) —
    # latent, not live — but the two must be derived from one predicate, not two.
    reply_where, reply_params = _post_filters(
        None, None, None, None, include_replies, alias="sp")
    sp_where_alltime = " AND ".join(["lm.post_id IS NOT NULL", *reply_where])
    linked_sql = f"""
    {LATEST_METRICS_CTE},
    {_editor_match_cte(sp_where_alltime)}
    SELECT DISTINCT ma.person_id, ma.content_id,
           substr({_content_date_sql('cst')}, 1, 10) AS ticket_date
    FROM matched ma
    JOIN content cst ON cst.content_id = ma.content_id
    WHERE {status_sql("cst.clickup_status", PUBLISHED_STATUSES)}
    """
    # The denominator needs no matcher at all: completed credited content, distinct,
    # windowed on the SAME content-date axis as the numerator above. (cwhere/cparams are
    # computed once at the top of the function — shared with the main SELECT's union.)
    cwin = ("".join(f" AND {w}" for w in cwhere))
    completed_distinct_sql = f"""
    SELECT COUNT(DISTINCT ec.content_id)
    FROM (SELECT DISTINCT content_id FROM credits WHERE LOWER(role) = 'editor') ec
    JOIN content c ON c.content_id = ec.content_id
    WHERE {status_sql("c.clickup_status", PUBLISHED_STATUSES)}{cwin}
    """
    # Per-editor ticket-grain counts, windowed on the content-date axis. No matcher pass
    # is involved (these are populations, not matches), so this is a plain grouped scan.
    # `undated` is the honesty footnote: credited content the COALESCE cannot date at all
    # (2.2% on the Jul-20 snapshot). Those rows fall out of EVERY window, so they are
    # counted and surfaced rather than silently vanishing when a range is set.
    # content_count is NOT here — it counts content active on EITHER axis and rides the main
    # SELECT (which has `matched`). These are the pure content-date populations for the bar.
    ticket_grain_sql = f"""
    SELECT cr.person_id,
           COUNT(DISTINCT CASE WHEN {status_sql("c.clickup_status", PUBLISHED_STATUSES)}
                               THEN cr.content_id END) AS completed_count,
           COUNT(DISTINCT CASE WHEN c.clickup_status IS NULL
                               THEN cr.content_id END) AS unstatused_count,
           COUNT(DISTINCT CASE WHEN cr.attribution_method = 'asset_provider_fallback'
                               THEN cr.content_id END) AS fallback_items
    FROM credits cr
    JOIN content c ON c.content_id = cr.content_id
    WHERE LOWER(cr.role) = 'editor'{cwin}
    GROUP BY cr.person_id
    """
    undated_sql = f"""
    SELECT COUNT(DISTINCT ec.content_id)
    FROM (SELECT DISTINCT content_id FROM credits WHERE LOWER(role) = 'editor') ec
    JOIN content c ON c.content_id = ec.content_id
    WHERE {_content_date_sql('c')} IS NULL
    """
    # Post-grain denominator under the ACTIVE filters — no post_key needed (the
    # matched_posts numerator rides the MAIN statement as a scalar subselect).
    metric_posts_sql = f"""
    {LATEST_METRICS_CTE}
    SELECT COUNT(*) FROM posts sp JOIN lm ON lm.post_id = sp.post_id WHERE {sp_where}
    """

    from web import syncjob  # noqa: PLC0415 — cheap checkpoint-mtime token (a stat)
    with db_conn() as conn:
        # post_key(): per-platform id extraction lives in Python; expose it to the SQL
        # join so both sides reduce to the same (platform, post_id) key.
        conn.create_function("post_key", 1, post_key, deterministic=True)
        # Bind order = the order the `?`s appear in `sql`: fparams (the matcher sp_where at
        # the top), then cparams (the content_active window in the content_count subselect),
        # then LIMIT.
        rows = conn.execute(sql, fparams + cparams + [limit]).fetchall()

        # Token: sync checkpoint mtime (changes every hosted sync, even for in-place
        # ON CONFLICT rewrites) + cheap table fingerprints (row counts + latest capture
        # — catches direct writes where no sync checkpoint moves, e.g. tests, manual
        # runs, DB swaps) + the DB path itself.
        # include_replies rides the token: it changes the matcher's predicate, so the two
        # settings are genuinely different passes and must not share one cache slot.
        token = (str(db_path()), syncjob.data_version(), include_replies, *conn.execute(
            "SELECT (SELECT COUNT(*) FROM credits), (SELECT COUNT(*) FROM content),"
            "       (SELECT COUNT(*) FROM posts), (SELECT COUNT(*) FROM post_metrics),"
            "       (SELECT MAX(captured_at) FROM post_metrics)"
        ).fetchone())
        if _editors_linked_cache.get("token") != token:
            _editors_linked_cache.update({
                "token": token,
                "pairs": [(r["person_id"], r["content_id"], r["ticket_date"])
                          for r in conn.execute(linked_sql, reply_params)],
            })
        # Window the cached triples on the content-date axis — the SAME axis the
        # denominator below uses, so the numerator stays a subset of it.
        completed_linked_by_person: dict = {}
        team_linked_ids: set = set()
        for pid, cid, tdate in _editors_linked_cache["pairs"]:
            if start and (tdate is None or tdate < start):
                continue
            if end and (tdate is None or tdate > end):
                continue
            completed_linked_by_person.setdefault(pid, set()).add(cid)
            team_linked_ids.add(cid)
        completed_linked_by_person = {p: len(s) for p, s in completed_linked_by_person.items()}
        completed_distinct = int(conn.execute(completed_distinct_sql, cparams).fetchone()[0] or 0)
        ticket_grain = {r["person_id"]: r for r in conn.execute(ticket_grain_sql, cparams)}
        undated = int(conn.execute(undated_sql).fetchone()[0] or 0)
        metric_posts = int(conn.execute(metric_posts_sql, fparams).fetchone()[0] or 0)
        # All-up hygiene count: main-pipeline tickets at asset-expected statuses
        # with NO Drive link anywhere (own row or a task-id sibling) — the
        # matcher can't see those creatives. One number for the Editors banner.
        marks = ", ".join("?" for _ in ASSET_EXPECTED_STATUSES)
        needs_asset_all = conn.execute(
            f"""
            SELECT COUNT(DISTINCT COALESCE(c.clickup_task_id, c.content_id))
            FROM content c
            WHERE c.pipeline = 'main' AND c.origin = 'clickup'
              AND c.clickup_status IN ({marks})
              AND c.source_drive_url IS NULL
              AND NOT EXISTS (SELECT 1 FROM content s
                              WHERE s.clickup_task_id = c.clickup_task_id
                                AND s.source_drive_url IS NOT NULL)
            """,
            list(ASSET_EXPECTED_STATUSES),
        ).fetchone()[0]

    out = []
    tot_content = tot_linked = tot_fallback = tot_completed = 0
    empty_grain = {"completed_count": 0, "unstatused_count": 0, "fallback_items": 0}
    for r in rows:
        # content_count (active on either axis) rides the main row. The ticket-grain row
        # (completed/unstatused/fallback, content-date only) may be absent when the editor
        # has nothing dated in the window — a real zero for the bar, not missing data.
        g = ticket_grain.get(r["person_id"], empty_grain)
        cc = int(r["content_count"] or 0)
        li = int(r["linked_items"] or 0)
        tot_content += cc
        tot_linked += li
        tot_fallback += int(g["fallback_items"] or 0)
        tot_completed += int(g["completed_count"] or 0)
        out.append({
            "person_id": r["person_id"],
            "display_name": r["display_name"] or r["person_id"],
            "email": r["drive_email"],
            # non-human automated entities (Larry, Perplexity) rank inline but tag visibly.
            # TRI-STATE (D3): True = automated, False = confirmed human, None = the
            # is_automated column could not be resolved this request, so we assert NEITHER.
            # None must never be coerced to False downstream — that is the fail-open this
            # replaced; `provenance_unverified` carries the same fact as a plain boolean for
            # consumers that would rather not reason about a nullable flag.
            "is_automated": None if r["is_automated"] is None else bool(r["is_automated"]),
            "provenance_unverified": r["is_automated"] is None,
            # ALL attributed content in range — ClickUp tickets AND sprout: auto-credits.
            "content_count": cc,
            "completed_count": int(g["completed_count"] or 0),
            # ticket grain: completed tickets in range with >= 1 matched post — a strict
            # subset of completed_count (one axis), so the bar can never exceed 100%.
            "completed_linked": completed_linked_by_person.get(r["person_id"], 0),
            "unstatused_count": int(g["unstatused_count"] or 0),
            "fallback_items": int(g["fallback_items"] or 0),
            "linked_items": li,
            "views": int(r["views"] or 0),
            "impressions": int(r["impressions"] or 0),
            "reach": int(r["reach"] or 0),
            "engagement": int(r["engagement"] or 0),
            "linked_post_ids": [s for s in (r["linked_post_ids"] or "").split(",") if s],
            "linked_posts": _dedup_linked_posts(r["linked_posts_json"]),
        })
    return {
        "count": len(out),
        "rows": out,
        "totals": {
            "editors": len(out),
            "content_count": tot_content,
            "completed_count": tot_completed,
            "linked_items": tot_linked,
            "fallback_items": tot_fallback,
            # TICKET GRAIN (windowed, cross-editor DISTINCT — not the per-editor sums,
            # which double-count multi-credited content): the banner's single-grain pair.
            "completed_distinct": completed_distinct,
            "completed_linked": len(team_linked_ids),
            # credited content the content-date COALESCE cannot date at all, so it sits
            # outside every window. Surfaced, not swallowed (see _content_date_sql).
            "undated": undated,
            # POST GRAIN (windowed by the active filters): matched metric posts over all
            # metric-bearing posts in the same window — the banner's second, labeled stat.
            "matched_posts": int(rows[0]["matched_posts_win"] or 0) if rows else 0,
            "metric_posts": metric_posts,
            # pipeline-wide (not just credited content): tickets at statuses
            # where an asset should exist, with no Drive link to point the
            # matcher at — the count the Editors banner surfaces.
            "needs_asset": int(needs_asset_all or 0),
        },
    }


@app.get("/api/editor/{person_id}/posts")
def editor_posts(
    person_id: str,
    platform: Optional[str] = None,
    format: Optional[str] = Query(None, description="exact post_format"),
    start: Optional[str] = Query(None, description="published_at >= (ISO date)"),
    end: Optional[str] = Query(None, description="published_at <= (ISO date)"),
    include_replies: bool = False,
) -> dict:
    """ONE editor's individual credited posts — the per-item view behind the Profile
    work-table + worklist.

    Reuses the EXACT /api/editors matcher (`_editor_match_cte`, post_key join), scoped to
    this person. CLASSIFICATION is all-time — linked-ness is a state, not an activity:
      • linked     — a Live Link whose post_key matches a published (metric-bearing) post,
                     EVER. A row stays linked no matter which range is selected.
      • needs_link — no Live Link, OR a Live Link that matches no post at all: the worklist.

    EVERY credited item is returned, always (unlinked items are SHOWN, not hidden). What the
    range changes is which of them the STATS count — and the payload keeps the two apart
    rather than picking one and lying about the other:

      • STATS — `content`, `completed`, `completed_linked`, `unstatused`, `fallback` count
        only rows in range, on the CONTENT-date axis, using the same definition
        /api/editors applies. That is what makes the profile's coverage strip and the
        card's coverage bar read the SAME numbers for the same editor at every range.
        Before 2026-07-22 this side ran window-stable while the card's stat moved, so the
        two screens disagreed at 30d.
      • QUEUES — `needs_link` (the worklist) and `needs_asset` stay ALL-TIME by design.
        They are work to be done, not a measurement: narrowing the range must not make a
        ticket that still needs a Live Link disappear from the list of tickets that need
        one. Tested explicitly (test_needs_link_count_stable_across_windows).

    Each row carries both scope flags, so the UI never has to guess which universe it is
    rendering: `in_range` (content-date, the stats' axis) and `in_window` (the matched
    POST's published_at — a metric belongs to a post, so that is the axis that nulls out
    views/impressions/reach/engagement for a post outside the range).
    """
    # The post-date window is applied at DISPLAY time (an in_window flag), NOT inside the
    # matcher — so `matched` below is all-time. `1=1` keeps it valid when no filters are set.
    fwhere, fparams = _post_filters(platform, format, start, end, include_replies, alias="sp")
    in_window = "(" + " AND ".join(["1=1", *fwhere]) + ")"
    # The content-date window scopes which items the STATS count. Applied as a per-row FLAG,
    # not a WHERE — the rows themselves stay all-time so the worklist keeps its guarantee.
    cwhere, cparams = _content_window(start, end, alias="c")
    in_range = "(" + " AND ".join(["1=1", *cwhere]) + ")"
    # The matcher must carry the SAME reply exclusion /api/editors applies, or a reply-format
    # match could count as linked here and not there — the two screens would disagree on a
    # row. (No live divergence on the 2026-07-20 snapshot; closed so it cannot open.)
    reply_where, reply_params = _post_filters(
        None, None, None, None, include_replies, alias="sp")
    sp_where_profile = " AND ".join(["lm.post_id IS NOT NULL", *reply_where])

    # clickup_status is a newer column. The read API never runs migrations (those happen on
    # the next ingest's init_db), so a DB that predates it must degrade to NULL rather than
    # error — keeping the work-table graceful until the operator re-ingests.
    with db_conn() as _sc:
        _has_status = any(row["name"] == "clickup_status"
                          for row in _sc.execute("PRAGMA table_info(content)"))
    status_expr = "c.clickup_status" if _has_status else "NULL"

    # BIND ORDER follows the order the `?`s appear in the SQL TEXT:
    #   1. person_id     — `ec` inside the matcher CTE (scope_person=True), which comes first
    #   2. reply_params  — the matcher's `mp` predicate, later in the same CTE block
    #   3. fparams       — the in_window CASE in the SELECT list
    #   4. cparams       — the in_range CASE, immediately after it
    sql = f"""
    {LATEST_METRICS_CTE},
    {_editor_match_cte(sp_where_profile, scope_person=True)}
    SELECT
      ec.content_id,
      c.title,
      {status_expr} AS clickup_status,
      cr.attribution_method,
      -- deep link to the ClickUp ticket (worklist): the credited row's url, or a sibling
      -- sharing the same clickup_task_id (file-link tickets keep the url on the task row).
      COALESCE(c.clickup_url,
               (SELECT s.clickup_url FROM content s
                 WHERE s.clickup_task_id = c.clickup_task_id AND s.clickup_url IS NOT NULL
                 LIMIT 1))                                  AS clickup_url,
      EXISTS (SELECT 1 FROM link WHERE link.content_id = ec.content_id) AS has_live_link,
      -- the asset link: the credited row's own Drive url, or any sibling's
      -- (file-link tickets keep the url on the file-keyed content row).
      COALESCE(c.source_drive_url,
               (SELECT s2.source_drive_url FROM content s2
                 WHERE s2.clickup_task_id = c.clickup_task_id
                   AND s2.source_drive_url IS NOT NULL LIMIT 1)) AS asset_url,
      matched.post_id,
      matched.views, matched.views_are_impressions,
      matched.impressions, matched.reach, matched.engagements,
      sp.platform, sp.handle, sp.post_format, sp.permalink, sp.published_at,
      scap.title AS post_caption,
      CASE WHEN {in_window} THEN 1 ELSE 0 END             AS in_window,
      -- content-date axis: does this item count toward the range-scoped STATS?
      CASE WHEN {in_range} THEN 1 ELSE 0 END              AS in_range,
      -- low-confidence marker: the Live Link for this content was scraped from a comment
      -- (permalink_source='comment'), not the structured ClickUp field. (field-wins means a
      -- field link never coexists with a comment one, so this can't false-positive.)
      EXISTS (SELECT 1 FROM posts cp JOIN content cc ON cc.content_id = cp.content_id
              WHERE cp.permalink_source = 'comment' AND cc.clickup_task_id = c.clickup_task_id)
                                                          AS via_comment
    FROM ec
    JOIN content c   ON c.content_id = ec.content_id
    LEFT JOIN credits cr ON cr.content_id = ec.content_id AND cr.person_id = ec.person_id
                         AND LOWER(cr.role) = 'editor'
    LEFT JOIN matched   ON matched.content_id = ec.content_id
    LEFT JOIN posts sp  ON sp.post_id = matched.post_id
    LEFT JOIN content scap ON scap.content_id = sp.content_id
    """
    with db_conn() as conn:
        conn.create_function("post_key", 1, post_key, deterministic=True)
        person = conn.execute(
            "SELECT person_id, display_name, drive_email FROM people WHERE person_id = ?",
            (person_id,),
        ).fetchone()
        is_editor = conn.execute(
            "SELECT 1 FROM credits WHERE person_id = ? AND LOWER(role) = 'editor' LIMIT 1",
            (person_id,),
        ).fetchone()
        if not is_editor:
            raise HTTPException(status_code=404, detail="editor not found")
        t0 = perf_counter()
        rows = conn.execute(sql, [person_id] + reply_params + fparams + cparams).fetchall()
        query_ms = round((perf_counter() - t0) * 1000, 2)

    out = []
    for r in rows:
        linked = r["post_id"] is not None              # all-time match (matcher ran unfiltered)
        inwin = linked and bool(r["in_window"])         # is the matched post inside the active window?
        fmt = r["post_format"]
        has_asset = bool(r["asset_url"])
        out.append({
            "content_id": r["content_id"],
            "title": r["title"],
            "attribution_method": r["attribution_method"] or "assignee",
            # THREE states, not two. `needs_link` used to mean BOTH "no Live Link"
            # and "a Live Link we cannot resolve", which put work an editor had
            # ALREADY DONE back on their worklist. Measured 2026-08-21: 62 of the
            # 511 completed tickets in the queue carried a link the editor pasted
            # and Pulse could not read (28 opaque Facebook URLs, 34 posts
            # published before the Sprout floor). That is our bug, not their
            # backlog, and it inflated the visible worklist by 12%.
            #   linked          — a Live Link that resolves to a metric-bearing post
            #   link_unresolved — a Live Link EXISTS but we cannot resolve it: OURS
            #   needs_link      — no Live Link at all: genuinely the editor's
            "link_state": ("linked" if linked
                           else "link_unresolved" if r["has_live_link"]
                           else "needs_link"),
            # Kept so existing callers/filters do not change meaning mid-flight;
            # `link_state` is the field that tells the truth.
            "status": "linked" if linked else "needs_link",   # ALL-TIME — worklist is window-stable
            "clickup_status": r["clickup_status"],            # ClickUp pipeline status (per-ticket; null until re-ingest)
            "has_live_link": bool(r["has_live_link"]),
            "has_asset_link": has_asset,
            # the hygiene flag: an asset SHOULD exist at this status but no
            # Drive link points at it — the matcher can't see the creative.
            "needs_asset": (not has_asset) and (r["clickup_status"] in ASSET_EXPECTED_STATUSES),
            "live_link_matched": linked,
            "via_comment": linked and bool(r["via_comment"]),  # low-confidence: Live Link from a comment
            "in_window": inwin,                                # the metrics below apply only when true
            "in_range": bool(r["in_range"]),                   # counts toward the range-scoped stats
            "clickup_url": r["clickup_url"],
            "post_id": r["post_id"],
            "platform": r["platform"] if linked else None,
            "handle": r["handle"] if linked else None,
            "handle_type": _segment(r["handle"]) if linked else None,
            "post_format": fmt if linked else None,
            "is_video": _is_video(fmt) if linked else None,
            "permalink": r["permalink"] if linked else None,
            # the matched post's CAPTION, cleaned — the fallback identity when the
            # ticket carries no title (ticket titles stay the primary name).
            "post_display_title": display_title(r["post_caption"]) if linked else None,
            "published_at": r["published_at"] if linked else None,
            # metrics are scoped to the active window — nulled out when the post is out of range.
            "views": r["views"] if inwin else None,
            "views_are_impressions": bool(r["views_are_impressions"]) if inwin else False,
            "impressions": r["impressions"] if inwin else None,
            "reach": r["reach"] if inwin else None,
            "engagement": r["engagements"] if inwin else None,
        })

    # Rank: linked first (by format-aware rank metric, desc), then needs-link by title.
    def rank_value(o: dict) -> int:
        if o["status"] != "linked":
            return -1
        return (o["views"] or 0) if o["is_video"] else (o["impressions"] or 0)

    out.sort(key=lambda o: (0 if o["status"] == "linked" else 1, -rank_value(o), (o["title"] or "").lower()))

    # Totals dedup by content_id, so multi-post content counts once (matches /api/editors).
    #
    # "Total content" counts content ACTIVE on EITHER axis — content whose own date is in
    # range OR content with a matched post in range — the same union /api/editors uses, so
    # the two screens' headline agrees AND no linked-in-range item is missing from the count
    # (slice-1 review). in_range is the content-date axis; (linked AND in_window) is a
    # matched post in range — together they mirror the card's `content_active OR EXISTS(matched)`.
    active = [o for o in out if o["in_range"] or (o["status"] == "linked" and o["in_window"])]
    content_ids = {o["content_id"] for o in active}
    # Every OTHER stat stays pure content-date (in_range), so completed_linked ⊆ completed
    # and the coverage strip equals the card's bar exactly (both halves one axis, no clamp).
    scoped = [o for o in out if o["in_range"]]
    linked_ids = {o["content_id"] for o in scoped if o["status"] == "linked"}
    fallback_ids = {o["content_id"] for o in scoped if o["attribution_method"] == "asset_provider_fallback"}
    # Coverage denominator honesty: only COMPLETED tickets can carry a Live Link.
    completed_ids = {o["content_id"] for o in scoped
                     if matches_status(o["clickup_status"], PUBLISHED_STATUSES)}
    unstatused_ids = {o["content_id"] for o in scoped if not o["clickup_status"]}
    # QUEUES are all-time on purpose (see the docstring): narrowing the range must not
    # empty the list of work that still needs doing.
    all_ids = {o["content_id"] for o in out}
    all_linked_ids = {o["content_id"] for o in out if o["status"] == "linked"}
    needs_asset_ids = {o["content_id"] for o in out if o["needs_asset"]}
    unresolved_ids = {o["content_id"] for o in out if o["link_state"] == "link_unresolved"}
    return {
        "person_id": person_id,
        "display_name": (person["display_name"] if person else None) or person_id,
        "email": person["drive_email"] if person else None,
        "count": len(out),
        "query_ms": query_ms,
        "totals": {
            # --- STATS: range-scoped, equal to the card's. `content` = active-on-either-axis
            #     (union); the rest are pure content-date so the bar can't exceed 100%. ---
            "content": len(content_ids),
            "completed": len(completed_ids),
            "unstatused": len(unstatused_ids),
            "linked": len(linked_ids),
            # ticket grain: linked AND completed — a strict subset of `completed`, so
            # the profile coverage bar compares like with like (no clamp needed).
            "completed_linked": len(linked_ids & completed_ids),
            # linked items not (yet) marked complete in ClickUp — the bar clamps
            # at 100% and notes these instead of pretending >100% coverage.
            "linked_not_complete": len(linked_ids - completed_ids),
            "fallback": len(fallback_ids),
            # --- QUEUES: all-time by design, so work never hides behind a date filter ---
            # `needs_link` is now TRULY-ABSENT ONLY. Rows whose Live Link exists
            # but does not resolve are counted separately as `link_unresolved`,
            # because telling an editor to go find a link they already found is
            # the single most misleading thing this screen can do. Coverage math
            # is untouched: `completed_linked` still requires a resolved post, so
            # the bar means exactly what it meant before.
            "needs_link": len(all_ids - all_linked_ids - unresolved_ids),
            "link_unresolved": len(unresolved_ids),
            "needs_asset": len(needs_asset_ids),
            # the all-time denominator behind the queues, so the UI can say which
            # universe each tab counts instead of leaving two numbers to be compared blind.
            "content_all_time": len(all_ids),
        },
        "rows": out,
    }


def _status_label(status: Optional[str]) -> str:
    """Title-case a ClickUp status for display, preserving multi-word phrasing
    ('ready to post' -> 'Ready To Post')."""
    return " ".join(w.capitalize() for w in (status or "").split())


@app.get("/api/pipeline")
def pipeline() -> dict:
    """View B — ClickUp production-pipeline HYGIENE (counts + Live-Link coverage).

    Pure counts from the `pipeline_funnel` snapshot (refreshed by the ClickUp sync) —
    NO metrics join. Answers 'what's in the pipeline and where', plus the headline
    hygiene number: what % of COMPLETED tickets carry a Live Link, and how many don't
    (the worklist). Intentionally NOT scoped by the dashboard's platform/date filters —
    this is global pipeline state, not performance (that's View A's job)."""
    with db_conn() as conn:
        try:
            rows = conn.execute(
                "SELECT status, ord, tickets, with_link, captured_at "
                "FROM pipeline_funnel ORDER BY ord, status"
            ).fetchall()
        except sqlite3.OperationalError:
            rows = []  # snapshot not built yet (no ClickUp sync has run)
    funnel = [
        {"status": r["status"], "label": _status_label(r["status"]),
         "tickets": r["tickets"], "with_link": r["with_link"]}
        for r in rows
    ]
    complete = next((r for r in rows
                     if matches_status(r["status"], PUBLISHED_STATUSES)), None)
    ct = complete["tickets"] if complete else 0
    wl = complete["with_link"] if complete else 0
    return {
        "funnel": funnel,
        "total_tickets": sum(r["tickets"] for r in rows),
        "hygiene": {
            "complete_tickets": ct,
            "with_link": wl,
            "missing_link": ct - wl,
            "pct_with_link": round(wl / ct * 100) if ct else 0,
        },
        "captured_at": rows[0]["captured_at"] if rows else None,
    }


# The join-integrity readiness gate: "most content joined" = at least this share of
# Live-Link posts merging to a metric-bearing Sprout post. Chosen from the product bar
# (the Insights screen's stated target), NOT tuned to the current data — if the measured
# rate lands under it, the gate honestly stays unmet and the screen says so.
JOIN_INTEGRITY_THRESHOLD = 0.80

# The "Attribution coverage" gate threshold. The gate used to be computed CLIENT-side
# as editorTotals.linked_items / content_count — a WINDOWED numerator (linked_items
# reacts to the date filter) over an ALL-TIME denominator (content_count does not).
# The same data therefore read 57% on a 30-day view and 86% unfiltered. It is now
# server-computed here, all-time on both sides and cross-editor DISTINCT (the Editors
# banner's discipline — one grain per stat, no double-counting the per-editor sums),
# so the number is filter-independent and honest.
ATTRIBUTION_COVERAGE_THRESHOLD = 0.60

# Filter-independent, memoized per data_version (the _editors_alltime_cache pattern):
# all-time, cross-editor DISTINCT content->metric coverage. Recomputing the ~100k-
# post_key editor matcher on every readiness fetch would be wasteful; the number only
# moves when the data does.
_coverage_cache: dict = {"token": None, "content_all": 0, "linked_all": 0}


@app.get("/api/insights/readiness")
def insights_readiness() -> dict:
    """Phase-5 'Join integrity' gate, SERVER-COMPUTED (it was a hardcoded met:false
    constant in the UI — nothing measured it).

    What it measures — the permalink merge the gate has always described:
      live_link  ClickUp Live-Link posts (source='clickup', permalink present, not
                 scheduled): how many post_key-resolve, and how many MERGE to a
                 metric-bearing Sprout post sharing the key. The denominator is posts
                 that carry a permalink to merge — Kliper rows carry none (structural:
                 clip productions, not published URLs) and are reported separately
                 rather than silently mixed in.
      air_attach secondary evidence, not gating: how many FB+IG Sprout posts carry
                 A.I.R. (source_system='meta') actuals — 'pending' until the first
                 air_meta sync lands rows.

    The driver-model flag (DRIVER_MODEL_ENABLED) is exposed so the screen can show the
    real config state; the model itself is future work, and the flag only ever matters
    once every readiness gate is genuinely met."""
    with db_conn() as conn:
        conn.create_function("post_key", 1, post_key, deterministic=True)
        r = conn.execute(f"""
        {LATEST_METRICS_CTE},
        cu AS (SELECT post_key(permalink) AS k
               FROM posts
               WHERE source = 'clickup' AND permalink IS NOT NULL
                 AND COALESCE(post_state, 'published') != 'scheduled'),
        -- NB: no `post_key(...) IS NOT NULL` predicate here — SQLite does not CSE
        -- deterministic UDFs, so repeating the call in WHERE doubles ~45k Python
        -- invocations. A NULL in sk is harmless: `cu.k IN (SELECT k FROM sk)` then
        -- yields NULL for misses, and `cu.k IS NOT NULL AND NULL` sums as 0.
        sk AS (SELECT DISTINCT post_key(sp.permalink) AS k
               FROM posts sp JOIN lm ON lm.post_id = sp.post_id
               WHERE sp.permalink IS NOT NULL)
        SELECT COUNT(*)                                          AS total,
               COALESCE(SUM(cu.k IS NOT NULL), 0)                AS keyed,
               COALESCE(SUM(cu.k IS NOT NULL
                            AND cu.k IN (SELECT k FROM sk)), 0)  AS merged
        FROM cu
        """).fetchone()
        kliper = conn.execute(
            "SELECT COUNT(*) AS n, COALESCE(SUM(permalink IS NOT NULL AND permalink != ''), 0) AS with_permalink "
            "FROM posts WHERE source = 'kliper'"
        ).fetchone()
        air = conn.execute(
            """
            SELECT COUNT(DISTINCT p.post_id) AS platform_posts,
                   COUNT(DISTINCT m.post_id) AS with_meta
            FROM posts p
            LEFT JOIN (SELECT DISTINCT post_id FROM post_metrics
                       WHERE source_system = 'meta') m ON m.post_id = p.post_id
            WHERE p.source = 'sprout' AND p.platform IN ('facebook', 'instagram')
            """
        ).fetchone()

        # Attribution coverage — all-time, cross-editor DISTINCT, filter-independent.
        # Reuses the canonical editor matcher (_editor_match_cte, the SAME join the
        # Editors screen uses), so numerator and denominator share one grain. Memoized
        # per data_version so the matcher's ~100k post_key calls aren't re-paid per view.
        from web import syncjob  # noqa: PLC0415 — cheap checkpoint-mtime token (a stat)
        # Fingerprint every table the coverage counts read — credits/content (ec),
        # posts (the Live-Link + Sprout join in _editor_match_cte), post_metrics (lm).
        # Mirrors _editors_alltime_cache's token (which includes posts) so a direct
        # write / DB swap that moves posts-only can't serve a stale coverage number.
        cov_token = (str(db_path()), syncjob.data_version(), *conn.execute(
            "SELECT (SELECT COUNT(*) FROM credits), (SELECT COUNT(*) FROM content),"
            "       (SELECT COUNT(*) FROM posts), (SELECT COUNT(*) FROM post_metrics),"
            "       (SELECT MAX(captured_at) FROM post_metrics)").fetchone())
        if _coverage_cache.get("token") != cov_token:
            cov = conn.execute(f"""
            {LATEST_METRICS_CTE},
            {_editor_match_cte("lm.post_id IS NOT NULL")}
            SELECT (SELECT COUNT(DISTINCT content_id) FROM ec)      AS content_all,
                   (SELECT COUNT(DISTINCT content_id) FROM matched) AS linked_all
            """).fetchone()
            _coverage_cache.update({"token": cov_token,
                                    "content_all": int(cov["content_all"] or 0),
                                    "linked_all": int(cov["linked_all"] or 0)})

    total, keyed, merged = int(r["total"]), int(r["keyed"]), int(r["merged"])
    rate = (merged / total) if total else 0.0
    air_posts, air_meta_n = int(air["platform_posts"]), int(air["with_meta"])
    content_all = _coverage_cache["content_all"]
    linked_all = _coverage_cache["linked_all"]
    cov_rate = (linked_all / content_all) if content_all else 0.0
    return {
        "join_integrity": {
            "live_link": {"total": total, "keyed": keyed, "merged": merged,
                          "rate": round(rate, 4)},
            "air_attach": {"platform_posts": air_posts, "with_meta": air_meta_n,
                           "rate": round(air_meta_n / air_posts, 4) if air_posts else 0.0,
                           "status": "active" if air_meta_n else "pending"},
            "kliper": {"posts": int(kliper["n"]),
                       "with_permalink": int(kliper["with_permalink"])},
            "met": rate >= JOIN_INTEGRITY_THRESHOLD,
            "threshold": JOIN_INTEGRITY_THRESHOLD,
        },
        "attribution_coverage": {
            "linked": linked_all, "content": content_all,
            "rate": round(cov_rate, 4),
            "met": cov_rate >= ATTRIBUTION_COVERAGE_THRESHOLD,
            "threshold": ATTRIBUTION_COVERAGE_THRESHOLD,
            # one grain, stated: both counts are all-time and cross-editor DISTINCT,
            # so the gate never changes with the Insights date window.
            "grain": "all-time, cross-editor distinct",
        },
        "driver_model": {
            "enabled_flag": (os.environ.get("DRIVER_MODEL_ENABLED") or "")
                            .strip().lower() in ("1", "true", "yes"),
        },
    }


@app.get("/api/split")
def split(
    platform: Optional[str] = None,
    format: Optional[str] = Query(None, description="exact post_format"),
    start: Optional[str] = Query(None, description="published_at >= (ISO date)"),
    end: Optional[str] = Query(None, description="published_at <= (ISO date)"),
    include_replies: bool = False,
    # Comma-separated A.I.R. portfolio names; empty/None = every portfolio.
    # A PLAIN default, not Query(...), so the endpoint stays callable as an
    # ordinary function — which is how every test in tests/web calls it.
    portfolios: Optional[str] = None,
) -> dict:
    """Main vs alt side-by-side totals: posts, views, impressions, handle count.
    Honors the SAME date/platform/format filters as every other panel."""
    main_clause, main_params = _main_handle_clause()
    fwhere, params = _post_filters(platform, format, start, end, include_replies,
                                   portfolios=portfolios)
    where = ["lm.post_id IS NOT NULL", *fwhere]

    # ONE query. This endpoint used to run THREE full passes of LATEST_METRICS_CTE —
    # a main/alt aggregate, this per-channel aggregate, and a third just to count
    # rows with no A.I.R. portfolio. Measured warm on production: /api/split at
    # ~12.5s against /api/channels at 3.2s on the identical CTE, which is the 3x
    # almost exactly, and the boot path calls split TWICE. Every one of those
    # numbers is derivable from the per-channel rows below, so they are folded in
    # Python instead — a post belongs to exactly one (platform, handle, brand)
    # group, so summing groups cannot double-count.
    # Per-CHANNEL aggregate over the SAME population/filters — feeds the additive
    # four-way `tiers` block. The grain is (platform, handle, brand), not handle
    # alone, for three reasons that all point the same way:
    #   * A.I.R.'s brand is per HANDLE, and one spelling can be the flagship on
    #     Instagram and the Video Experience on Threads — grouping by the name
    #     alone cannot represent that and would have to pick one tier for both.
    #   * `handles` then counts the same thing /api/channels lists, so the
    #     Overview sub-label and the Channels row count can no longer disagree.
    #   * the bucket below stays a pure fold; nothing is re-derived.
    # _tier() still runs in Python (the fallback heuristic needs substring +
    # script detection), but it now receives A.I.R.'s answer and rarely guesses.
    handle_sql = f"""
    {LATEST_METRICS_CTE}
    SELECT p.platform                        AS platform,
           -- Same identity rule as /api/channels: (platform, handle) case-folded.
           -- These two MUST agree — the Overview's "N channels" sub-label and the
           -- Channels row count are the same number by construction.
           MAX(p.handle)                     AS handle,
           MAX(p.brand)                      AS brand,
           MAX(p.portfolio)                  AS portfolio,
           MAX(CASE WHEN {main_clause} THEN 1 ELSE 0 END) AS is_main,
           COUNT(DISTINCT p.post_id)         AS posts,
           SUM(COALESCE({EFFECTIVE_VIEWS_SQL}, 0)) AS total_views,
           SUM(COALESCE(lm.impressions, 0))  AS total_impressions
    FROM posts p
    JOIN lm ON lm.post_id = p.post_id
    WHERE {' AND '.join(where)}
    GROUP BY p.platform, LOWER(TRIM(p.handle))
    """

    brand_tiers, tier_meta = _air_brand_tiers()
    with db_conn() as conn:
        handle_rows = conn.execute(handle_sql, main_params + params).fetchall()

    # main/alt, folded from the same rows. `handles` stays COUNT(DISTINCT handle)
    # — the legacy two-way meaning — rather than the channel count the tiers use,
    # because the fallback web/ui reads this block and has always read it that way.
    _seg: dict = {"main": {"posts": 0, "total_views": 0, "total_impressions": 0, "h": set()},
                  "alt": {"posts": 0, "total_views": 0, "total_impressions": 0, "h": set()}}
    unattributed = 0
    for r in handle_rows:
        b = _seg["main" if r["is_main"] else "alt"]
        b["posts"] += r["posts"] or 0
        b["total_views"] += r["total_views"] or 0
        b["total_impressions"] += r["total_impressions"] or 0
        if r["handle"] is not None:
            b["h"].add(r["handle"])
        if r["portfolio"] is None:
            unattributed += r["posts"] or 0

    def block(seg: str) -> dict:
        b = _seg[seg]
        return {"posts": b["posts"], "handles": len(b["h"]),
                "total_views": b["total_views"], "total_impressions": b["total_impressions"]}

    scope = {"selected": [n.strip() for n in (portfolios or "").split(",") if n.strip()] or ["(all)"],
             "default": DEFAULT_PORTFOLIO, "unattributed": unattributed}

    # Four-way refinement of the SAME rows (additive — main/alt above are untouched
    # for the fallback web/ui). `handles` counts CHANNELS (platform x handle), the
    # same grain /api/channels lists. NULL-handle posts (if any) fall to alt,
    # mirroring the CASE-ELSE in the main/alt query.
    #
    # NOTE the tiers no longer reconcile to main/alt by construction. They used to,
    # because both sides read the same name list. Now the tiers read A.I.R.'s brand
    # and main/alt still reads MAIN_HANDLES, so a handle A.I.R. brands FV
    # International can sit in `alt` above and `international` here. That is the
    # correction, not a defect: main/alt is the legacy two-way split kept alive for
    # the fallback web/ui, and `tiers` is what the dashboard renders.
    tiers = {k: {"posts": 0, "handles": 0, "total_views": 0, "total_impressions": 0}
             for k in TIER_ORDER}
    brand_blocks: dict = {}
    from_brand = 0
    for r in handle_rows:
        bkey = r["brand"] or "(unattributed)"
        bb = brand_blocks.setdefault(bkey, {"posts": 0, "handles": 0, "total_views": 0,
                                            "total_impressions": 0, "portfolio": r["portfolio"]})
        bb["posts"] += r["posts"] or 0
        bb["handles"] += 1 if r["handle"] is not None else 0
        bb["total_views"] += r["total_views"] or 0
        bb["total_impressions"] += r["total_impressions"] or 0
        t = _tier(r["handle"], r["brand"], None, brand_tiers)
        if _tier_from_brand(r["brand"], None, brand_tiers) is not None:
            from_brand += 1
        b = tiers[t]
        b["posts"] += r["posts"] or 0
        # A blank handle is not a CHANNEL — /api/channels excludes it, and these
        # two counts are the same number by construction. Its posts and views
        # still count: the post is real, we just cannot say whose channel it is.
        b["handles"] += 1 if (r["handle"] or "").strip() else 0
        b["total_views"] += r["total_views"] or 0
        b["total_impressions"] += r["total_impressions"] or 0

    return {
        "main": block("main"),
        "alt": block("alt"),
        "tiers": {k: tiers[k] for k in TIER_ORDER},
        # How much of this answer is A.I.R.'s fact vs the name heuristic. Shown
        # nowhere; read by the parity diagnostic and by anyone asking whether the
        # Gate-4 handle reconciliation is finished. 100% is the target.
        "tier_source": {"channels": len(handle_rows), "from_air_brand": from_brand,
                        **tier_meta},
        "portfolio_scope": scope,
        # Per-BRAND blocks, the grain A.I.R.'s hierarchy actually has. `tiers`
        # above stays for the four historic FounderHQ columns; this is what a view
        # spanning more than one portfolio renders from.
        "brands": brand_blocks,
    }


# ---- "Live post highlights" thresholds (rewritten 2026-09-25) --------------
# The old tiles were "fastest climber" (biggest views gain among VIDEO) and
# "sleeper climbing" (biggest impressions gain among NON-video). Two problems:
#   * they read from SPROUT snapshots while the rest of the dashboard had moved
#     to A.I.R., so the headline "what moved" tiles could not be reconciled with
#     any other number on the page;
#   * once views and impressions became ONE metric (web/effective.py), the two
#     tiles were the same ranking on two format subsets — and neither was an
#     anomaly detector. "Biggest absolute gain" is almost always the biggest
#     account's newest post, which nobody needs a tile to learn.
# Now both read A.I.R.'s daily series and each post is measured against ITSELF.
MOVERS_SOURCE = "air"          # the replica's daily capture of A.I.R.'s current state
BREAKOUT_MAX_AGE_DAYS = 7      # "still in its first week"
REACCEL_MIN_AGE_DAYS = 14      # old enough that a surge is genuinely a second wind
REACCEL_MULTIPLE = 3.0         # latest rate must be >= 3x the post's own prior average
REACCEL_MIN_GAIN = 25_000      # ...and clear an absolute floor, so noise cannot win
REACCEL_MIN_SNAPSHOTS = 4      # enough history for "its own average" to mean anything
# How far back the series is read. Bounds the scan (post_metrics is ~6.6M rows and
# grows by one row per post per day), and makes `baseline_per_day` a TRAILING
# average rather than a lifetime one — which is the better benchmark anyway: what
# a post has been doing lately is the thing a surge should be surprising against.
MOVERS_HISTORY_DAYS = 30


# Per-process cache for /api/movers (the velocity-backed read — the recon's 6s bottleneck).
# Keyed on (platform, replies, limit) within the current data-version token; the whole bucket
# resets when the token changes. Token = sync-checkpoint mtime (busts on every sync, the only
# post_metrics writer — robust even under day-anchored in-place captured_at updates) + max
# sprout/meta captured_at (belt-and-suspenders for an out-of-band post_metrics write).
_movers_cache: dict = {"token": None, "by_key": {}}


@app.get("/api/movers")
def movers(
    platform: Optional[str] = None,
    include_replies: bool = False,
    limit: int = Query(5, ge=1, le=50),
) -> dict:
    """Real movement between the two most-recent metric snapshots — the momentum read
    path behind the Overview "Since you last looked" cards.

    This is NOT date-windowed: it answers "what has moved lately", over the latest
    snapshot interval, optionally scoped to one platform (the active pill). Growth comes
    from v_post_metrics_velocity, whose rates are Δt-AWARE (divided by the ACTUAL elapsed
    days between captures), so the UI can label movement honestly ("gained X over ~N
    days") and never imply daily precision. Returns:
      • snapshots / as_of / prev_as_of / interval_days — how deep + how coarse the series
        is, so the cards show the real interval and DEGRADE GRACEFULLY (snapshots < 2 ->
        no movement claims).
      • coverage — posts with a computable velocity under the active filter.
      • movers_video  — top posts by REAL views growth (delta>0), ranked by views/day.
      • movers_static — top NON-video posts by REAL impressions growth (delta>0).
      • crossed_1m (+ _count) — posts that ACTUALLY crossed 1,000,000 views in-interval
        (prev < 1M <= cur), not a static threshold.
    Movement lists require delta>0, so flat and Sprout-revised (negative) rows are excluded.
    """
    where: list[str] = []
    params: list[Any] = []
    if platform:
        where.append("p.platform = ?")
        params.append(platform)
    if not include_replies and EXCLUDED_FORMATS:
        ph = ", ".join("?" for _ in EXCLUDED_FORMATS)
        where.append(f"COALESCE(p.post_format, '') NOT IN ({ph})")
        params.extend(EXCLUDED_FORMATS)
    if NON_CORPUS_FORMATS:   # unconditional — A.I.R. holds none of these
        nph = ", ".join("?" for _ in NON_CORPUS_FORMATS)
        where.append(f"COALESCE(p.post_format, '') NOT IN ({nph})")
        params.extend(NON_CORPUS_FORMATS)
    where_sql = (" AND " + " AND ".join(where)) if where else ""

    # Velocity rows (latest two snapshots per post) joined to post identity + the two
    # underlying readings. IS_VIDEO_SQL is a SELECT alias here; it is referenced only in
    # the OUTER query (SQLite forbids using a SELECT alias in the SAME query's WHERE).
    hist_floor = (datetime.now(timezone.utc)
                  - timedelta(days=MOVERS_HISTORY_DAYS)).isoformat(timespec="seconds")
    base = f"""
      WITH d AS (
        SELECT post_id, captured_at, views,
               ROW_NUMBER() OVER (PARTITION BY post_id ORDER BY captured_at DESC) AS rn,
               COUNT(*)     OVER (PARTITION BY post_id)                           AS n_snaps,
               MIN(captured_at) OVER (PARTITION BY post_id)                       AS first_cap,
               FIRST_VALUE(views) OVER (PARTITION BY post_id ORDER BY captured_at) AS first_views
        FROM post_metrics
        WHERE source_system = '{MOVERS_SOURCE}' AND views IS NOT NULL
          AND captured_at >= '{hist_floor}'
      ),
      cur AS (SELECT * FROM d WHERE rn = 1),
      prv AS (SELECT * FROM d WHERE rn = 2)
      SELECT cur.post_id,
             ROUND(julianday(cur.captured_at) - julianday(prv.captured_at), 2) AS interval_days,
             cur.views - prv.views                                              AS d_views,
             CASE WHEN julianday(cur.captured_at) > julianday(prv.captured_at)
                  THEN ROUND((cur.views - prv.views)
                             / (julianday(cur.captured_at) - julianday(prv.captured_at)), 2) END AS views_per_day,
             -- THE BENCHMARK: this post's OWN average daily gain over everything
             -- BEFORE the latest interval. Self-relative, so a small account's
             -- surge can out-rank a big account's ordinary day.
             CASE WHEN julianday(prv.captured_at) > julianday(prv.first_cap)
                  THEN ROUND((prv.views - prv.first_views)
                             / (julianday(prv.captured_at) - julianday(prv.first_cap)), 2) END AS baseline_per_day,
             cur.n_snaps                                                        AS n_snaps,
             prv.views AS prev_views, cur.views AS cur_views,
             ROUND(julianday(cur.captured_at) - julianday(p.published_at), 2)   AS age_days,
             p.platform, p.handle, p.post_format, p.permalink, p.published_at,
             {IS_VIDEO_SQL} AS is_video
      FROM cur
      JOIN prv   ON prv.post_id = cur.post_id
      JOIN posts p ON p.post_id = cur.post_id
      WHERE 1=1{where_sql}
    """

    def shape(r: dict, metric: str = "views") -> dict:
        prev = r["prev_views"] or 0
        cur = r["cur_views"] or 0
        rate = r["views_per_day"] or 0
        base = r["baseline_per_day"]
        return {
            "post_id": r["post_id"], "platform": r["platform"], "handle": r["handle"],
            "handle_type": _segment(r["handle"]), "post_format": r["post_format"],
            "is_video": bool(r["is_video"]), "permalink": r["permalink"],
            "published_at": r["published_at"], "metric": "views",
            "prev": prev, "cur": cur, "delta": cur - prev,
            "per_day": rate, "interval_days": r["interval_days"],
            # The numbers the tile's sentence is built from, so the UI states a
            # benchmark instead of an unanchored delta.
            "baseline_per_day": base,
            "multiple": round(rate / base, 1) if base and base > 0 else None,
            "age_days": r["age_days"], "snapshots": r["n_snaps"],
        }

    from web import syncjob  # noqa: PLC0415 — cheap checkpoint-mtime token (a stat)
    token_mtime = syncjob.data_version()
    with db_conn() as conn:
        # Cache token = sync-checkpoint mtime + max sprout/meta captured_at. Date is NOT in the
        # key (movers ignores the date param), so date-only filter changes are served from cache.
        # Keyed on the source the movers actually READ. This said
        # ('sprout','meta') and the movers now read A.I.R.'s series — which would
        # have meant the cache never busted when new A.I.R. captures landed, and
        # the tiles quietly went stale until a sync happened to touch the
        # checkpoint. Caught by tests/web/test_movers.py, where a reset database
        # kept answering from the previous test's numbers.
        token_cap = conn.execute(
            "SELECT MAX(captured_at) FROM post_metrics WHERE source_system = ?",
            (MOVERS_SOURCE,)).fetchone()[0]
        token = (token_mtime, token_cap)
        if _movers_cache.get("token") != token:
            _movers_cache["token"], _movers_cache["by_key"] = token, {}
        ckey = (platform or "", bool(include_replies), limit)
        cached = _movers_cache["by_key"].get(ckey)
        if cached is not None:
            return cached

        # Series depth + the canonical "since you last looked" interval (the gap between
        # the two most-recent snapshots, globally — not per-post).
        meta = conn.execute(
            """
            WITH caps AS (SELECT DISTINCT captured_at FROM post_metrics ORDER BY captured_at DESC LIMIT 2)
            SELECT (SELECT COUNT(DISTINCT captured_at) FROM post_metrics)               AS snapshots,
                   (SELECT MAX(captured_at) FROM caps)                                  AS as_of,
                   (SELECT MIN(captured_at) FROM caps)                                  AS prev_as_of,
                   ROUND(julianday((SELECT MAX(captured_at) FROM caps))
                         - julianday((SELECT MIN(captured_at) FROM caps)), 2)           AS interval_days
            """
        ).fetchone()
        snapshots = meta["snapshots"] or 0
        interval_days = meta["interval_days"] if snapshots >= 2 else None

        # Materialize the velocity-backed `base` ONCE. It was previously re-executed 7x per
        # request (coverage + 3 lists + 3 counts), each rebuilding v_post_metrics_velocity
        # over all post_metrics — that was the ~6s cost. Run it once; derive the coverage
        # number, the three lists, and the three counts in Python below. (Rows kept as
        # sqlite3.Row — keyed access works and skips ~36k dict() builds on the all-platforms read.)
        base_rows = conn.execute(base, params).fetchall()

    coverage = len(base_rows)
    # Only compute movement when there are >= 2 snapshots; otherwise everything is
    # empty and the UI shows the honest "warming up" state.
    if snapshots >= 2:
        def ranked(pred, key) -> list:
            sel = [r for r in base_rows if pred(r)]
            sel.sort(key=key, reverse=True)
            return sel  # count = len(); list = top `limit`. NULL-as-0 mirrors SQL (NULL > 0 is false).

        # BREAKING OUT — a post still in its first week, by absolute views gained.
        # "What is winning right now." Simple on purpose; the tile states the
        # post's own daily average beside it so the number has an anchor.
        vids = ranked(lambda r: (r["d_views"] or 0) > 0
                      and (r["age_days"] is not None and r["age_days"] <= BREAKOUT_MAX_AGE_DAYS),
                      lambda r: r["d_views"] or 0)
        # RE-ACCELERATING — an OLD post waking up. This is what "sleeper" should
        # always have meant, and it is the only one of the two that is an anomaly
        # rather than a ranking: the latest interval must beat the post's OWN
        # prior average by a multiple, on top of an absolute floor so a post going
        # from 2 views/day to 20 cannot win a dashboard tile.
        def reaccel(r) -> bool:
            base = r["baseline_per_day"]
            rate = r["views_per_day"]
            return (r["age_days"] is not None and r["age_days"] >= REACCEL_MIN_AGE_DAYS
                    and (r["n_snaps"] or 0) >= REACCEL_MIN_SNAPSHOTS
                    and base is not None and base > 0 and rate is not None
                    and rate >= base * REACCEL_MULTIPLE
                    and (r["d_views"] or 0) >= REACCEL_MIN_GAIN)

        stats = ranked(reaccel, lambda r: (r["views_per_day"] or 0) / (r["baseline_per_day"] or 1))
        cross = ranked(lambda r: (r["prev_views"] or 0) < 1000000 <= (r["cur_views"] or 0),
                       lambda r: r["cur_views"] or 0)
        video = [shape(r) for r in vids[:limit]]
        static = [shape(r) for r in stats[:limit]]
        crossed = [shape(r) for r in cross[:limit]]
        video_count, static_count, crossed_count = len(vids), len(stats), len(cross)
    else:
        video = static = crossed = []
        crossed_count = video_count = static_count = 0

    result = {
        "snapshots": snapshots,
        "as_of": meta["as_of"],
        "prev_as_of": meta["prev_as_of"],
        "interval_days": interval_days,
        "coverage": coverage,
        "movers_video": video,
        "movers_static": static,
        "crossed_1m": crossed,
        "crossed_1m_count": crossed_count,
        "movers_video_count": video_count,
        "movers_static_count": static_count,
    }
    _movers_cache["by_key"][ckey] = result
    return result


@app.get("/api/reach")
def reach(
    window: str = Query("30"),
    platform: Optional[str] = None,
    include_replies: bool = False,
    limit: int = Query(40, ge=1, le=MAX_LIMIT),
) -> dict:
    """Insights Layer 1 — "What reached the most, worth a second look."

    OBSERVED reach only. Ranks posts WITHIN (platform x format) cohorts by the
    family-native metric (video->views, static->impressions) — never cross-format raw,
    because a YouTube view and a Threads impression aren't the same unit. Each returned
    post carries its within-cohort rank, the cohort size n, and a top-N% so a "top 2%
    Reel" sits honestly beside a "top 2% Tweet". Reuses the same RANK_VALUE_SQL /
    IS_VIDEO_SQL the leaderboard uses.

    Honesty, built in:
      • Cohorts below COHORT_FLOOR are returned as `thin_cohorts` (raw count only, no
        minted percentile).
      • Near-uniform cohorts (p90/p50 < LOW_SIGNAL_SPREAD, e.g. Stories/LinkedIn) are
        flagged `low_signal` so the UI greys them instead of crowning a noisy "#1".
      • `window_counts` (7/30/90/all) is returned every call so the date toggle shows
        REAL depth and the UI exposes the "window illusion" only when it's real
        (illusion_90_all == True means there's simply no metric history older than 90d).
      • `alt_only_note` — main/ClickUp posts carry ~0 metrics, so they never appear here;
        "all handles" is alt-only in practice and the UI must say so.
    """
    if window not in REACH_WINDOWS:
        window = "30"

    base_where: list[str] = []
    bp: list[Any] = []
    if platform:
        base_where.append("p.platform = ?")
        bp.append(platform)
    if not include_replies and EXCLUDED_FORMATS:
        ph = ", ".join("?" for _ in EXCLUDED_FORMATS)
        base_where.append(f"COALESCE(p.post_format, '') NOT IN ({ph})")
        bp.extend(EXCLUDED_FORMATS)
    if NON_CORPUS_FORMATS:   # unconditional — A.I.R. holds none of these
        nph = ", ".join("?" for _ in NON_CORPUS_FORMATS)
        base_where.append(f"COALESCE(p.post_format, '') NOT IN ({nph})")
        bp.extend(NON_CORPUS_FORMATS)

    with db_conn() as conn:
        anchor_row = conn.execute("SELECT date(MAX(captured_at)) d FROM post_metrics").fetchone()
        anchor = anchor_row["d"] if anchor_row else None
        if anchor is None:
            return {"window": window, "anchor": None, "rows": [], "cohorts": [],
                    "thin_cohorts": [], "window_counts": {}, "illusion_90_all": False,
                    "coverage": {}, "alt_only_note": True, "cohort_floor": COHORT_FLOOR}

        def start_for(w: str) -> Optional[str]:
            mod = REACH_WINDOWS[w]
            if not mod:
                return None
            return conn.execute("SELECT date(?, ?) d", (anchor, mod)).fetchone()["d"]

        start = start_for(window)
        win_where = list(base_where)
        wp = list(bp)
        if start:
            win_where.append("substr(p.published_at,1,10) >= ?")
            wp.append(start)
        where_sql = " AND ".join(win_where) if win_where else "1=1"

        body = f"""
        {LATEST_METRICS_CTE},
        base AS (
          SELECT p.post_id, p.platform, p.handle, p.post_format, p.permalink, p.published_at,
                 cap.title AS caption,
                 {IS_VIDEO_SQL} AS is_video, {RANK_VALUE_SQL} AS val,
                 lm.views AS views, lm.impressions AS impressions
          FROM posts p JOIN lm ON lm.post_id = p.post_id
          LEFT JOIN content cap ON cap.content_id = p.content_id
          WHERE {where_sql}
        ),
        pos AS (
          SELECT base.*,
            ROW_NUMBER() OVER (PARTITION BY platform, post_format ORDER BY val DESC) AS rank_desc,
            ROW_NUMBER() OVER (PARTITION BY platform, post_format ORDER BY val ASC)  AS rank_asc,
            COUNT(*)     OVER (PARTITION BY platform, post_format)                   AS cohort_n
          FROM base WHERE val > 0
        )
        """

        # Cohort census: size + p50/p90 (for the low-signal flag) + max.
        census = conn.execute(body + """
          SELECT platform, post_format, MAX(is_video) AS is_video, MAX(cohort_n) AS n,
                 MAX(CASE WHEN rank_asc = MAX(1, CAST(cohort_n * 0.5 AS INT)) THEN val END) AS p50,
                 MAX(CASE WHEN rank_asc = MAX(1, CAST(cohort_n * 0.9 AS INT)) THEN val END) AS p90,
                 MAX(val) AS max_v
          FROM pos GROUP BY platform, post_format
        """, wp).fetchall()

        cmap: dict = {}
        cohorts: list[dict] = []
        thin: list[dict] = []
        for r in census:
            n = r["n"] or 0
            p50 = r["p50"] or 0
            p90 = r["p90"] or 0
            spread = (p90 / p50) if p50 else 0.0
            is_v = bool(r["is_video"])
            rec = {
                "platform": r["platform"], "post_format": r["post_format"], "is_video": is_v,
                "metric": "views" if is_v else "impressions", "n": n,
                "p50": p50, "p90": p90, "max": r["max_v"], "spread": round(spread, 1),
                "low_signal": (n >= COHORT_FLOOR and spread < LOW_SIGNAL_SPREAD),
            }
            cmap[(r["platform"], r["post_format"])] = rec
            (cohorts if n >= COHORT_FLOOR else thin).append(rec)
        cohorts.sort(key=lambda c: -c["n"])
        thin.sort(key=lambda c: -c["n"])
        thin_out = [{"platform": t["platform"], "post_format": t["post_format"], "n": t["n"]} for t in thin]

        # Top posts, from cohorts above the floor, ranked WITHIN their cohort.
        top_rows = conn.execute(body + """
          SELECT post_id, platform, handle, post_format, is_video, permalink, published_at,
                 caption, val, views, impressions, rank_desc, cohort_n
          FROM pos WHERE cohort_n >= ? AND rank_desc <= 5
          ORDER BY rank_desc ASC, val DESC LIMIT ?
        """, wp + [COHORT_FLOOR, limit]).fetchall()
        rows = []
        for r in top_rows:
            c = cmap.get((r["platform"], r["post_format"]), {})
            n = r["cohort_n"]
            rows.append({
                "post_id": r["post_id"], "platform": r["platform"], "handle": r["handle"],
                "handle_type": _segment(r["handle"]), "post_format": r["post_format"],
                "is_video": bool(r["is_video"]), "permalink": r["permalink"],
                "display_title": display_title(r["caption"]),
                "published_at": r["published_at"],
                "metric": "views" if r["is_video"] else "impressions", "value": r["val"],
                "views": r["views"], "impressions": r["impressions"],
                "rank_in_cohort": r["rank_desc"], "cohort_n": n,
                "top_pct": max(1, round(r["rank_desc"] * 100 / n)) if n else None,
                "low_signal": c.get("low_signal", False),
            })

        # Per-window counts (same platform/reply filter) — drives the toggle + illusion.
        base_where_sql = " AND ".join(base_where) if base_where else "1=1"
        counts = conn.execute(f"""
          {LATEST_METRICS_CTE},
          b2 AS (SELECT p.published_at AS pub, {RANK_VALUE_SQL} AS val
                 FROM posts p JOIN lm ON lm.post_id = p.post_id WHERE {base_where_sql})
          SELECT
            SUM(CASE WHEN val>0 AND substr(pub,1,10) >= ? THEN 1 ELSE 0 END) AS w7,
            SUM(CASE WHEN val>0 AND substr(pub,1,10) >= ? THEN 1 ELSE 0 END) AS w30,
            SUM(CASE WHEN val>0 AND substr(pub,1,10) >= ? THEN 1 ELSE 0 END) AS w90,
            SUM(CASE WHEN val>0 THEN 1 ELSE 0 END) AS wall,
            MIN(CASE WHEN val>0 THEN substr(pub,1,10) END) AS earliest
          FROM b2
        """, bp + [start_for("7"), start_for("30"), start_for("90")]).fetchone()
        window_counts = {"7": counts["w7"] or 0, "30": counts["w30"] or 0,
                         "90": counts["w90"] or 0, "all": counts["wall"] or 0}
        earliest = counts["earliest"]
        depth_days = None
        if earliest:
            depth_days = conn.execute("SELECT julianday(?) - julianday(?) AS d", (anchor, earliest)).fetchone()["d"]

    return {
        "window": window, "start": start, "anchor": anchor,
        "rows": rows, "cohorts": cohorts, "thin_cohorts": thin_out,
        "window_counts": window_counts,
        # True when 90d and all-time are identical: there is simply no metric history
        # older than 90 days, so those two toggle positions are the same data.
        "illusion_90_all": bool(window_counts["all"] > 0 and window_counts["90"] == window_counts["all"]),
        "coverage": {"earliest_with_metric": earliest,
                     "depth_days": round(depth_days, 1) if depth_days is not None else None},
        "alt_only_note": True,
        "cohort_floor": COHORT_FLOOR,
    }


def _detail_metrics(latest, post_format: Optional[str]) -> Optional[dict]:
    """Post-detail current metrics with effective-views semantics: `views` is the
    effective value (consistent with every list/sum surface), `views_raw` keeps
    the stored number so the detail page can show BOTH, and the flag drives the
    honesty marker. Snapshot history stays raw — it renders both columns as-is."""
    if not latest:
        return None
    cm = dict(latest)
    cm["views_raw"] = cm.get("views")
    cm["views"] = effective_views_value(cm.get("views"), cm.get("impressions"), post_format)
    cm["views_are_impressions"] = views_are_impressions_value(
        cm.get("impressions"), post_format, cm.get("views_raw"))
    return cm


@app.get("/api/post/{post_id}")
def post_detail(post_id: str) -> dict:
    """Full detail for one post: post row, current + historical metrics, and (if
    present) its content's drive link + editor credit — the 'who made it' path."""
    content = None
    editors: list[dict] = []
    credits: list[dict] = []
    editor_credit = None  # the shared assignee->Ideator->asset-drop->Drive-owner resolution
    with db_conn() as conn:
        post = conn.execute("SELECT * FROM posts WHERE post_id = ?", (post_id,)).fetchone()
        if post is None:
            raise HTTPException(status_code=404, detail="post not found")
        post = dict(post)

        # Current metrics (latest snapshot, merged across sources).
        latest = conn.execute(
            LATEST_METRICS_CTE + "SELECT * FROM lm WHERE post_id = ?", (post_id,)
        ).fetchone()

        # Snapshot history for growth (oldest -> newest).
        history = conn.execute(
            """
            SELECT captured_at, source_system, impressions, views, reach,
                   likes, comments, shares, engagements, engagement_rate
            FROM post_metrics WHERE post_id = ?
            ORDER BY captured_at ASC
            """,
            (post_id,),
        ).fetchall()

        # Content + the "find who made it" path. The post's DIRECT content (for a
        # Sprout post, its caption stub) rarely carries credits — the credited
        # ClickUp ticket sits across the SAME post_key bridge the editor profiles
        # match on. Resolve BOTH sides so any post reachable from a profile
        # (asset-drop fallback included) can never render "Unattributed" here.
        contents: list[dict] = []
        if post.get("content_id"):
            c = conn.execute(
                "SELECT * FROM content WHERE content_id = ?", (post["content_id"],)
            ).fetchone()
            if c:
                contents.append(dict(c))
        if post.get("permalink"):
            key = post_key(post["permalink"])
            if key:
                conn.create_function("post_key", 1, post_key, deterministic=True)
                for r in conn.execute(
                    "SELECT ct.* FROM posts cp JOIN content ct ON ct.content_id = cp.content_id "
                    "WHERE cp.source = 'clickup' AND cp.permalink IS NOT NULL "
                    "AND post_key(cp.permalink) = ? LIMIT 5",
                    (key,),
                ):
                    if all(r["content_id"] != x["content_id"] for x in contents):
                        contents.append(dict(r))
        # The ClickUp ticket (if any) is the richer side: deep link, drive url, credits.
        content = next((x for x in contents if x.get("clickup_task_id")), None) \
            or (contents[0] if contents else None)
        if contents:
            marks = ",".join("?" * len(contents))
            rows = conn.execute(
                f"""
                SELECT cr.role, cr.source, cr.attribution_method,
                       pe.person_id, pe.display_name, pe.drive_email
                FROM credits cr
                LEFT JOIN people pe ON pe.person_id = cr.person_id
                WHERE cr.content_id IN ({marks})
                ORDER BY cr.role
                """,
                [x["content_id"] for x in contents],
            ).fetchall()
            seen = set()
            for r in rows:
                k = (r["person_id"], (r["role"] or "").lower())
                if k in seen:
                    continue
                seen.add(k)
                credits.append(dict(r))
            editors = [c for c in credits if (c["role"] or "").lower() == "editor"]

        # The canonical editor (assignee -> Ideator -> asset-drop), resolved the
        # SAME way the Review Queue does: across every content row sharing the
        # ticket, not just this post's direct content. Drive-owner last resort is
        # added after the connection closes (it is a network call).
        if contents:
            ids = web_credit.sibling_content_ids(conn, [x["content_id"] for x in contents])
            editor_credit = web_credit.resolve_editor_credit(conn, ids)

    # Drive-owner LAST RESORT: only when no credit tier matched and the content
    # carries a Drive asset. Gated by DRIVE_ALLOWED_ROOTS inside resolve_file_meta.
    if editor_credit is None and content and content.get("source_drive_url"):
        try:
            from ingest import drive  # noqa: PLC0415 — lazy, off the hot path

            editor_credit = web_credit.drive_owner_credit(
                drive.resolve_file_meta(content["source_drive_url"]))
        except Exception:  # noqa: BLE001 — owner inference is best-effort
            pass

    return {
        "post": {
            "post_id": post["post_id"],
            "platform": post.get("platform"),
            "handle": post.get("handle"),
            "handle_type": _segment(post.get("handle")),
            "post_format": post.get("post_format"),
            "is_video": _is_video(post.get("post_format")),
            "permalink": post.get("permalink"),
            "native_post_id": post.get("native_post_id"),
            "published_at": post.get("published_at"),
            "source": post.get("source"),
            "status": post.get("status"),
        },
        "current_metrics": _detail_metrics(latest, post.get("post_format")),
        "history": [dict(h) for h in history],
        "content": (
            {
                "content_id": content.get("content_id"),
                "title": content.get("title"),
                "pipeline": content.get("pipeline"),
                "origin": content.get("origin"),
                "drive_link": content.get("source_drive_url"),
                "drive_link_source": content.get("drive_link_source"),
                "drive_file_id": content.get("source_drive_file_id"),
                "clickup_url": content.get("clickup_url"),
                "clickup_task_id": content.get("clickup_task_id"),
                # Always-deep-linkable ticket URL for linked content: the stored
                # url when present, else built from the task id.
                "clickup_task_url": (
                    content.get("clickup_url")
                    or (f"https://app.clickup.com/t/{content['clickup_task_id']}"
                        if content.get("clickup_task_id") else None)
                ),
            }
            if content
            else None
        ),
        "editors": editors,
        "credits": credits,
        "editor_credit": editor_credit,
    }


# ======================================================================== #
# WRITE — Drive -> ClickUp ticket creation (the dashboard's ONLY write path)
#
# Everything above is read-only. These three endpoints add the FIRST production
# write, built CONFIRM-BEFORE-CREATE:
#   GET  /api/submit/context  — scaffolding for the form (no write)
#   POST /api/submit/preview  — resolve the full ticket plan, NO write
#   POST /api/submit/create   — perform the write; the UI calls this ONLY after
#                               the operator approves the previewed plan.
# The ClickUp write client + Drive resolver are LAZY-imported inside the helper so
# any problem in the write stack can never break the read-only dashboard above.
# ======================================================================== #
class ParentChoice(BaseModel):
    # The confirmation step's explicit parent pick:
    #   "monthly"      — the month parent (created if missing)
    #   "event"        — a MATCHER-PROPOSED candidate, re-verified against the
    #                    ticket name at create (the stale-confirmation guard)
    #   "event_manual" — an operator override from the Parent-event dropdown,
    #                    verified against ClickUp itself (verify_parent_option)
    #                    rather than the matcher's candidate list
    # Absent -> the resolver's default (matched event when one exists, else the
    # monthly parent) — the UI always sends it when candidates exist.
    type: str
    task_id: Optional[str] = None


class SubmitInputs(BaseModel):
    drive_url: str = ""
    parent_event_url: str = ""
    task_name: Optional[str] = None
    platform_id: Optional[str] = None
    platform_label: Optional[str] = None
    submission_type: str = "standard"
    assignee_user_id: Optional[int] = None
    ideator_user_id: Optional[int] = None
    start_due: Optional[str] = None
    status: Optional[str] = None
    description: Optional[str] = None  # optional ticket description (e.g. reformat notes)
    parent_choice: Optional[ParentChoice] = None  # event-aware routing confirmation
    # Second-chance draft (Second Chances card button, 2026-07-31): the spine
    # post id being re-run + placement facts. Presence switches create() to the
    # STANDALONE platform-list placement and writes the Second Chance Of field.
    second_chance_of: Optional[str] = None
    second_chance_channel: Optional[str] = None
    second_chance_format: Optional[str] = None


def _submit_dict(model: "SubmitInputs") -> dict:
    # pydantic v2 (.model_dump) / v1 (.dict) compatible.
    return model.model_dump() if hasattr(model, "model_dump") else model.dict()


def _write_client():
    """(clickup_write module, WriteClient, workspace_id), or HTTP 503 if the
    ClickUp write env isn't configured. Lazy import isolates the read API."""
    from ingest import clickup_write as cw

    try:
        cfg = cw.load_write_config()
    except cw.WriteConfigError as exc:
        raise HTTPException(status_code=503, detail=str(exc))
    return cw, cw.shared_client(cfg["token"]), cfg["workspace_id"]


def _session_email(request: Optional[Request]) -> Optional[str]:
    """The signed-in user's email (set by the auth gate on request.state), or None
    when auth is unconfigured / the endpoint is called directly in tests."""
    user = getattr(getattr(request, "state", None), "user", None) or {}
    return user.get("email") if isinstance(user, dict) else None


# Event-aware routing context: the live event registry rows + the title-token
# document-frequency map (the matcher's measured rare-token gate). The df map
# tokenizes every historical title (~47k rows, ~2s) so it's cached behind a
# lock (submit endpoints run on threadpool threads — without it, every
# request in a cold-cache window would redo the full scan). Failures degrade
# to NO routing (monthly default) for THAT request and are never cached, so
# one transient DB error can't turn routing off for a whole TTL.
_ROUTING_CTX_TTL_S = 600
_routing_ctx_cache: dict = {}  # "ctx" -> (fetched_at, (live_events, title_df))
_routing_ctx_lock = threading.Lock()


def _routing_context() -> tuple[list, Optional[dict]]:
    hit = _routing_ctx_cache.get("ctx")
    if hit and (time.time() - hit[0]) < _ROUTING_CTX_TTL_S:
        return hit[1]
    with _routing_ctx_lock:
        hit = _routing_ctx_cache.get("ctx")  # double-check under the lock
        if hit and (time.time() - hit[0]) < _ROUTING_CTX_TTL_S:
            return hit[1]
        try:
            from ingest.event_routing import token_df  # the matcher's own df convention

            with db_conn() as conn:
                events = [dict(r) for r in conn.execute(
                    "SELECT task_id, name, event_name, event_date FROM parent_events "
                    "WHERE era = 'live' AND event_date IS NOT NULL")]
                titles = (r[0] for r in conn.execute(
                    "SELECT title FROM content WHERE title IS NOT NULL"))
                # An EMPTY corpus can't measure commonness — pass None so the
                # matcher disables single-token evidence entirely (a fresh DB
                # would otherwise wave every registry-rare token through).
                title_df = token_df(titles) or None
            ctx = (events, title_df)
        except Exception as exc:  # noqa: BLE001 — routing is an aid, never a blocker
            print(f"[submit] routing context unavailable ({exc!r}) — monthly default only",
                  file=sys.stderr)
            return ([], None)  # NOT cached — self-heals on the next request
        _routing_ctx_cache["ctx"] = (time.time(), ctx)
        return ctx


# Submit-form reference data (platform options / members / statuses / monthly parent)
# changes rarely; cache it per-process so the form doesn't re-pay 4 ClickUp round-trips on
# every open. TTL is short so it self-heals quickly — a newly-added workspace member shows
# in the ideator picker within 2 minutes, never hours.
_SUBMIT_CTX_TTL_S = 120
_submit_ctx_cache: dict = {}  # workspace_id -> (fetched_at, context)


@app.get("/api/submit/context")
def submit_context() -> dict:
    """Form scaffolding: live Platform options, workspace members (for manual
    assignee/ideator pickers), whether Drive owner auto-resolution is configured,
    and the current monthly parent's status. Read-only against ClickUp, but part
    of the write feature, so the whole /api/submit/* surface shares the flag.

    Cached for _SUBMIT_CTX_TTL_S (the 4 ClickUp reads are parallelized in
    gather_context AND memoized here, so a warm open is instant)."""
    _require_writes()
    cw, client, workspace_id = _write_client()
    hit = _submit_ctx_cache.get(workspace_id)
    if hit and (time.time() - hit[0]) < _SUBMIT_CTX_TTL_S:
        return hit[1]
    try:
        ctx = cw.gather_context(client, workspace_id)
    except requests.HTTPError as exc:
        raise _clickup_http_error("context", exc)
    _submit_ctx_cache[workspace_id] = (time.time(), ctx)
    return ctx



def _clickup_http_error(where: str, exc: "requests.HTTPError") -> HTTPException:
    """One conversion for every submit-surface ClickUp HTTPError: LOG the full
    failing call server-side (Railway logs are the only place it survives —
    2026-08-10: a create 502'd and the response body, the only copy of the
    error, was replaced by Cloudflare's branded 502 page; the deploy log held
    nothing), then answer 502 with the same detail."""
    body = ""
    resp = getattr(exc, "response", None)
    if resp is not None:
        try:
            body = (resp.text or "")[:500]
        except Exception:  # noqa: BLE001 — a broken response must not mask exc
            body = "<unreadable>"
    print(f"[submit] ClickUp error at {where}: {exc!r} body={body!r}",
          file=sys.stderr, flush=True)
    return HTTPException(status_code=502, detail=f"ClickUp error: {exc}")


@app.post("/api/submit/preview")
def submit_preview(inputs: SubmitInputs, request: Request = None) -> dict:
    """Resolve the full ticket plan with NO write — the confirm-before-create step.
    Returns every field the create will use plus non-blocking `warnings` and
    blocking `errors`; `ready` is True only when there are no errors. The
    signed-in user becomes the Ideator (manual override still wins)."""
    _require_writes()
    cw, client, workspace_id = _write_client()
    live_events, title_df = _routing_context()
    try:
        return cw.preview(client, workspace_id, _submit_dict(inputs),
                          session_email=_session_email(request),
                          live_events=live_events, title_df=title_df)
    except requests.HTTPError as exc:
        raise _clickup_http_error("preview", exc)


@app.post("/api/submit/create")
def submit_create(inputs: SubmitInputs, request: Request = None) -> dict:
    """Perform the write: ensure the monthly parent, create the subtask, set the
    Ideator via the dedicated REST field endpoint, then READ THE TASK BACK and
    verify the Ideator persisted. Meant to be called only after /preview is approved
    in the UI. If the re-resolved plan isn't ready, writes nothing and 422s."""
    _require_writes()
    cw, client, workspace_id = _write_client()
    live_events, title_df = _routing_context()
    try:
        result = cw.create(client, workspace_id, _submit_dict(inputs),
                           session_email=_session_email(request),
                           live_events=live_events, title_df=title_df)
    except requests.HTTPError as exc:
        raise _clickup_http_error("create", exc)
    if result.get("created"):
        # Write-through: mirror the new ticket into our own DB instantly so the
        # worklist/filters reflect it before the next ingest (idempotent — the
        # ingest lands on the same keys later). Never fails the request.
        from web import writethrough  # noqa: PLC0415 — lazy like the write stack

        result["mirrored"] = writethrough.record_created_ticket(
            task_id=result["task_id"], task_url=result.get("task_url"),
            name=result.get("task_name"), status=result.get("status"),
            drive_url=(inputs.drive_url or "").strip() or None,
            platform_label=(result.get("platform") or {}).get("label"),
            parent_event_url=(inputs.parent_event_url or "").strip() or None,
            # The editor credit mirrors instantly: the assignee (-> role 'editor')
            # and Ideator appear on the Editors page before the next ingest.
            assignee=result.get("assignee"), ideator=result.get("ideator"),
            # Parent routing: the confirmed parent (event or monthly) mirrors so
            # the events rollup sees the clip before the next ingest.
            parent_task_id=(result.get("parent") or {}).get("id"),
            parent_name=(result.get("parent") or {}).get("label"),
            second_chance_of=(result.get("second_chance") or {}).get("post_id"))
        from web import usage  # noqa: PLC0415

        usage.bump(_session_email(request), "tickets_created")
    if not result.get("created"):
        raise HTTPException(status_code=422, detail={
            "message": "Ticket not created — resolve the blocking errors and retry.",
            "errors": result["resolution"]["errors"],
            "resolution": result["resolution"],
        })
    return result


# ======================================================================== #
# Review queue — matcher proposals over the pilot fixtures (web/review.py).
# Wired by injection (db_conn + the write-flag helpers) to avoid an import
# cycle; its accept endpoints sit behind admin (auth gate) + WRITE_ENABLED.
# ======================================================================== #
from web import review as web_review  # noqa: E402  — needs the helpers above

web_review.attach(app, db_conn, _require_writes, _writes_enabled,
                  session_email=_session_email)

# Live-link suggestions (web/suggestions.py): the read + affirm + reject surface over
# link_suggestions. Affirm reuses the review accept's write path and its extracted
# claimed-post guard; reject is local triage like dismiss.
from web import suggestions as web_suggestions  # noqa: E402

web_suggestions.attach(app, db_conn, _require_writes, _writes_enabled,
                       session_email=_session_email)

# The canonical attribution funnel (web/funnel.py): ONE population, ONE stage per
# ticket, every count from a single classification pass so the header and the
# filters cannot disagree. Read-only; no writes, no external calls.
from web import funnel as web_funnel  # noqa: E402

web_funnel.attach(app, db_conn)

# Assign a post to a ticket (web/assign.py): the Posts browser's write — the
# INVERSE entrance to the review queue's ticket->post accept. Reuses that accept's
# claimed-post guard, ClickUp write + read-back, and mirror; adds no write of its own.
from web import assign as web_assign  # noqa: E402

web_assign.attach(app, db_conn, _require_writes, _writes_enabled,
                  session_email=_session_email)

# Channels registry + effective-dated ownership (web/registry.py) — member-tier
# writes into our OWN SQLite (not behind WRITE_ENABLED, same policy as /api/sync);
# session_email feeds the created_by audit stamps.
from web import registry as web_registry  # noqa: E402

web_registry.attach(app, db_conn, session_email=_session_email)

# Events rollup (web/events.py): the parent_events registry joined to per-event
# clip funnels + post_key-bridged metrics, coverage denominators on every number.
# Read-only; db_conn + post_key injected (same pattern as analyze).
from web import events as web_events  # noqa: E402

web_events.attach(app, db_conn, post_key)

# Create Parent Event (web/event_create.py): confirm-before-create like
# /api/submit/*. Shares the WRITE_ENABLED gate and the _write_client seam
# (resolved at call time so tests patch ONE place).
from web import event_create as web_event_create  # noqa: E402

web_event_create.attach(app, db_conn, _require_writes, lambda: _write_client())

# Event status transitions (web/event_status.py): the Events screen's other
# ClickUp write — one event per confirm, read back and rendered from the
# PERSISTED status. Same gate and seam as the create above.
from web import event_status as web_event_status  # noqa: E402

web_event_status.attach(app, db_conn, _require_writes, lambda: _write_client(),
                        session_email=_session_email)

# Weekly Platform Call Decks (web/deck.py): the deck-payload spine (slice 1, no Slides
# yet). db_conn injected; the endpoint pulls the shared SQL fragments / post_key bridge
# from this module at request time, so there's one source of truth and no import cycle.
from web import deck as web_deck  # noqa: E402

web_deck.attach(app, db_conn)

# The FULL multi-platform deck (LinkedIn + Threads + X) — a second deck TYPE, not another
# platform: its own template (DECK_FULL_TEMPLATE_ID), its own 361-token contract, three
# platforms at once. Separate module so adding it edits nothing in the per-platform path;
# it reuses that path's deckjob registry, so GET /api/deck/generate/status polls both.
from web import deck_full_api as web_deck_full  # noqa: E402

web_deck_full.attach(app, db_conn)

# The FACEBOOK weekly deck — a third deck TYPE (its own template DECK_FB_TEMPLATE_ID, its
# own route /api/deck/facebook). NOT /api/deck?platform=facebook, which stays the generic
# per-platform surface, byte-untouched. Same deckjob registry, same status poll.
from web import deck_facebook_api as web_deck_facebook  # noqa: E402

web_deck_facebook.attach(app, db_conn)

# Track B — "Analyze this winner" (web/analyze.py): one cached Gemini call per
# post behind the sync-job async pattern; same db_conn + post_key injection
# (the lineage bridge reuses the UDF). Writes nothing to ClickUp or the DB.
from web import analyze as web_analyze  # noqa: E402

web_analyze.attach(app, db_conn, post_key)

# Archive moments (web/archive_moments.py): Insights secondary panel — "More
# from the archive — same topic". RETRIEVAL ONLY: verbatim transcript moments
# (timestamped receipts) + our own past packaging, over the SAME frozen corpus
# cache the trend matcher uses, guardrail-gated. Writes nothing. (Replaced the
# Title Ideas panel 2026-07-16: its AI "in his style" lane was deleted outright
# — the surface must not produce words Founder didn't say, however labeled.)
from web import archive_moments as web_archive_moments  # noqa: E402

web_archive_moments.attach(app, db_conn)

# Driver modelling v1 (web/drivers.py): correlational "what content properties
# track with reach", per platform. Gated by DRIVER_MODEL_ENABLED, read per
# request — off returns {enabled: false} and runs no compute, so the Insights
# screen keeps rendering the scaffolded readiness card. Reads posts/content/
# post_metrics ONLY: never people, credits, or post_attribution.
from web import drivers as web_drivers  # noqa: E402

web_drivers.attach(app, db_conn)

# Plays (web/plays.py): the weekly brief composed from audited trend→corpus
# matches — the Ideas tab's Relevance Engine slot made real. Read side is
# always on (honest empty states); the ONE write (manual acted/dismissed) is
# VDOM-local like deck_shoutouts and stamped with the session email.
from web import plays as web_plays  # noqa: E402

web_plays.attach(app, db_conn, _session_email)

# Second chances (web/second_chances.py): the inverse of the Insights "what's
# working" scoreboard — main-handle video that came in UNDER a fixed views
# target, so a person can decide whether to re-edit it. Read-only; reads
# posts/content/post_metrics ONLY, and carries NO editor attribution by design
# (an underperformance list with editor names on it would be editor-vs-editor
# ranking). Flat per-post: cross-channel grouping is not supported by the data.
from web import second_chances as web_second_chances  # noqa: E402

web_second_chances.attach(app, db_conn, post_key)

# Second Chances weekly summary (web/sc_weekly.py): chance rows over
# CONFIRMED chains — week x chain position with four honest outcomes
# (hit / miss / no_target / unreported). Read-only; groups by the SAME
# _confirmed_components as the card surface; definitions locked by
# docs/sc-views-recon-2026-08-07. Carries the live pending-pair count so
# the UI's floor caveat never hardcodes a number.
from web import sc_weekly as web_sc_weekly  # noqa: E402

web_sc_weekly.attach(app, db_conn)

# Moment Pairing Queue (web/moment_pairs.py): human-confirmed cut identity for
# the Second Chances moment card. Four measurement sessions established no
# automatic grouping mechanism is trustworthy (exact captions: 47% precision,
# 0/13 recall), so machine proposals + first-class manual pairing land here and
# a person decides each one; only confirmed pairs ever group anything. Writes
# ONLY the app's own moment_pairs table (plays.py write pattern) — deliberately
# not behind WRITE_ENABLED, which governs ClickUp writes. Reads posts/content/
# post_metrics/moment_pairs only: never people, credits, or post_attribution.
from web import moment_pairs as web_moment_pairs  # noqa: E402

web_moment_pairs.attach(app, db_conn, post_key, session_email=_session_email)

# Unlinked-ticket diagnostics (web/diag_unlinked.py) — read-only backing view for
# link recovery. Splits `needs_link` into `absent` (no Live Link — the hunt) vs
# `present_unresolved` (a Live Link exists and never joined), and returns the
# platform/date/asset metadata the worklist nulls out on unlinked rows. Derived
# from the SAME matcher /api/editors uses, so its totals tie out by construction.
# Expensive by nature (full metrics spine + post_key over every permalink) — a
# diagnostic with an explicit limit, never a polled surface.
from web import diag_unlinked as web_diag_unlinked  # noqa: E402

web_diag_unlinked.attach(app, db_conn, post_key)

# A.I.R. <-> Pulse candidate-corpus coverage (web/diag_air_coverage.py) — the
# measurement that sizes link recovery. Our matcher can only find posts that are
# in OUR `posts` table (Sprout, 90-day rolling, floor 2026-03-10); A.I.R. pulls
# owned accounts through native APIs with arbitrary since/until, and air_meta.py
# reads it today ONLY as a metrics overlay (it never inserts a post). This reports
# the floor difference and the keyed delta so we know whether to promote air_meta
# to a candidate source before building any matcher against it.
from web import diag_air_coverage as web_diag_air_coverage  # noqa: E402

web_diag_air_coverage.attach(app, db_conn, post_key)
web_diag_air_coverage.attach_preview(app)

# post_key collision diagnostics (web/diag_post_key.py) — shows the rows blocking
# the dedup unique index. Production hit the fail-open path on 2026-08-21 with one
# colliding X key, and whether that is an artefact or a legitimate two-profile
# report decides whether the constraint is correct or too strict.
from web import diag_post_key as web_diag_post_key  # noqa: E402

web_diag_post_key.attach(app, db_conn)

# Off-site backup status (web/diag_backup.py) — is there a copy of
# /data/attribution.db anywhere but the one Railway volume, and how old is it.
# Read live from R2 rather than from a marker on the volume we are protecting.
from web import diag_backup as web_diag_backup  # noqa: E402

web_diag_backup.attach(app)

# Metric coverage (web/diag_metrics.py) — the three-state split (unmeasured /
# measured-zero / measured-nonzero) per platform+format, and which source_system
# supplies each family. Exists because effective.py's substitution rule rested on
# a 2026-06-11 count whose query was never checked in: this makes it reproducible
# on demand, and separates "no data" from "no exposure" so an aggregate can stop
# treating the first as the second.
from web import diag_metrics as web_diag_metrics  # noqa: E402

web_diag_metrics.attach(app, db_conn, LATEST_METRICS_CTE)

# A.I.R. parity (web/diag_air_parity.py): per-editor totals under the product's own matcher
# with A.I.R.'s metric sources only, without them, and as served today. Gates the cut-over
# of the Sprout/Kliper post writers (docs/LIVE-LINK-MATCHER-2026-08-24.md §14.2).
from web import diag_air_parity as web_diag_air_parity  # noqa: E402

web_diag_air_parity.attach(app, db_conn, latest_metrics_cte, _editor_match_cte)

# Gate 3 re-key plan (web/diag_rekey.py): Sprout-held keys -> A.I.R. identities, read-only.
from web import diag_rekey as web_diag_rekey  # noqa: E402

web_diag_rekey.attach(app, db_conn)

# A.I.R.'s LIVE brand/handle matrix as Pulse sees it (web/diag_air_taxonomy.py):
# which source answered (air | cache | file | seed), how old, and what drifted.
from web import diag_air_taxonomy as web_diag_air_taxonomy  # noqa: E402

web_diag_air_taxonomy.attach(app, db_conn)

# Is each sync phase actually accomplishing anything? (web/job_health.py)
from web import diag_job_health as web_diag_job_health  # noqa: E402

web_diag_job_health.attach(app, db_conn)

# Live invariants for the scheduled canary (web/canary.py)
from web import diag_canary as web_diag_canary  # noqa: E402

web_diag_canary.attach(app, db_conn)

# What TUBULAR_API_KEY actually entitles (web/diag_tubular.py). The key has been
# set for some time and is referenced by NO code anywhere; this asks the vendor
# rather than guessing. Read-only, returns key names not values.
from web import diag_tubular as web_diag_tubular  # noqa: E402

web_diag_tubular.attach(app, db_conn)

# What signal the unlinked tickets carry (web/diag_ticket_signal.py) — the fast,
# local half of "why does this ticket have no suggestion".
from web import diag_ticket_signal as web_diag_ticket_signal  # noqa: E402

web_diag_ticket_signal.attach(app, db_conn)

# Can Publer's scheduling metadata resolve ticket -> post (web/diag_publer_bridge.py)?
# Measures the bridge's capacity BEFORE anything is built on it.
from web import diag_publer_bridge as web_diag_publer_bridge  # noqa: E402

web_diag_publer_bridge.attach(app, db_conn)

# Ticket-close -> post-publish lag (web/diag_lag.py). content.went_live_at is
# when an EDITOR closed the ticket, not when the platform published — which is
# why matcher/ticket_adapter sends no timestamp for the ticket side. Whether
# A.I.R.'s 30-minute window could capture anything for US is measurable from
# already-linked pairs, so it stays measured rather than assumed.
from web import diag_lag as web_diag_lag  # noqa: E402

web_diag_lag.attach(app, db_conn)

# The matcher's proposals, rendered without writing any (web/diag_suggest.py).
# Ten PRs of plumbing shipped before any real ticket was scored against any real
# post where a human could see the pair; this is what closes that gap. Also A/Bs
# the candidate window by winner-change count, which is the only measurement that
# settles window width without labels.
from web import diag_suggest as web_diag_suggest  # noqa: E402

web_diag_suggest.attach(app)


# ======================================================================== #
# On-demand sync (web/syncjob.py) — member-tier, deliberately NOT behind
# WRITE_ENABLED (it writes the app's OWN DB; that flag governs ClickUp writes).
# ======================================================================== #
class SyncInputs(BaseModel):
    sources: Optional[list] = None


@app.post("/api/sync")
def sync_now(inputs: Optional[SyncInputs] = None, request: Request = None) -> dict:
    """Start (or join) the async sync job. Single-flight + 10-min cooldown live
    in web/syncjob.py; the response is always the current job state.

    A click with no explicit source list gets `syncjob.REFRESH_SOURCES`, not
    every source: the dashboard pulls A.I.R.'s current state and re-derives
    locally, and never reaches out to Sprout, Publer, the Meta Graph or Drive on
    a user's behalf. A manual pull from a platform is done in A.I.R., which owns
    the post dataset (operator, 2026-09-24)."""
    from web import syncjob  # noqa: PLC0415 — pulls the ingest stack lazily

    who = _session_email(request) or "anonymous"
    out = syncjob.request_sync((inputs.sources if inputs else None) or syncjob.REFRESH_SOURCES,
                               triggered_by=who)
    if out.get("state") == "running" and not out.get("joined"):
        # only a sync this user actually STARTED counts (joins/cooldowns don't)
        from web import usage  # noqa: PLC0415

        usage.bump(_session_email(request), "syncs")
    return out


@app.get("/api/sync/status")
def sync_status() -> dict:
    """Current job state + real per-source freshness stamps (one poll feeds the
    button AND the sidebar)."""
    from web import syncjob  # noqa: PLC0415

    return {**syncjob.status(), "freshness": syncjob.freshness()}


# ======================================================================== #
_XCSV_MAX_BYTES = 15 * 1024 * 1024  # weekly exports run ~100s of KB; 15 MB is generous
_XCSV_NAME_RE = re.compile(r"[^A-Za-z0-9._ ()-]+")





@app.get("/api/transcripts/status")
def transcripts_status() -> dict:
    """The weekly transcript-drop feed receipt for the Sync screen: coverage,
    expected drop, pending git catch-up, and the same server-computed verdict
    vocabulary as the X feed (no refusal persistence there — the transcript
    sweep memoizes refusals in-process and stamps coverage on every receipt)."""
    from ingest import drive_folder, transcript_sweep  # noqa: PLC0415

    s = transcript_sweep.sweep_status()
    if not drive_folder.configured():
        s["state"] = "unconfigured"
    elif (s["coverage_through"] or "") < s["expected_drop_date"]:
        s["state"] = "stale"
    else:
        s["state"] = "fresh"
    s.pop("due", None)   # per-process throttle, not freshness — `state` is the truth
    return s


def _sweep_stale_staging(drop: Path) -> None:
    """Mop up .staging_* leftovers from uploads killed mid-request (deploy
    restart, OOM). Age-gated a full hour so a CONCURRENT upload's live staging
    dir is never touched; on the volume these would otherwise linger forever
    (unlike /tmp, nothing recycles /data)."""
    import shutil  # noqa: PLC0415

    cutoff = time.time() - 3600
    for d in drop.glob(".staging_*"):
        try:
            if d.is_dir() and d.stat().st_mtime < cutoff:
                shutil.rmtree(d, ignore_errors=True)
        except OSError:
            pass  # a racing cleanup/upload — nothing to do



# ======================================================================== #
# Daily Trend Report drop (ingest/trend_report.py) — browser upload of the
# external TT/X trend-watch JSON. The external task emits TRENDS ONLY (it has
# no access to Founder's material; briefs[] may stay empty forever) — corpus
# anchoring happens on our side. Member-tier, same policy as the X CSV drop:
# writes only OUR drop dir + OUR SQLite. Raw JSON body — the payload IS the
# request; the landed filename derives from the payload's report_date, which
# is what makes a same-day re-upload supersede.
# ======================================================================== #
_TREND_MAX_BYTES = 2 * 1024 * 1024  # daily payloads run ~10s of KB; 2 MB is generous


def _trend_store() -> dict:
    """Trend-store snapshot (report/trend totals + latest day) for the Sync
    screen. Tolerates a pre-migration DB (tables not created yet)."""
    with db_conn() as conn:
        try:
            r = conn.execute(
                """SELECT COUNT(*) AS reports, MAX(report_date) AS latest,
                          MAX(ingested_at) AS last_ingested_at
                   FROM trend_reports"""
            ).fetchone()
            t = conn.execute(
                """SELECT COUNT(*) AS trend_rows, COUNT(DISTINCT trend_id) AS distinct_trends
                   FROM trend_report_items WHERE kind = 'trend'"""
            ).fetchone()
            latest = conn.execute(
                "SELECT trends_count, briefs_count, quiet_day FROM trend_reports "
                "WHERE report_date = ?", (r["latest"],)
            ).fetchone() if r["latest"] else None
        except sqlite3.OperationalError:  # pre-first-ingest DB
            return {"reports": 0, "trend_rows": 0, "distinct_trends": 0,
                    "latest_report_date": None, "latest": None, "last_ingested_at": None}
    return {"reports": r["reports"], "trend_rows": t["trend_rows"],
            "distinct_trends": t["distinct_trends"], "latest_report_date": r["latest"],
            "latest": ({"trends": latest["trends_count"], "briefs": latest["briefs_count"],
                        "quiet_day": bool(latest["quiet_day"])} if latest else None),
            "last_ingested_at": r["last_ingested_at"]}


@app.get("/api/trend-reports/status")
def trend_status() -> dict:
    """Store totals + what's sitting in the drop dir — the Sync screen's on-load card."""
    from ingest import trend_report as tr  # noqa: PLC0415

    drop = tr._default_drop_dir()
    files = sorted(f.name for f in drop.glob("*.json")) if drop.is_dir() else []
    return {**_trend_store(), "drop_dir": str(drop), "files": files}


def _trend_process(body: bytes) -> dict:
    """Validate -> stage -> ingest one uploaded Daily Trend Report (sync helper;
    runs in the threadpool). Validation is the ingest module's own — an invalid
    or unknown-schema_version payload is refused with the real reasons and never
    touches the drop dir."""
    import shutil  # noqa: PLC0415
    import tempfile  # noqa: PLC0415

    from ingest import trend_report as tr  # noqa: PLC0415

    try:
        obj = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise HTTPException(status_code=422, detail=(
            f"not valid UTF-8 JSON ({type(exc).__name__}) — "
            "send the Daily Trend Report payload verbatim."))
    errs = tr.validate_payload(obj)
    if errs:
        raise HTTPException(status_code=422, detail={
            "message": "payload failed Daily Trend Report validation — nothing stored.",
            "errors": errs})
    report, _items = tr.extract_report(obj, source_file=None)
    rd = report["report_date"]
    # The landed name is DERIVED (one file per report day) — a same-day
    # re-upload overwrites the file, and the ingest replaces that day's rows.
    name = f"trend_report_{rd}.json"

    drop = tr._default_drop_dir()
    drop.mkdir(parents=True, exist_ok=True)
    _sweep_stale_staging(drop)  # .staging_* discipline, shared with the trend drop
    # Stage INSIDE the drop dir so the final os.replace stays same-device atomic
    # on the /data volume (the EXDEV lesson from the CSV uploader). The ingest
    # globs *.json only; dot-dirs never match.
    staging = Path(tempfile.mkdtemp(prefix=".staging_", dir=drop))
    try:
        (staging / name).write_bytes(body)
        target = drop / name
        replaced = target.exists()
        os.replace(staging / name, target)
    finally:
        shutil.rmtree(staging, ignore_errors=True)

    if tr.run(drop_dir=drop) != 0:  # only a DB error is non-zero; parse issues never are
        raise HTTPException(status_code=500, detail={
            "message": "report saved to the drop dir, but the ingest hit a database error — "
                       "the next sync will retry it.",
            "saved_as": name})

    with db_conn() as conn:
        continuing = conn.execute(
            """SELECT COUNT(*) FROM trend_report_items t
               WHERE t.report_date = ? AND t.kind = 'trend'
                 AND EXISTS (SELECT 1 FROM trend_report_items p
                             WHERE p.trend_id = t.trend_id AND p.kind = 'trend'
                               AND p.report_date < t.report_date)""",
            (rd,)).fetchone()[0]
    return {"ok": True, "report_date": rd, "saved_as": name, "replaced": replaced,
            "quiet_day": bool(report["quiet_day"]),
            "report": {"trends": report["trends_count"], "briefs": report["briefs_count"],
                       "continuing": continuing},
            "store": _trend_store()}


@app.post("/api/trend-reports/upload")
async def trend_upload(request: Request) -> dict:
    """Upload one Daily Trend Report JSON (raw body). Validates with the ingest's
    own schema_version-aware validator, lands it in the drop dir (persistent
    volume on hosted) as trend_report_<report_date>.json, and replaces that
    day's rows immediately — idempotent by report_date."""
    declared = request.headers.get("content-length")
    if declared and declared.isdigit() and int(declared) > _TREND_MAX_BYTES:
        raise HTTPException(status_code=413, detail="report too large (2 MB cap).")
    body = await request.body()
    if len(body) > _TREND_MAX_BYTES:
        raise HTTPException(status_code=413, detail="report too large (2 MB cap).")
    if not body:
        raise HTTPException(status_code=422, detail="empty upload.")

    from starlette.concurrency import run_in_threadpool  # noqa: PLC0415

    out = await run_in_threadpool(_trend_process, body)
    from web import usage  # noqa: PLC0415

    usage.bump(_session_email(request), "trend_uploads")
    return out


# ======================================================================== #
# /trends — the Drive-fed report-mirror stream (ingest/trend_mirror.py).
# The SECOND trend stream: trend_report_mirror holds each day's
# "trend-report-dashboard" v1 payload verbatim (image URLs rewritten to the
# authed thumb cache at ingest); the screen at #s=trends renders it (browse).
# The brief-items chain above (upload endpoint -> trend_reports/_items ->
# matcher -> plays) is fed FROM the mirror by the ingest's adapter — see the
# reconciliation rules in ingest/trend_mirror.py. These routes only READ.
# ======================================================================== #
_TREND_THUMB_NAME_RE = re.compile(r"^[0-9a-f]{16}\.(webp|jpg|jpeg|png|gif|avif)$")
_TREND_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

def _trend_staleness(latest: Optional[str], now=None) -> tuple[Optional[int], bool]:
    """(days_old, stale). Pure — unit-tested directly. stale is True only when
    the newest report is OLDER than the pipeline's healthy rhythm allows:
    2+ days always; exactly 1 day only after today's was due. "Due" comes from
    ingest/trend_pull.EXPECTED_BY_UTC_HOUR — the SAME module the scheduler
    reads, so the banner can never disagree with the cron. Before that hour,
    yesterday-as-newest is a healthy pipeline and the banner stays quiet
    (a banner that cries wolf every morning trains everyone to ignore it)."""
    from ingest.trend_pull import EXPECTED_BY_UTC  # noqa: PLC0415 — cached after first call

    now = now or datetime.now(timezone.utc)
    if not latest:
        return None, False
    try:
        days_old = (now.date() - datetime.strptime(latest, "%Y-%m-%d").date()).days
    except ValueError:
        return None, False
    stale = days_old > 1 or (days_old == 1 and (now.hour, now.minute) >= EXPECTED_BY_UTC)
    return days_old, stale


def _trend_table_missing(exc: sqlite3.OperationalError) -> bool:
    """Only a missing table means 'honestly empty' — a locked/busy/corrupt DB
    must surface as an error, or the screen's empty state (which instructs the
    operator to run a backfill) misdiagnoses a transient lock."""
    return "no such table" in str(exc).lower()


def _mirror_validation(payload) -> dict:
    """OUR verdict on THIS stored payload, produced by re-running the ingest
    validator (ingest/trend_mirror.validate_mirror) at READ time.

    Why re-run instead of trusting that ingest accepted it: `ok` here must mean
    "the validator this build ships passed on the bytes we are about to render",
    not "some past validator accepted it once". Days stored under an older
    validator (v2's linkedin/founder_radar requirement landed 2026-07-23) get a
    real verdict instead of an inherited one, and a payload that drifted after
    storage cannot ride an old pass. validate_mirror is a pure
    (obj) -> list[str] function — no I/O — so calling it on the read path
    changes NO acceptance behaviour: nothing here decides what gets stored,
    ingested, adapted or alerted on. It only tells the screen what we checked.

    SCOPE — the honest limit, pinned by tests and named on screen: this is an
    ENVELOPE check (schema string, known schema_version, a real report_date,
    quiet_day typing, presence of the required sections). It never inspects
    payload CONTENT: not a view count, not a `verified` flag, not a
    `cross_platform` flag. Those stay the emitter's claims and the UI must
    attribute them as such — a day being `ok` here says nothing about whether
    any claim inside it is true (T1, docs/t1-verified-badge-2026-07-27/)."""
    from ingest.trend_mirror import validate_mirror  # noqa: PLC0415

    errors = validate_mirror(payload)
    return {"checked": True, "ok": not errors, "errors": errors,
            "scope": "structure"}  # the screen's label says "structure validated"


@app.get("/api/trends/reports")
def trends_reports() -> dict:
    """Every stored mirror day (newest first) + server-computed staleness
    (days_old AND the stale verdict, so the banner can't do its own clock
    math and can't cry wolf before today's report is even due)."""
    with db_conn() as conn:
        try:
            rows = conn.execute(
                """SELECT report_date, quiet_day, thumbs_cached, thumbs_missed,
                          adapter_outcome, ingested_at, source_file
                   FROM trend_report_mirror ORDER BY report_date DESC"""
            ).fetchall()
        except sqlite3.OperationalError as exc:
            if not _trend_table_missing(exc):  # busy/locked/corrupt ≠ empty
                raise
            rows = []
    dates = [{"report_date": r["report_date"], "quiet_day": bool(r["quiet_day"]),
              "thumbs_cached": r["thumbs_cached"], "thumbs_missed": r["thumbs_missed"],
              "adapter_outcome": r["adapter_outcome"], "ingested_at": r["ingested_at"],
              "source_file": r["source_file"]} for r in rows]
    latest = dates[0]["report_date"] if dates else None
    days_old, stale = _trend_staleness(latest)
    from ingest.trend_pull import PULL_AT_UTC  # noqa: PLC0415 — the banner names the real schedule

    return {"reports": dates, "count": len(dates), "latest": latest,
            "today_utc": datetime.now(timezone.utc).date().isoformat(),
            "days_old": days_old, "stale": stale,
            "pull_utc": f"{PULL_AT_UTC[0]:02d}:{PULL_AT_UTC[1]:02d}"}


@app.get("/api/trends/report/{report_date}")
def trends_report(report_date: str) -> dict:
    """One stored mirror payload, verbatim (thumb URLs already rewritten at
    ingest), plus its provenance row — the screen shows both."""
    if not _TREND_DATE_RE.match(report_date or ""):
        raise HTTPException(status_code=404, detail="unknown report date")
    with db_conn() as conn:
        try:
            r = conn.execute(
                "SELECT * FROM trend_report_mirror WHERE report_date = ?",
                (report_date,)).fetchone()
        except sqlite3.OperationalError as exc:
            if not _trend_table_missing(exc):  # busy/locked/corrupt ≠ missing
                raise
            r = None
    if not r:
        raise HTTPException(status_code=404, detail="no report stored for that date")
    try:
        payload = json.loads(r["payload"])
    except (TypeError, json.JSONDecodeError):
        raise HTTPException(status_code=500, detail="stored payload is unreadable")
    return {"report_date": r["report_date"], "payload": payload,
            "schema_version": r["schema_version"], "ingested_at": r["ingested_at"],
            "source_file": r["source_file"], "source_modified_time": r["source_modified_time"],
            "thumbs_cached": r["thumbs_cached"], "thumbs_missed": r["thumbs_missed"],
            "adapter_outcome": r["adapter_outcome"],
            # The screen's ONLY source of validation state. Anything the UI
            # presents as OUR check must come from here; anything sourced from
            # `payload` is the emitter talking and gets attributed to it.
            "validation": _mirror_validation(payload)}


@app.get("/api/trends/thumb/{report_date}/{name}")
def trends_thumb(report_date: str, name: str):
    """Cached report thumbnail bytes. Both path parts are strictly validated
    (date + <sha16>.<ext>), so no traversal is expressible; 404 lets the
    component's onError placeholder take over. Auth: the global session
    middleware covers /api/* like every other route."""
    if not _TREND_DATE_RE.match(report_date or "") or not _TREND_THUMB_NAME_RE.match(name or ""):
        raise HTTPException(status_code=404, detail="no such thumbnail")
    from ingest import trend_mirror as tm  # noqa: PLC0415

    path = tm._default_thumbs_dir() / report_date / name
    if not path.is_file():
        raise HTTPException(status_code=404, detail="no such thumbnail")
    media = {"webp": "image/webp", "jpg": "image/jpeg", "jpeg": "image/jpeg",
             "png": "image/png", "gif": "image/gif", "avif": "image/avif"}[name.rsplit(".", 1)[1]]
    return FileResponse(path, media_type=media,
                        headers={"Cache-Control": "private, max-age=86400"})


@app.get("/trends")
def trends_redirect():
    """The literal /trends URL (email links, muscle memory) lands on the
    hash-routed screen."""
    return RedirectResponse(url="/#s=trends")


# ======================================================================== #
# Usage visibility (web/usage.py) — who's using the app. Member-tier: it's
# colleague emails and timestamps, nothing sensitive; volume-resident state.
# ======================================================================== #
@app.get("/api/usage")
def usage_table() -> dict:
    from web import usage  # noqa: PLC0415

    out = usage.rows()
    return {"count": len(out), "rows": out}


# ======================================================================== #
# Static UI (single-service deploy) — serve the built ui-next when present.
# Local dev keeps using the Vite server (proxy /api -> :8000); this block is
# a no-op without a dist/. Registered LAST so every real route wins first.
# ======================================================================== #
_UI_DIST = (Path(__file__).resolve().parent / "ui-next" / "dist").resolve()
if _UI_DIST.is_dir():
    app.mount("/assets", StaticFiles(directory=_UI_DIST / "assets"), name="assets")

    @app.get("/{full_path:path}", include_in_schema=False)
    def spa(full_path: str):
        if full_path.startswith(("api/", "auth/")):
            raise HTTPException(status_code=404, detail="Not found.")
        target = (_UI_DIST / full_path).resolve()
        if full_path and target.is_file() and _UI_DIST in target.parents:
            return FileResponse(target)
        return FileResponse(_UI_DIST / "index.html")

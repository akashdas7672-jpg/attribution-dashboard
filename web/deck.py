"""Weekly Platform Call Decks — the deck-payload API (slice 1: data spine only).

Assembles everything Pulse already knows for the canonical 8-slide weekly platform
call, per platform, for one team week (Sun–Sat). NO Slides integration here — that's slice 2 (after
the OAuth scopes land + Akash re-consents). This endpoint is the verifiable data layer:
the UI renders its payload on-screen as a preview so the numbers can be checked BEFORE
they're ever wired into a real deck.

"Inherit, don't recreate": every number reuses the same single-source-of-truth SQL the
rest of the dashboard does — LATEST_METRICS_CTE, the effective-views honesty modeling
(web/effective.py via api.EFFECTIVE_VIEWS_SQL), the format-aware video test, the
post_key() attribution bridge, and the main-handle scope. Those are injected from web.api
at REQUEST time (api is fully initialized by then) so there is exactly one definition of
each, no drift. Read-only, derived at request, no schema, no new tables.

The 8 slides this payload feeds:
  1 Title         -> title (platform, week range, total followers [manual for v1])
  2 Post counts   -> post_counts.this_week / prior_week (main vs alt, like /api/split)
  3 Cadence       -> post_counts.per_day (new group-by-day)
  4 Format split  -> post_counts.format_split (Reels post-side; BSU/Carousel ticket-side)
  5 Top performers, in-feed (static)  -> performers.static.top  (+ credited editor)
  6 Top performers, Reels (video)     -> performers.video.top   (+ credited editor)
  (bottom lists ride along for the "what underperformed" half of each)
  7 Editor shoutouts -> the editor on each performer (the unique-value slide)
  8 WoW deltas    -> wow (ACCOUNT-level basis since the W27 QA: weekly account views/
                    interactions sums + Graph weekly-unique reach/engaged; followers diff)
Plus available_metrics: a per-platform descriptor so the template OMITS (never zeroes)
metrics a platform doesn't report (YouTube has no impressions/reach; LinkedIn few views).
"""
from __future__ import annotations

import os

import sqlite3
from datetime import date, datetime, timedelta, timezone
from typing import Any, Callable, Optional
from zoneinfo import ZoneInfo

from fastapi import FastAPI, HTTPException, Query, Request

# The platforms a weekly platform call covers, in display order. The pills + week payload
# are scoped to these (intersected with what's actually in the data).
DECK_PLATFORMS = ("instagram", "facebook", "youtube", "linkedin")
PLATFORM_LABEL = {"instagram": "Instagram", "facebook": "Facebook",
                  "youtube": "YouTube", "linkedin": "LinkedIn"}
# content.sub_type prefix per platform (the typed BSU/Carousel tickets carry it, e.g.
# "Instagram- BSU", "Youtube- Long Form") — the reliable platform key for the ticket side.
SUBTYPE_PREFIX = {"instagram": "Instagram", "facebook": "Facebook",
                  "youtube": "Youtube", "linkedin": "LinkedIn"}
WEEKS_BACK = 12          # how many recent weeks the selector offers


def deck_today() -> date:
    """The deck's notion of TODAY. Every week computation (the selector window, the default
    week, partial-week flags) anchors here. PULSE_TODAY (YYYY-MM-DD) pins it — used by the
    test suite, whose fixtures live in June 2026 and fell out of the 12-week selector as the
    calendar moved, turning three test files permanently red. Never set in production."""
    pin = (os.environ.get("PULSE_TODAY") or "").strip()
    if pin:
        return date.fromisoformat(pin[:10])
    return datetime.now(timezone.utc).date()
PERFORMER_N = 5          # top N (and bottom N) per cohort
# Reels under this REACH "never took off" — an INFORMATIONAL week signal (low_reach_reels)
# only. It is NOT the Trial-Reels count or the featured list (both use the team's
# cadence-surplus definition below — the W27 numbers-QA showed this reach proxy had
# drifted to 10 vs their hand-counted 29), and it is NOT the Bottom-Reel cutoff — that is
# the separate believed-in VIEWS floor below.
LOW_REACH_REEL_THRESHOLD = 5000

# Posts-slide Trial-Reels COUNT — the team's definition, audit-proven on W27: "trial reels"
# is a POSTING-CADENCE label, not a performance band (their own featured trials ran 300-450K
# views, above every threshold we store). On BURST days (>= TRIAL_BURST_MIN_REELS flagship
# reels — the curated cadence runs 1-2/day, so 3+ means a trial batch) the reels beyond that
# day's CURATED slots are the trial drop; normal days contribute nothing, so a quiet week
# honestly counts 0.
#
# THE CURATED SLOTS are the day's TICKETED reels (ClickUp main-production posts bridged by
# post_key) — the W28 "Supergirl incident": Jul 9 carried TWO ticketed productions ("Fuck
# fear" + "Hollywood needs to wake up", both Julia Fenn edits; the manual deck's own posts
# slide reads "7/9 - REEL + REEL"), and a fixed 1-wide slot mis-filed the second curated reel
# as the week's featured "trial". A ticketed reel is definitionally not a trial. On days with
# NO bridged ticket (live-link gaps happen — the manual's 7/6 shows 2 curated reels our
# bridge can't see) the slot conservatively falls back to TRIAL_FLAGSHIP_REELS_PER_DAY
# top-views reel(s), which keeps ticketless weeks byte-identical to the audit-proven W27
# arithmetic: days 9/2/12/11/2/2/1 -> (9-1)+(12-1)+(11-1) = 29, their hand count exactly.
# (W28 under this rule: 44; the team's hand tally says 43, but their own day-by-day curated
# math also sums to 44 — a one-off hand-drift, not a definition gap.)
TRIAL_FLAGSHIP_REELS_PER_DAY = 1   # the TICKETLESS-day floor (curated slots when none bridge)
TRIAL_BURST_MIN_REELS = 3

# WEEK CONVENTION v2 (team decision 2026-07-21, council-approved; supersedes the 2026-07-20
# classification-only ET step): EVERY Sun–Sat surface here — the week window filters, the
# per-day cadence lines, the format split, the performer pools, the trial buckets, the
# 10-week Posts column — derives a post's day from db.db.week_day(), the single-sourced
# America/New_York calendar-day function (DST-aware via zoneinfo, never a fixed offset).
# The team plans, posts, and reads the week in ET; evening main drops carry next-day UTC
# stamps, which under v1 filed them into the wrong day AND (at the Saturday/Sunday seam)
# the wrong week. v1 (UTC prefix) stays reproducible for historical audit reference via
# WEEK_CONVENTION=1 — the W27=29 / W28=44 trial audits derive under v1.
# The sentinel twins (web/deck_sentinels.py) RESTATE the day function and both moved
# windows — change the convention there in the same commit, or generation refuses.
CLASSIFICATION_TZ = ZoneInfo("America/New_York")   # label/receipt tz; membership = db.week_day


def _week_convention_label() -> str:
    from db import db as _db  # noqa: PLC0415 — single source, no import cycle (db never imports web)
    return _db.week_convention_label()


def _day_tz_suffix() -> str:
    """The receipt day-label suffix ('ET' under v2, 'UTC' under v1) — matches week_day."""
    from db import db as _db  # noqa: PLC0415
    return "ET" if _db.week_convention_version() == "2" else "UTC"


def _class_day(published_at: Optional[str]) -> Optional[str]:
    """The convention's calendar day for an ISO timestamp — delegates to the single-sourced
    db.db.week_day so classification and week membership can never disagree."""
    from db import db as _db  # noqa: PLC0415
    return _db.week_day(published_at)

# Believed-in floor for the BOTTOM-REEL slot. A flagship reel below this view count is
# trial-territory in Founder's context — NOT a believed-in flop — so the Bottom Reel is the lowest
# reel that CLEARED this line (reels rank by views, so the cutoff keys on views). 100K, not 120K:
# verified across W16-W25, both populate the IG bottom every week and exclude trial-territory
# equally (the median flagship reel is ~10-20K views and the hand-counted trials sit at ~1-4K —
# 5-100x below either line), but 100K keeps a real believed-in flop visible MORE often (its bottom
# pool is strictly >= the 120K pool every week), whereas 120K would occasionally discard a genuine
# 100-120K reel for no honesty gain. Applied only where reels run at this scale — the
# reach-reporting platforms (IG/FB); reach-less YouTube Shorts run an order of magnitude lower and
# keep their genuine lowest reel (see _performers' reach_available gate). Switch to 120_000 here to
# tighten the line; nothing else changes.
BOTTOM_REEL_MIN_VIEWS = 100_000

# Main @founderhq Sprout profile per deck platform — the followers source for slide-1 total +
# the slide-8 WoW Followers %. One unambiguous main account each (data/sprout_profiles.csv).
MAIN_PROFILE_BY_PLATFORM = {
    "instagram": "7540728",   # Founder Pr-I-Me (instagram.com/founderhq)
    "facebook":  "7539114",   # Founder Prime (FB page 55999999003)
    "youtube":   "7540946",   # FounderHQ (UCctXZhXmG-kf3tlIXgVZUlw)
    "linkedin":  "7540940",   # Founder Prime
}

# 10-Week Average slide (slide 9). The rolling window is the N complete weeks BEFORE the selected
# week (the trailing baseline); the selected week is "This Week". TREND_WEEKS is the window size.
TREND_WEEKS = 10
# Posts-slide ladder gate: the ticket-side (curated) block wins ONLY when the window has at
# least this many typed sub_type tickets. The team hand-tracks 12-16 production pieces/week,
# so a 1-2-ticket week is a FRAGMENT that renders a misleading "Total: 2" (the W26 incident:
# ticket-side won on 2 BSUs while the real week had 14 pieces). Coverage PERCENT is not a
# usable gate — a collapsed week can score 100% (2 typed / 2 done). Audited W17-W27: every
# real-coverage week had 8-15 typed tickets, every fragment 0-4, so 6 (~half a typical week)
# cleanly separates them. Below the gate the block falls to the post-side published view,
# which carries its own honesty note.
MIN_TYPED_TICKETS = 6
# The Sprout profiles ingest (profile_metrics) starts here — weeks ending before this carry no
# followers snapshot, so the followers column degrades per-line (None, never a fabricated 0) and
# the 10-week followers average is taken over the weeks that DO have it. Surfaced in the note.
FOLLOWERS_HISTORY_START = "2026-03-31"


# --------------------------------------------------------------------------- #
# Week helpers — the deck's SINGLE definition of a week. TEAM CONVENTION: weeks run
# Sunday–Saturday (the hand-built decks: "June 14th - 20th", "June 28th - July 4th").
# The label keeps the "2026-WNN" vocabulary, numbered by the ISO week of the window's
# Mon–Sat majority — so Sun Jun 28..Sat Jul 4 = 2026-W27, matching the team's numbering.
# EVERY week-scoped deck surface (default-week pick, WoW windows, performer cohorts,
# followers snapshot anchors, the 10-week table, cadence, trial reels) derives its
# bounds from these helpers only — change the convention here, nowhere else.
# (The weekly posting board reuses these helpers too — one Sun–Sat definition.)
# --------------------------------------------------------------------------- #
def _week_label(d: date) -> str:
    """The Sun–Sat week containing `d`, e.g. date(2026, 6, 28) -> '2026-W27'. The label is
    the ISO week of the day AFTER d: that shifts only a Sunday forward into the week it
    opens (Mon..Sat already sit in their own ISO week)."""
    y, w, _ = (d + timedelta(days=1)).isocalendar()
    return f"{y}-W{w:02d}"


def _week_start(d: date) -> date:
    """The Sunday on/before `d` — the start of d's Sun–Sat week."""
    return d - timedelta(days=(d.weekday() + 1) % 7)


def _week_bounds(week: str) -> tuple[str, str]:
    """'2026-W27' -> ('2026-06-28', '2026-07-04') — Sunday..Saturday (team convention)."""
    y, w = week.split("-W")
    sun = date.fromisocalendar(int(y), int(w), 1) - timedelta(days=1)
    return sun.isoformat(), (sun + timedelta(days=6)).isoformat()


def resolve_default_week(weeks, current_week_start, data_through):
    """The week a deck opens on: the latest COMPLETE one, never an in-progress one.

    🔴 THIS EXISTED SIX TIMES — deck.py twice, plus deck_linkedin,
    deck_back_catalog, deck_threads_x and deck_full — character-identical, and
    every copy carried the same latent bug:

        next((w for w in weeks if _complete(w)), weeks[0])

    `weeks[0]` is the CURRENT, IN-PROGRESS week. Every one of those modules
    documents that it must never default there ("the in-progress week is
    selectable but never the default"), and the fallback did exactly that
    whenever NO week satisfied both conditions — ordinary when a feed is quiet
    and the data ends before the last finished week.

    It only became VISIBLE on the first day of a week: on Sunday 2026-10-04 the
    LinkedIn deck defaulted to 2026-W41, a week one day old, and
    tests/web/test_deck_linkedin caught it ("default week 2026-W41 must be
    entirely in the past"). Five other decks had the same defect, silently.

    So the degradation ladder is explicit: a week that is complete AND covered by
    the data; else the latest week that has at least ENDED; else the first
    selectable. A sparse finished week is an honest answer. A week that has
    barely started is not.
    """
    def ended(w):
        return date.fromisoformat(_week_bounds(w)[1]) < current_week_start

    def complete(w):
        return ended(w) and date.fromisoformat(_week_bounds(w)[1]) <= data_through

    return next((w for w in weeks if complete(w)),
                next((w for w in weeks if ended(w)), weeks[0]))


def _recent_weeks(anchor: date, n: int) -> list[str]:
    """The n most-recent Sun–Sat weeks ending at `anchor`'s week, newest first."""
    sun0 = _week_start(anchor)
    return [_week_label(sun0 - timedelta(weeks=i)) for i in range(n)]


def _prev_week_label(week: str) -> str:
    start, _ = _week_bounds(week)
    return _week_label(date.fromisoformat(start) - timedelta(days=7))


# --------------------------------------------------------------------------- #
def attach(app: FastAPI, db_conn: Callable) -> None:
    """Wire GET /api/deck. db_conn injected from web.api (cycle-free, like the review
    queue). All SQL fragments / helpers are pulled from web.api at
    request time so there is one source of truth and no import cycle at module load."""

    @app.get("/api/deck")
    def deck(
        platform: Optional[str] = Query(None, description="instagram|facebook|youtube|linkedin"),
        week: Optional[str] = Query(None, description="Sun–Sat week, e.g. 2026-W27 (default: latest)"),
        followers: Optional[int] = Query(None, description="manual total-followers entry for slide 1 (v1)"),
    ) -> dict[str, Any]:
        from web import api  # request-time: api fully loaded -> single source of truth, no cycle

        if platform and platform not in DECK_PLATFORMS:
            raise HTTPException(status_code=400,
                                detail=f"platform must be one of {', '.join(DECK_PLATFORMS)}")

        try:
            with db_conn() as conn:
                conn.create_function("post_key", 1, api.post_key, deterministic=True)
                return _assemble(conn, api, platform, week, followers)
        except HTTPException:
            raise
        except sqlite3.Error as exc:
            raise HTTPException(status_code=503, detail=f"database unavailable: {exc}")

    @app.get("/api/deck/trends")
    def deck_trends(
        platform: Optional[str] = Query(None, description="instagram|facebook|youtube|linkedin"),
        week: Optional[str] = Query(None, description="Sun–Sat week, e.g. 2026-W27 (default: latest complete)"),
        weeks: int = Query(TREND_WEEKS, ge=1, le=26, description="rolling window size (default 10)"),
    ) -> dict[str, Any]:
        """The 10-Week-Average slide's data: a per-week rolling table over the N complete weeks
        BEFORE the selected week + the This-Week-vs-average comparison (the clean Difference).
        Read-only; degrade-safe (followers omitted per-line before the Sprout history starts)."""
        from web import api  # request-time: single source of truth, no import cycle
        if platform and platform not in DECK_PLATFORMS:
            raise HTTPException(status_code=400,
                                detail=f"platform must be one of {', '.join(DECK_PLATFORMS)}")
        try:
            with db_conn() as conn:
                present = {r[0] for r in conn.execute(
                    "SELECT DISTINCT platform FROM posts WHERE platform IS NOT NULL")}
                plats = [p for p in DECK_PLATFORMS if p in present]
                plat = platform or (plats[0] if plats else DECK_PLATFORMS[0])
                return compute_trends(conn, api, plat, week, weeks)
        except HTTPException:
            raise
        except Exception as exc:  # noqa: BLE001 — sqlite OR a derivation slip -> clean 503, never 500
            raise HTTPException(status_code=503, detail=f"trends unavailable: {exc}")

    @app.post("/api/deck/generate")
    def deck_generate(
        platform: Optional[str] = Query(None, description="instagram|facebook|youtube|linkedin"),
        week: Optional[str] = Query(None, description="Sun–Sat week, e.g. 2026-W27 (default: last complete)"),
        followers: Optional[int] = Query(None, description="manual total followers (slide 1)"),
        wow_followers: Optional[str] = Query(None, description="manual follower-growth %, e.g. '+1.2%'"),
        posts_tw: Optional[str] = Query(None, description="manual Posts-slide body, this week"),
        posts_pw: Optional[str] = Query(None, description="manual Posts-slide body, prior week"),
        shoutout_static1: Optional[str] = Query(None, description="verbatim Shoutout line, in-feed #1 ('' clears it)"),
        shoutout_static2: Optional[str] = Query(None, description="verbatim Shoutout line, in-feed #2 ('' clears it)"),
        shoutout_video1: Optional[str] = Query(None, description="verbatim Shoutout line, Reel #1 ('' clears it)"),
        shoutout_video2: Optional[str] = Query(None, description="verbatim Shoutout line, Reel #2 ('' clears it)"),
        request: Request = None,
    ) -> dict[str, Any]:
        """Kick off a real Google Slides deck build, ASYNCHRONOUSLY. Assemble the SAME week data
        the preview shows (fast, local), then hand the network-heavy Slides build (~100 Drive/
        Slides round-trips) to a daemon thread and return a `job_id` immediately — the caller
        polls GET /api/deck/generate/status?job_id until done|failed. This is what keeps a long
        build from tripping Cloudflare's ~100s edge timeout (a 524 while the origin still works).
        Slides writes go to COPIES only — the master is never touched. Gated on Drive/Slides auth
        + a tokenized template (DECK_TEMPLATE_ID); both degrade to a clear 503 BEFORE any job."""
        from web import api  # noqa: PLC0415
        from ingest import drive  # noqa: PLC0415
        from web import deck_generate as gen  # noqa: PLC0415
        from web import deckjob  # noqa: PLC0415

        if platform and platform not in DECK_PLATFORMS:
            raise HTTPException(status_code=400,
                                detail=f"platform must be one of {', '.join(DECK_PLATFORMS)}")
        template_id = gen.configured_template_id()
        if not template_id:
            raise HTTPException(status_code=503, detail="deck generation not configured: no "
                                "DECK_TEMPLATE_ID (run `python -m web.deck_generate tokenize`).")
        # WRITE capability specifically: a service account can read Drive but
        # cannot carry the Slides scopes, so drive_available() being True is not
        # enough to generate a deck.
        if not drive.drive_write_available():
            raise HTTPException(status_code=503, detail="Google Slides auth unavailable on this "
                                "deployment (deck generation needs a write-capable OAuth "
                                "token.json; a service account cannot grant Slides scopes).")
        from web import deck_parent  # noqa: PLC0415
        if not deck_parent.configured_deck_parent_id():
            raise HTTPException(status_code=503, detail="deck generation not configured: "
                                "DECK_PARENT_FOLDER_ID is unset — generated decks are created "
                                "in the shared team folder, never the OAuth identity's My Drive "
                                "root (see docs/deck-folder-parent-2026-08-03/).")
        # Assembly stays SYNCHRONOUS: it's a sub-second local-SQLite read, its clean 503 on a bad
        # week is worth keeping, and it means no SQLite connection ever crosses onto the build
        # thread (the thread does network only, against these plain dicts).
        from web import deck_sentinels  # noqa: PLC0415
        try:
            with db_conn() as conn:
                conn.create_function("post_key", 1, api.post_key, deterministic=True)
                deck = _assemble(conn, api, platform, week, followers)
                # 10-Week-Average slide (9) data, on the SAME resolved platform + week as the deck.
                trends = compute_trends(conn, api, deck["platform"], deck["week"])
                # THE ACCURACY GUARD: recompute the sentinel numbers from independent literal
                # SQL and REFUSE to generate on any mismatch — drift gets caught here, at
                # generate time, never in front of the team. Raises DeckSentinelMismatch with
                # the offending number(s) named; surfaced verbatim as the 503 below.
                sentinels_checked = deck_sentinels.verify(conn, deck, trends)
                persisted_shoutouts = _read_shoutouts(conn, deck["platform"], deck["week"])
        except HTTPException:
            raise
        except deck_sentinels.DeckSentinelMismatch as exc:
            raise HTTPException(status_code=503, detail=str(exc))
        except Exception as exc:  # noqa: BLE001 — assembly runs BEFORE any Slides write, so any
            # failure here (sqlite, a malformed date, etc.) must be a clean error, never a 500 stack.
            raise HTTPException(status_code=503, detail=f"deck data assembly failed: {exc}")

        started_by = api._session_email(request) or "unknown"   # audit trail, like the sync button
        # Shoutouts: request params win, else the persisted per-(platform, week) text — so a
        # REGENERATE (from the UI or a raw POST) keeps what the user wrote. Params (including
        # explicit "" = cleared) are persisted for the next regenerate. No entry anywhere ->
        # the auto editor credit stands (and an empty credit clears its line on the copy).
        param_shoutouts = {"static_top1": shoutout_static1, "static_top2": shoutout_static2,
                           "video_top1": shoutout_video1, "video_top2": shoutout_video2}
        provided = {k: v for k, v in param_shoutouts.items() if v is not None}
        if provided:
            try:
                _write_shoutouts(deck["platform"], deck["week"], provided, started_by)
            except Exception as exc:  # noqa: BLE001 — losing the text on the NEXT regenerate is
                # exactly what persistence promises against, so failing to persist is a real error.
                raise HTTPException(status_code=503, detail="couldn't save the shoutout text "
                                    f"(the deck was NOT generated): {exc}")
        user_shoutouts = {**persisted_shoutouts, **provided}

        manual = {"wow_followers": wow_followers, "posts_tw": posts_tw, "posts_pw": posts_pw}
        values = gen.build_token_values(deck, manual)
        name = f"FounderHQ {deck['platform_label']} — Weekly Deck {deck['week']}"
        # Spawn the Slides build on a daemon thread; return the running snapshot now.
        return deckjob.start(
            lambda: _run_slides_build(template_id, values, name, deck, trends, platform,
                                      user_shoutouts=user_shoutouts,
                                      sentinels_checked=sentinels_checked),
            platform=deck["platform"], week=deck["week"], started_by=started_by)

    @app.get("/api/deck/shoutouts")
    def deck_shoutouts(
        platform: str = Query(..., description="instagram|facebook|youtube|linkedin"),
        week: str = Query(..., description="Sun–Sat week, e.g. 2026-W28"),
    ) -> dict[str, Any]:
        """The persisted per-(platform, week) shoutout lines, for the UI to prefill — {} until
        someone generates with shoutout text. The AUTO editor credits are NOT in here (the UI
        already has them on the preview payload's performers)."""
        if platform not in DECK_PLATFORMS:
            raise HTTPException(status_code=400,
                                detail=f"platform must be one of {', '.join(DECK_PLATFORMS)}")
        try:
            with db_conn() as conn:
                return {"platform": platform, "week": week,
                        "shoutouts": _read_shoutouts(conn, platform, week)}
        except sqlite3.Error as exc:
            raise HTTPException(status_code=503, detail=f"database unavailable: {exc}")

    @app.get("/api/deck/generate/status")
    def deck_generate_status(
        job_id: str = Query(..., description="the id returned by POST /api/deck/generate"),
    ) -> dict[str, Any]:
        """Poll a deck-generation job: state running|done|failed (+ result/error). 404 when the
        id is unknown — a stale poll, a wrong id, or a build interrupted by a process restart."""
        from web import deckjob  # noqa: PLC0415

        st = deckjob.status(job_id)
        if st is None:
            raise HTTPException(status_code=404, detail="unknown deck job (it may have expired or "
                                "the server restarted mid-build — generate again).")
        return st


# --------------------------------------------------------------------------- #
# The network-heavy Slides build (runs on the deckjob daemon thread)
# --------------------------------------------------------------------------- #
def _run_slides_build(template_id: str, values: dict, name: str, deck: dict, trends: dict,
                      platform: Optional[str], user_shoutouts: Optional[dict] = None,
                      sentinels_checked: int = 0) -> dict[str, Any]:
    """Clone the tokenized template and inject every reconstructed slide onto the COPY (master
    untouched), returning the generate-response dict. This is the ~100-round-trip network body
    the endpoint used to run inline; deckjob.start runs it on a thread. A clone/auth failure
    fails the whole job (no deck exists); each per-slide injection has its OWN guard so a single
    slide glitch degrades that slide, never the whole deck — identical semantics to before, now
    off the request path. Takes only plain dicts (no DB handle) so nothing crosses threads."""
    from ingest import drive  # noqa: PLC0415
    from web import deck_generate as gen  # noqa: PLC0415
    from web import deck_images as images  # noqa: PLC0415

    try:
        session = drive._authorized_session(write=True)
        out = gen.generate_deck(session, template_id, values, name)
    except Exception as exc:  # noqa: BLE001 — no deck was created -> the job fails cleanly
        raise RuntimeError(f"Slides generation failed: {exc}") from exc

    # Positional text overrides, ONE batch: the Shoutout lines (user-verbatim per-week text
    # wins; an empty-credit box is cleared — never "Shoutout  🫶" around a missing name) and
    # the compact "Reached 785K · 1.0M views" headlines (the master's long phrasing overflowed
    # its boxes). Guarded like every injector — a glitch degrades these boxes only, never the deck.
    text_result: dict = {}
    try:
        perf = deck.get("performers") or {}
        benchmark_msgs = {
            kind: ((perf.get(kind) or {}).get("benchmark") or {}).get("message")
            for kind in ("static", "video")
        }
        # Bottom-absence messages (threshold platforms only — the payload carries the block
        # only there, so every other platform passes {None, None} and renders unchanged).
        absence_msgs = {
            kind: ((perf.get(kind) or {}).get("bottom_absence") or {}).get("message")
            for kind in ("static", "video")
        }
        text_result = gen.apply_text_overrides(session, out["id"], values, user_shoutouts,
                                               benchmark_msgs,
                                               gen.provenance_for_slots(deck),
                                               absence_msgs)
    except Exception as exc:  # noqa: BLE001
        text_result = {"error": str(exc)}

    # Two-panel performer rebuild on the COPY: the real post image (left) + reconstructed Sprout-
    # style stat cards (right). YouTube direct URL, IG/FB cache-first Graph fetch (Meta token is
    # hosted-only, so locally cache-only), LinkedIn/miss -> stats-card-only. Cards render from the
    # performers' own numbers (PIL, no network). Non-fatal: a glitch must not discard a good deck.
    from web import deck_cards  # noqa: PLC0415
    try:
        fetcher = images.make_image_fetcher()
    except Exception:  # noqa: BLE001
        fetcher = None
    img_result: dict = {}
    try:
        slot_images = images.resolve_post_images(deck, fetcher)
        stat_cards = deck_cards.resolve_stat_cards(deck)
        img_result = images.inject_performer_panels(session, out["id"], slot_images, stat_cards)
    except Exception as exc:  # noqa: BLE001
        img_result = {"error": str(exc)}
    # Slide 9 (10-Week Average): reconstruct the two table screenshots + set the week range.
    # week_range is computed INSIDE this guard (as before the async refactor) so a fmt_range
    # glitch degrades only this slide, never the whole build.
    from web import deck_trends  # noqa: PLC0415
    trends_result: dict = {}
    try:
        # The convention stamp rides as the deck's footer line under the slide-9 week range
        # (condition of the 2026-07-21 v2 decision: the deck itself names its week basis).
        week_range = (gen.fmt_range(deck.get("week_start"), deck.get("week_end"))
                      + "\n" + (deck.get("week_convention") or _week_convention_label()))
        trends_result = deck_trends.inject_trends(session, out["id"], trends, week_range)
    except Exception as exc:  # noqa: BLE001
        trends_result = {"error": str(exc)}
    # Slide 8 (Weekly Performance Update): summary panels from deck["wow"] + followers.
    from web import deck_summary  # noqa: PLC0415
    summary_result: dict = {}
    try:
        summary_result = deck_summary.inject_summary(session, out["id"], deck)
    except Exception as exc:  # noqa: BLE001
        summary_result = {"error": str(exc)}
    # Slide 7 (Trial Reels): per-reel Overview composite (+ Feed preview via the same fetcher).
    from web import deck_trials  # noqa: PLC0415
    trials_result: dict = {}
    try:
        trials_result = deck_trials.inject_trials(session, out["id"], deck, fetcher)
    except Exception as exc:  # noqa: BLE001
        trials_result = {"error": str(exc)}
    # Slides 4+6 SECOND bottom card (bottom-threshold platforms with >= 2 bottoms only —
    # every other deck skips this entirely and renders byte-identically to before).
    # Runs AFTER the panel injector on purpose: it duplicates card 1's slots, so it must
    # know which of them delete-on-miss removed (dead sources are skipped, card 2 mirrors
    # card 1's degraded shape) — and if the panel injector HARD-failed, card 1 still holds
    # the template's sample images, which must never be duplicated into a second card.
    from web import deck_bottom_pair  # noqa: PLC0415
    bottom_pair_result: dict = {}
    try:
        if deck_bottom_pair.active_kinds(deck) and not img_result.get("error"):
            bottom_pair_result = deck_bottom_pair.inject_second_bottom(
                session, out["id"], deck, fetcher,
                dead_slots=img_result.get("deleted") or [])
        elif deck_bottom_pair.active_kinds(deck):
            bottom_pair_result = {"error": "skipped: performer-panel injection failed, so "
                                           "card 1 may still hold template samples"}
    except Exception as exc:  # noqa: BLE001
        bottom_pair_result = {"error": str(exc)}
    ret = {"url": out["url"], "presentation_id": out["id"], "platform": platform,
           "week": deck["week"], "week_is_partial": deck.get("week_is_partial", False),
           "tokens_filled": out["occurrences"],
           "sentinels_checked": sentinels_checked,
           "text_overrides": _injector_block(text_result, ops=text_result.get("ops", 0)),
           "images": _injector_block(img_result, post_images="post_images", cards="cards",
                                     deleted="deleted"),
           "trends": _injector_block(trends_result, panels="filled",
                                     week_range_set=trends_result.get("week_range_set", False)),
           "summary": _injector_block(summary_result, panels="filled", deleted="deleted"),
           "trials": _injector_block(trials_result, panels="filled", deleted="deleted")}
    # Present only when the feature was applicable — non-threshold platforms' job
    # payloads keep their exact pre-existing shape.
    if bottom_pair_result:
        ret["bottom_pair"] = _injector_block(bottom_pair_result, cards="cards",
                                             post_images="post_images", lines="lines",
                                             deleted="deleted")
    return ret


# --------------------------------------------------------------------------- #
# Shoutout persistence (deck_shoutouts) — per (platform, week, slot), verbatim user text
# --------------------------------------------------------------------------- #
def _shoutouts_present(conn) -> bool:
    """The read path never migrates; a hosted DB can predate deck_shoutouts. Probe so a
    missing table degrades ({} — auto credits stand) instead of 500ing."""
    return bool(conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='deck_shoutouts'"
    ).fetchone())


def _read_shoutouts(conn, platform: str, week: str) -> dict[str, str]:
    """{slot: body} persisted for this (platform, week) — body may be '' (an explicit
    'no shoutout here'). Degrade-safe: {} when the table doesn't exist yet."""
    if not _shoutouts_present(conn):
        return {}
    try:
        return {r["slot"]: r["body"] for r in conn.execute(
            "SELECT slot, body FROM deck_shoutouts WHERE platform = ? AND week = ?",
            (platform, week)).fetchall()}
    except sqlite3.Error:
        return {}


def _write_shoutouts(platform: str, week: str, slots: dict[str, str],
                     updated_by: str) -> None:
    """Upsert the provided shoutout lines (verbatim, '' allowed) for one (platform, week).
    Short-lived read-write connection — the registry write-through pattern; the table itself
    ships via db/schema.sql + the boot migration."""
    from db import db as dbmod  # noqa: PLC0415 — write path only; the read path stays query_only
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    conn = dbmod.get_connection()
    try:
        conn.executemany(
            "INSERT INTO deck_shoutouts (platform, week, slot, body, updated_by, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(platform, week, slot) DO UPDATE SET "
            "body = excluded.body, updated_by = excluded.updated_by, "
            "updated_at = excluded.updated_at",
            [(platform, week, slot, str(body), updated_by, now)
             for slot, body in slots.items()])
        conn.commit()
    finally:
        conn.close()


def _injector_block(result: dict, **fields) -> dict:
    """Shape one injector's outcome for the response. On a HARD injector failure (an 'error' key —
    the inject_* call itself raised, so nothing ran), return ONLY {'error': ...} and OMIT the
    counts: a fabricated 0 would be indistinguishable from a real 'nothing to inject' (a quiet
    week). On success, return the real counts — where a 0 IS a true zero. Each `fields` entry is
    either label=<result_key> (len of that list) or label=<literal bool/int> (passed through)."""
    if result.get("error"):
        return {"error": result["error"]}
    out: dict[str, Any] = {}
    for label, spec in fields.items():
        out[label] = len(result.get(spec, [])) if isinstance(spec, str) else spec
    return out


# --------------------------------------------------------------------------- #
# Assembly
# --------------------------------------------------------------------------- #
def _assemble(conn, api, platform: Optional[str], week: Optional[str],
              followers: Optional[int]) -> dict[str, Any]:
    # Week universe: anchored on the GLOBAL latest published date so the selector is stable
    # across platform changes. Default selected week = the latest week.
    maxd = conn.execute(
        "SELECT MAX(substr(published_at,1,10)) FROM posts WHERE published_at IS NOT NULL"
    ).fetchone()[0]
    today = deck_today()
    # data_through IGNORES future-dated rows: scheduled posts can carry a published_at days
    # ahead, and a single such row must NOT make the in-progress week look "complete". That
    # was the bug — max(published_at) landed in/after the current week, so it got picked.
    real_max = date.fromisoformat(maxd) if maxd else today
    data_through = min(real_max, today)
    current_week_start = _week_start(today)
    # Selector spans the current week back WEEKS_BACK, anchored on TODAY (not max(published_at))
    # so stray future-dated posts can't add phantom weeks. The in-progress week stays
    # SELECTABLE — it's just never the default.
    weeks = _recent_weeks(today, WEEKS_BACK)
    # "Complete" = the most recent week that is ENTIRELY IN THE PAST (its Saturday precedes the
    # current week's Sunday, so never the in-progress week) AND covered by non-future data
    # (its Saturday <= data_through). A platform call reviews that finished week. data_through
    # also keeps a stale DB from defaulting to a beyond-data empty week.
    default_week = resolve_default_week(weeks, current_week_start, data_through)
    sel_week = week if (week in weeks) else default_week
    # Flag a selected week that is the in-progress one (or not yet fully covered by data), so
    # the UI labels it honestly instead of rendering a partial week as a WoW collapse.
    sel_end = date.fromisoformat(_week_bounds(sel_week)[1])
    week_is_partial = sel_end >= current_week_start or sel_end > data_through
    start, end = _week_bounds(sel_week)
    prev_week = _prev_week_label(sel_week)
    pstart, pend = _week_bounds(prev_week)

    # Platforms present in the data, intersected with the deck's target set (for the pills).
    present = {r[0] for r in conn.execute(
        "SELECT DISTINCT platform FROM posts WHERE platform IS NOT NULL")}
    platforms = [p for p in DECK_PLATFORMS if p in present]
    # Per-platform ONLY: All-Platforms was dropped (it mixed cohorts with different metric
    # definitions — threads/X report impressions but never reach, so a "top in-feed performer"
    # could surface with 0 reach). A request without a platform defaults to the first present
    # deck platform instead of assembling a mixed cross-platform deck.
    if platform is None:
        platform = platforms[0] if platforms else DECK_PLATFORMS[0]

    notes: list[str] = []
    this_w = _window_totals(conn, api, platform, start, end)
    prior_w = _window_totals(conn, api, platform, pstart, pend)

    # Slide-1 total followers + slide-8 WoW Followers %: auto-sourced from profile_metrics
    # (Sprout daily snapshot diff) when ingested; the ?followers= / ?wow_followers= params still
    # override. DEGRADE-SAFE: _followers never raises on a missing/empty table, so the deck
    # renders before the followers ingest has run (the migration-incident lesson, proactively).
    followers_block = _followers(conn, platform, end, pend)
    auto_followers = (followers_block or {}).get("current")
    eff_followers = followers if followers is not None else auto_followers

    title = {
        "platform": platform,
        "platform_label": PLATFORM_LABEL.get(platform, "All platforms"),
        "week": sel_week,
        "week_start": start,
        "week_end": end,
        "followers": eff_followers,
        "followers_source": ("manual" if followers is not None
                             else ("sprout_profiles" if auto_followers is not None else None)),
    }
    if eff_followers is None:
        notes.append("Total followers: no profile_metrics for this platform/week yet — pass "
                     "?followers=N, or run the Sprout profiles ingest to auto-source it.")

    post_counts = {
        "this_week": this_w["counts"],
        "prior_week": prior_w["counts"],
        "delta_posts": this_w["counts"]["posts"] - prior_w["counts"]["posts"],
        "per_day": _per_day(conn, api, platform, start, end),
        "format_split": _format_split(conn, api, platform, start, end, notes),
    }
    # Trial BUCKETS for the selected week, computed ONCE (the ticketed-aware computation reads
    # per-reel rows): the Posts-slide count, the featured Trial slide, AND the performer-pool
    # exclusion all read these same buckets, so no two surfaces can ever disagree on what a
    # trial is. The trial set = every burst-day reel outside its day's curated slots — kept OUT
    # of the Top/Bottom performer pools (trials have their own slide and their own comparison
    # context; team feedback 2026-07-14 after a trial appeared on Bottom Performing Reels).
    buckets_tw = _trial_day_buckets(conn, api, platform, start, end)
    buckets_pw = _trial_day_buckets(conn, api, platform, pstart, pend)
    trials_tw = sum(len(reels) - len(flag) for reels, flag, _m in buckets_tw.values())
    trials_pw = sum(len(reels) - len(flag) for reels, flag, _m in buckets_pw.values())
    trial_ids = {r["post_id"] for reels, flag, _m in buckets_tw.values()
                 for r in reels if r["post_id"] not in flag}
    # Posts-slide per-day production cadence. Degrade ladder: ticket-side (curated, when typed
    # coverage exists) -> post-side Sprout fallback (published volume, broad Reel-vs-in-feed
    # split, every week). The manual ?posts_tw= override still wins over both (build_token_values).
    slots_tw, slots_pw = _slot_stats(buckets_tw), _slot_stats(buckets_pw)
    post_counts["production"] = {
        "this_week": _production_data(conn, api, platform, start, end, trial_count=trials_tw,
                                      slot_stats=slots_tw),
        "prior_week": _production_data(conn, api, platform, pstart, pend, trial_count=trials_pw,
                                       slot_stats=slots_pw),
        "this_week_postside": _production_postside(conn, api, platform, start, end,
                                                   trial_count=trials_tw, slot_stats=slots_tw),
        "prior_week_postside": _production_postside(conn, api, platform, pstart, pend,
                                                    trial_count=trials_pw, slot_stats=slots_pw),
    }
    if not post_counts["production"]["this_week"]["has_data"]:
        if post_counts["production"]["this_week_postside"]["has_data"]:
            typed_n = post_counts["production"]["this_week"]["typed_tickets"]
            notes.append(f"Posts-slide cadence: {typed_n} typed sub_type ticket(s) this week — below "
                         f"the {MIN_TYPED_TICKETS}-ticket coverage gate — so the block falls back to "
                         "the POST-SIDE published view (broad Reel-vs-in-feed split, not curated "
                         "BSU/Carousel production; a ticket fragment would misread as the week's "
                         "total). sub_type tagging backfills as ClickUp hygiene resumes; the manual "
                         "?posts_tw= override still wins.")
        else:
            notes.append("Posts-slide cadence: no ticket OR post data for this week — the auto Posts "
                         "block is empty and the manual ?posts_tw= entry stands.")

    # available_metrics drives both the payload descriptor AND the reel trial-floor gate (the
    # reach-based trial proxy must not apply on platforms that report no reach — YouTube/LinkedIn).
    available = _available_metrics(conn, api, platform)
    performers = _performers(conn, api, platform, start, end, notes,
                             reach_available=available["reach"], trial_ids=trial_ids)
    # Lift the informational low-reach-reels signal to the top level (it's a week signal, not a
    # performer). Shown for context; never filters the Bottom Reel.
    low_reach_reels = performers.pop("low_reach_reels", None)

    # Slide-8 WoW: the ACCOUNT-level basis (W27 numbers-QA item 9) — the basis the team's
    # manual deck uses. views/impressions = the account's weekly views sum (Sprout daily
    # profile pull); reach/engaged = the weekly-unique Graph snapshot. Per-figure honest
    # blanks where a source is absent (pre-ingest weeks; no Graph token locally). The
    # per-post sums stay the spine everywhere else (counts, performers, format split).
    acct_this = _account_week(conn, platform, start, end)
    acct_prior = _account_week(conn, platform, pstart, pend)
    wow = _wow_account(acct_this, acct_prior)
    # Followers WoW rides alongside (different source: the followers snapshot diff).
    # None on All-Platforms (deferred) or before the ingest runs -> the token renders blank.
    wow["followers"] = followers_block
    if wow["views"]["current"] is None:
        notes.append("Slide-8 WoW runs on the ACCOUNT-level basis (team convention); no "
                     "account-level daily metrics cover this week yet — run the sync "
                     "(sprout_profiles) to populate them; figures blank rather than fall "
                     "back to the per-post sums (a different metric universe).")
    if wow["reach"]["current"] is None and available.get("reach"):
        notes.append("Accounts Reached (weekly unique) needs the Meta Graph weekly snapshot "
                     "(ingest/graph_weekly.py, META_SYSTEM_USER_TOKEN) — absent here, so the "
                     "reach figure is blank (a weekly unique cannot be summed from days).")

    # Trial Reels slide: the top burst-day surplus reels (the cadence definition), for the
    # per-reel Overview cards + optional Feed-preview. Empty when the week has no burst days.
    # Reads the SAME buckets as the count and the performer exclusion above.
    trial_reels = _featured_trials(api, buckets_tw)

    # CLASSIFICATION RECEIPTS (team ask 2026-07-20, third classification round): every featured
    # trial and every Reel performer carries the one-line day-bucket math that classified it —
    # from the SAME buckets as everything above, so the receipt can never disagree with the
    # placement. Rendered on the Trial panels + Reel stat cards + the deck preview.
    receipts = _cadence_receipts(buckets_tw)
    for tr in trial_reels:
        tr["receipt"] = receipts.get(tr["post_id"])
    for grp in (performers.get("video") or {},):
        for x in (grp.get("top") or []) + (grp.get("bottom") or []):
            x["receipt"] = receipts.get(x["post_id"]) or _normal_day_receipt(x)

    return {
        "platform": platform,
        "platform_label": title["platform_label"],
        "week": sel_week,
        "week_convention": _week_convention_label(),
        "weeks": weeks,
        "week_is_partial": week_is_partial,
        "platforms": platforms,
        "week_start": start,
        "week_end": end,
        "prev_week": prev_week,
        "prev_week_start": pstart,
        "prev_week_end": pend,
        "title": title,
        "post_counts": post_counts,
        "performers": performers,
        "low_reach_reels": low_reach_reels,
        "trial_reels": trial_reels,
        "wow": wow,
        "available_metrics": available,
        "notes": notes,
    }


# --------------------------------------------------------------------------- #
# Scope + window aggregates (main-handle, metric-bearing, non-reply — like /api/split)
# --------------------------------------------------------------------------- #
def _scope(api, platform: Optional[str], start: str, end: str,
           feed_only: bool = False, flagship_only: bool = False) -> tuple[str, list]:
    """The shared WHERE for a windowed, main-handle, metric-bearing population. Returns
    (where_sql, params) for a query that aliases posts `p` and joins the `lm` CTE.

    feed_only=True additionally drops Stories (any *_STORY format): "in-feed" means feed
    posts, so the Top/Bottom performer cohort excludes Stories (which otherwise dominate the
    static bucket — ~90% of it on IG — and surface as junk bottoms like a 788-reach Story).
    It's a CATEGORY filter, not a heuristic. Deliberately NOT applied to the post counts or
    WoW totals: Stories are individually tiny but collectively ~20% of weekly reach, so
    silently dropping them there would materially (and opaquely) move "Accounts Reached".

    flagship_only=True narrows the handle scope from the full main set to Founder's English
    FLAGSHIP tier (api._flagship_handle_clause) — excluding the FounderHQ Video Experience clips
    account + international variants. Used ONLY by the performer cohort (_performers): the
    flagship vs FVVE-clips reach gap is ~70x, so mixing them surfaces a clip as the bottom.
    Counts / WoW keep the full main-handle scope (this is a cohort fix, not a totals change)."""
    main_clause, main_params = (api._flagship_handle_clause() if flagship_only
                                else api._main_handle_clause())
    # week_day() = the v2 convention's membership day (db.db, registered on every conn).
    # The padded substr prefilter is PERFORMANCE, not semantics: it cheaply bounds the rows
    # the Python UDF must judge (an offset-derived day differs from the UTC prefix by at
    # most one calendar day), turning a full-table UDF scan back into a window scan.
    where = ["lm.post_id IS NOT NULL", "p.published_at IS NOT NULL",
             "substr(p.published_at,1,10) BETWEEN date(?,'-1 day') AND date(?,'+1 day')",
             "week_day(p.published_at) BETWEEN ? AND ?", main_clause]
    params: list[Any] = [start, end, start, end, *main_params]
    if platform:
        where.append("p.platform = ?")
        params.append(platform)
    if api.EXCLUDED_FORMATS:
        ph = ",".join("?" for _ in api.EXCLUDED_FORMATS)
        where.append(f"COALESCE(p.post_format,'') NOT IN ({ph})")
        params.extend(api.EXCLUDED_FORMATS)
    if feed_only:
        where.append("UPPER(COALESCE(p.post_format,'')) NOT LIKE '%STORY%'")
    return " AND ".join(where), params


def _window_totals(conn, api, platform, start, end) -> dict:
    """One window's post count + the four WoW metric sums (effective views honest)."""
    where, params = _scope(api, platform, start, end)
    sql = f"""
    {api.LATEST_METRICS_CTE}
    SELECT COUNT(DISTINCT p.post_id)                       AS posts,
           SUM(COALESCE({api.EFFECTIVE_VIEWS_SQL}, 0))     AS views,
           SUM(COALESCE(lm.impressions, 0))               AS impressions,
           SUM(COALESCE(lm.reach, 0))                     AS reach,
           SUM(COALESCE(lm.engagements, 0))              AS interactions
    FROM posts p JOIN lm ON lm.post_id = p.post_id
    WHERE {where}
    """
    r = conn.execute(sql, params).fetchone()
    # "published" = ALL posts published in-window (no metric-snapshot requirement), so the
    # UI can see if recent posts are still awaiting their first Sprout snapshot.
    pub_where, pub_params = _scope_published(api, platform, start, end)
    published = conn.execute(
        f"SELECT COUNT(DISTINCT p.post_id) FROM posts p WHERE {pub_where}", pub_params
    ).fetchone()[0]
    return {
        "counts": {"posts": r["posts"] or 0, "published": published or 0},
        "metrics": {"views": r["views"] or 0, "impressions": r["impressions"] or 0,
                    "reach": r["reach"] or 0, "interactions": r["interactions"] or 0},
    }


def _scope_published(api, platform, start, end) -> tuple[str, list]:
    """Like _scope but WITHOUT the metric-bearing requirement (raw published count)."""
    main_clause, main_params = api._main_handle_clause()
    where = ["p.published_at IS NOT NULL",
             "substr(p.published_at,1,10) BETWEEN date(?,'-1 day') AND date(?,'+1 day')",
             "week_day(p.published_at) BETWEEN ? AND ?", main_clause]
    params: list[Any] = [start, end, start, end, *main_params]
    if platform:
        where.append("p.platform = ?")
        params.append(platform)
    if api.EXCLUDED_FORMATS:
        ph = ",".join("?" for _ in api.EXCLUDED_FORMATS)
        where.append(f"COALESCE(p.post_format,'') NOT IN ({ph})")
        params.extend(api.EXCLUDED_FORMATS)
    return " AND ".join(where), params


def _per_day(conn, api, platform, start, end) -> list[dict]:
    """Metric-bearing post count + effective views per day across the 7-day week (zero-filled)."""
    where, params = _scope(api, platform, start, end)
    sql = f"""
    {api.LATEST_METRICS_CTE}
    SELECT week_day(p.published_at)                   AS d,
           COUNT(DISTINCT p.post_id)                  AS posts,
           SUM(COALESCE({api.EFFECTIVE_VIEWS_SQL}, 0)) AS views
    FROM posts p JOIN lm ON lm.post_id = p.post_id
    WHERE {where}
    GROUP BY d
    """
    by_day = {r["d"]: r for r in conn.execute(sql, params).fetchall()}
    out = []
    d0 = date.fromisoformat(start)
    for i in range(7):
        di = (d0 + timedelta(days=i)).isoformat()
        r = by_day.get(di)
        out.append({
            "date": di,
            "weekday": (d0 + timedelta(days=i)).strftime("%a"),
            "posts": (r["posts"] if r else 0) or 0,
            "views": (r["views"] if r else 0) or 0,
        })
    return out


def _format_split(conn, api, platform, start, end, notes: list) -> dict:
    """Reels from the POST side (post_format ~ REEL — always available); BSU/Carousel from
    the TICKET side (content.sub_type windowed by content.date_done — depends on the
    date_done-ongoing fix; coverage reported honestly)."""
    where, params = _scope(api, platform, start, end)

    # Post-side: the full post_format histogram for the week + a derived Reels count.
    fmt_rows = conn.execute(
        f"{api.LATEST_METRICS_CTE} "
        f"SELECT p.post_format AS fmt, COUNT(DISTINCT p.post_id) AS n "
        f"FROM posts p JOIN lm ON lm.post_id = p.post_id WHERE {where} "
        f"GROUP BY p.post_format ORDER BY n DESC",
        params,
    ).fetchall()
    post_format_counts = {(r["fmt"] or "(none)"): r["n"] for r in fmt_rows}
    reels = sum(r["n"] for r in fmt_rows if "REEL" in (r["fmt"] or "").upper())

    # Ticket-side: BSU / Carousel / Reel from content.sub_type, windowed by date_done.
    dd_max = conn.execute("SELECT MAX(date_done) FROM content").fetchone()[0]
    prefix = SUBTYPE_PREFIX.get(platform)
    if platform and prefix:
        tw = "c.date_done BETWEEN ? AND ? AND UPPER(c.sub_type) LIKE UPPER(?)"
        tp: list[Any] = [start, end, f"{prefix}-%"]
    else:
        tw = "c.date_done BETWEEN ? AND ? AND c.sub_type IS NOT NULL"
        tp = [start, end]
    trow = conn.execute(
        f"""SELECT
              SUM(CASE WHEN UPPER(c.sub_type) LIKE '%BSU%'      THEN 1 ELSE 0 END) AS bsu,
              SUM(CASE WHEN UPPER(c.sub_type) LIKE '%CAROUSEL%' THEN 1 ELSE 0 END) AS carousel,
              SUM(CASE WHEN UPPER(c.sub_type) LIKE '%REEL%'     THEN 1 ELSE 0 END) AS reel,
              COUNT(*) AS typed_tickets
            FROM content c WHERE {tw}""",
        tp,
    ).fetchone()
    # Denominator for coverage: ALL tickets done in the window for this platform scope.
    if platform and prefix:
        dw = "c.date_done BETWEEN ? AND ? AND (c.platform = ? OR UPPER(c.sub_type) LIKE UPPER(?))"
        dp: list[Any] = [start, end, platform, f"{prefix}-%"]
    else:
        dw, dp = "c.date_done BETWEEN ? AND ?", [start, end]
    done = conn.execute(
        f"SELECT COUNT(*) FROM content c WHERE {dw}", dp).fetchone()[0] or 0
    typed = trow["typed_tickets"] or 0
    coverage_pct = round(100.0 * typed / done, 1) if done else None

    production_stale = bool(dd_max and dd_max < start)
    if production_stale:
        notes.append(
            f"BSU/Carousel (ticket-side) is empty for this week because content.date_done is "
            f"stale (max {dd_max}) — the date_done-ongoing fix populates it on the next ClickUp "
            f"sync, after which recent weeks fill in.")

    return {
        "reels": reels,                       # post-side, complete
        "post_format_counts": post_format_counts,
        "production_split": {                 # ticket-side, sub_type-typed
            "bsu": trow["bsu"] or 0,
            "carousel": trow["carousel"] or 0,
            "reel": trow["reel"] or 0,
            "typed_tickets": typed,
        },
        "coverage": {
            "basis": "content.sub_type windowed by content.date_done",
            "tickets_done_in_window": done,
            "typed_tickets": typed,
            "coverage_pct": coverage_pct,
            "date_done_max": dd_max,
            "stale": production_stale,
        },
    }


# --------------------------------------------------------------------------- #
# Posts-slide production cadence (ticket-side per-day BSU/Carousel/Reel + Trial Reels)
# --------------------------------------------------------------------------- #
def _trial_day_buckets(conn, api, platform: Optional[str], start: str,
                       end: str) -> dict[str, tuple[list[dict], set, str]]:
    """Per BURST day: (reels sorted by views desc, flagship post-id set, slot mode) — the ONE
    curated-slot computation the Trial-Reels COUNT, the featured SLIDE, the performer-pool
    exclusion AND the on-deck receipts all read, so no two surfaces can disagree. The curated
    slots are that day's TICKETED reels (a ClickUp post row shares the reel's post_key —
    curated production is definitionally not a trial); a day with NO bridged ticket falls
    back to the top TRIAL_FLAGSHIP_REELS_PER_DAY by views (the conservative floor that keeps
    ticketless weeks identical to the audit-proven W27 math). Mode is "ticketed" | "fallback"
    — the receipt strings name which rule crowned the slot.

    DAYS AND WINDOW share db.db.week_day (week convention v2, 2026-07-21): the population
    filter in _scope and the per-day buckets here derive from the same ET calendar-day
    function, so a Saturday-evening drop whose UTC stamp rolls into Sunday sits in its true
    ET day AND its true ET week — the v1 phantom-bucket seam is gone by construction.
    Normal-cadence days (< TRIAL_BURST_MIN_REELS reels) are absent — they have no trials."""
    where, params = _scope(api, platform, start, end, flagship_only=True)
    sql = f"""
    {api.LATEST_METRICS_CTE}
    SELECT p.post_id, p.platform, p.handle, p.native_post_id, p.permalink, cap.title AS caption,
           p.published_at, substr(p.published_at, 1, 10) AS day,
           {api.EFFECTIVE_VIEWS_SQL} AS views, lm.reach, lm.likes, lm.comments, lm.shares,
           lm.engagements
    FROM posts p JOIN lm ON lm.post_id = p.post_id
    LEFT JOIN content cap ON cap.content_id = p.content_id
    WHERE {where} AND {api.IS_VIDEO_SQL}
    """
    by_day: dict[str, list[dict]] = {}
    for row in conn.execute(sql, params).fetchall():
        r = dict(row)
        r["day"] = _class_day(r["published_at"]) or r["day"]
        by_day.setdefault(r["day"], []).append(r)
    # Ticketed = a clickup post row shares the reel's post_key (the dashboard live-link flow).
    # Keys are computed in Python so callers need no SQL post_key registration.
    ticketed_keys = {
        k for (pl,) in conn.execute(
            "SELECT permalink FROM posts WHERE source = 'clickup' AND permalink IS NOT NULL")
        for k in (api.post_key(pl),) if k
    }
    out: dict[str, tuple[list[dict], set, str]] = {}
    for day, reels in by_day.items():
        if len(reels) < TRIAL_BURST_MIN_REELS:
            continue                                   # normal-cadence day: no trials
        reels.sort(key=lambda r: r["views"] or 0, reverse=True)
        ticketed = [r for r in reels if api.post_key(r["permalink"] or "") in ticketed_keys]
        flagship = {r["post_id"] for r in (ticketed or reels[:TRIAL_FLAGSHIP_REELS_PER_DAY])}
        out[day] = (reels, flagship, "ticketed" if ticketed else "fallback")
    return out


def _trial_reels_count(conn, api, platform: Optional[str], start: str, end: str) -> int:
    """The Posts-slide Trial Reels count — the team's CADENCE-SURPLUS definition (see the
    TRIAL_* constants): per burst day, the reels beyond that day's CURATED slots (ticketed
    reels; top-views floor on ticketless days — _trial_day_buckets), summed over the window.
    W27 audit-proven at 29 (their hand count exactly); W28's two double-ticketed days land it
    at 44 vs their hand-tallied 43 (their own day math sums to 44 — see the TRIAL_* comment).

    No metric dependency for burst detection — it works on reach-less platforms too, and
    correctly counts 0 on normal-cadence weeks (YouTube's 1-2 uploads/day never look like a
    trial batch). The Trial-Reels SLIDE features the top surplus reels from this SAME
    computation (_trial_reels); only the informational low-reach signal (low_reach_reels)
    keeps the separate reach<threshold "never took off" question."""
    return sum(len(reels) - len(flagship)
               for reels, flagship, _m in _trial_day_buckets(conn, api, platform,
                                                             start, end).values())


def _featured_trials(api, buckets: dict[str, tuple[list[dict], set, str]],
                     limit: int = 2) -> list[dict]:
    """The Trial Reels slide's featured reels, from the SAME buckets as the Posts-slide count
    and the performer-pool exclusion (one computation — the surfaces can never disagree):
    every burst-day reel outside that day's curated slots. The slide features the top `limit`
    trials by VIEWS — the team features trial SUCCESSES (their manual featured 300-550K-view
    burst reels), not the never-took-offs.

    THE CURATED SLOTS: every TICKETED reel that day (post_key-bridged to a ClickUp post) —
    curated production is definitionally not a trial, however many ship in one day (the W28
    Supergirl incident: two ticketed productions on Jul 9, and the fixed 1-wide slot featured
    the second as a "trial"). When NO reel that day is ticketed (a ClickUp coverage gap —
    W27's Jun 30), the day's TOP-VIEWS reel conservatively takes the slot: a trial that beat
    an untracked flagship stays hidden rather than ever re-featuring the week's flagship
    headliner as a "trial".

    HONEST DEGRADE: a week with no burst days features nothing (the injector deletes the
    slots — normal-cadence platforms like YouTube never fabricate a trial). Each reel carries
    the per-reel Overview metrics (views/reach/likes/comments/shares/interactions), None-able
    for the card's per-line honesty, plus the native id for the optional Feed-preview fetch."""
    surplus: list[dict] = []
    for reels, flagship, _mode in buckets.values():
        surplus.extend(r for r in reels if r["post_id"] not in flagship)
    surplus.sort(key=lambda r: r["views"] or 0, reverse=True)
    return [{
        "post_id": r["post_id"], "platform": r["platform"], "handle": r["handle"],
        "native_post_id": r["native_post_id"], "permalink": r["permalink"],
        "display_title": api.display_title(r["caption"]),
        "views": r["views"], "reach": r["reach"], "likes": r["likes"],
        "comments": r["comments"], "shares": r["shares"], "interactions": r["engagements"],
    } for r in surplus[:limit]]


def _slot_stats(buckets: dict[str, tuple[list[dict], set, str]]) -> dict[str, int]:
    """Curated-slot bridging stats across a window's burst days — the Posts-slide
    '{ticketed}/{slots} curated slots live-linked' honesty line. A fallback-crowned slot is
    counted in curated_slots but NOT in ticketed_slots, so a low ratio reads as exactly what
    it is: live-link coverage debt, the failure class behind all three team-flag rounds."""
    return {
        "curated_slots": sum(len(f) for _r, f, _m in buckets.values()),
        "ticketed_slots": sum(len(f) for _r, f, m in buckets.values() if m == "ticketed"),
    }


def _receipt_day_label(day: Optional[str]) -> str:
    tz = _day_tz_suffix()
    try:
        d = date.fromisoformat(day or "")
        return f"{d.month}/{d.day} {tz}"
    except ValueError:
        return f"{day} {tz}"


def _cadence_receipts(buckets: dict[str, tuple[list[dict], set, str]]) -> dict[str, str]:
    """post_id -> the one-line classification receipt (compressed day-bucket math) for every
    reel in a burst bucket. Templates are HONESTY-PINNED (tests/web/test_deck.py) — the team
    spot-checks the REASONING on the deck itself, not just the outcome:
      Trial   · 7/16 ET · 7 reels − 1 live-linked slot = 6 trials
      Curated · 7/17 ET · live-linked ticket · 6 reels that day
      Curated · 7/15 ET · day's top-views fallback (no live link bridged) · 8 reels that day
    """
    out: dict[str, str] = {}
    for day, (reels, flagship, mode) in buckets.items():
        n, k = len(reels), len(flagship)
        t = n - k
        label = _receipt_day_label(day)
        slot_phrase = (f"{k} live-linked slot{'s' if k != 1 else ''}" if mode == "ticketed"
                       else f"{k} top-views slot (no live link bridged)")
        crown_phrase = ("live-linked ticket" if mode == "ticketed"
                        else "day's top-views fallback (no live link bridged)")
        for r in reels:
            if r["post_id"] in flagship:
                out[r["post_id"]] = (f"Curated · {label} · {crown_phrase} · "
                                     f"{n} reels that day")
            else:
                out[r["post_id"]] = (f"Trial · {label} · {n} reels − {slot_phrase} = "
                                     f"{t} trial{'s' if t != 1 else ''}")
    return out


def _normal_day_receipt(perf: dict) -> str:
    """The receipt for a Reel performer whose ET day never reached burst cadence — outside
    the buckets, so definitionally not a trial candidate (honest 'nothing to classify')."""
    label = _receipt_day_label(_class_day(perf.get("published_at")))
    return f"Normal cadence · {label} · under {TRIAL_BURST_MIN_REELS} reels that day"


def _production_data(conn, api, platform: Optional[str], start: str, end: str,
                     trial_count: Optional[int] = None,
                     slot_stats: Optional[dict] = None) -> dict:
    """The Posts-slide per-day production cadence for one window, from the TICKET side
    (content.sub_type windowed by content.date_done) + the post-side Trial Reels count.

    has_data is True only when the window carries REAL ticket coverage — at least
    MIN_TYPED_TICKETS typed tickets — so the deck's auto Posts block fills only then and
    otherwise degrades (post-side fallback, then manual; never fabricates a day or a type the
    tickets don't carry, and never renders a misleading 2-ticket fragment as the week's
    production). NOTE: sub_type tagging is sparse — typically 0-2 for recent weeks — so this
    is gated off for most current decks until ClickUp ticket hygiene resumes; the per-day
    cadence/totals still ride the payload for inspection either way."""
    prefix = SUBTYPE_PREFIX.get(platform)
    if platform and prefix:
        tw = "c.date_done BETWEEN ? AND ? AND UPPER(c.sub_type) LIKE UPPER(?)"
        tp: list[Any] = [start, end, f"{prefix}-%"]
    else:
        tw = "c.date_done BETWEEN ? AND ? AND c.sub_type IS NOT NULL"
        tp = [start, end]
    rows = conn.execute(
        f"SELECT c.date_done AS d, c.sub_type AS st FROM content c WHERE {tw} ORDER BY c.date_done",
        tp,
    ).fetchall()

    by_day: dict[str, list[str]] = {}
    bsu = carousel = reel = 0
    for r in rows:
        st = (r["st"] or "").upper()
        if "BSU" in st:
            label, bsu = "BSU", bsu + 1
        elif "CAROUSEL" in st:
            label, carousel = "Carousel", carousel + 1
        elif "REEL" in st:
            label, reel = "Reel", reel + 1
        else:
            # Unrecognized sub_type (Story / Text Post / Long Form / ...) — not one of the three
            # tracked production types. Skip it entirely so the per-day cadence, the totals, and
            # has_data all agree (a day/week of only-untyped tickets never renders a line the
            # "Total:" omits, and degrades to the manual block instead of a contradictory one).
            continue
        if r["d"]:
            by_day.setdefault(r["d"], []).append(label)

    per_day = [{"date": d, "types": by_day[d]} for d in sorted(by_day)]
    # "typed" counts only the RECOGNIZED tracked types, so has_data + coverage match the totals.
    typed = bsu + carousel + reel
    # Coverage: typed tickets vs ALL tickets done in the window for this platform scope.
    if platform and prefix:
        dw = "c.date_done BETWEEN ? AND ? AND (c.platform = ? OR UPPER(c.sub_type) LIKE UPPER(?))"
        dp: list[Any] = [start, end, platform, f"{prefix}-%"]
    else:
        dw, dp = "c.date_done BETWEEN ? AND ?", [start, end]
    done = conn.execute(f"SELECT COUNT(*) FROM content c WHERE {dw}", dp).fetchone()[0] or 0
    return {
        "per_day": per_day,
        "totals": {"bsu": bsu, "carousel": carousel, "reel": reel, "total": bsu + carousel + reel},
        "trial_reels": (trial_count if trial_count is not None
                        else _trial_reels_count(conn, api, platform, start, end)),
        # Curated-slot bridging stats (receipt line: "{t}/{s} curated slots live-linked").
        **(slot_stats or {}),
        "typed_tickets": typed,
        "tickets_done_in_window": done,
        "coverage_pct": round(100.0 * typed / done, 1) if done else None,
        "min_typed_tickets": MIN_TYPED_TICKETS,
        "has_data": typed >= MIN_TYPED_TICKETS,
    }


def _production_postside(conn, api, platform: Optional[str], start: str, end: str,
                         trial_count: Optional[int] = None,
                         slot_stats: Optional[dict] = None) -> dict:
    """Post-side (Sprout) Posts-slide fallback for one window — used ONLY when the ticket side has
    no typed coverage. The HONEST coarser view: per-day PUBLISHED flagship feed posts split by
    BROAD format only (Reel vs in-feed/static) — Sprout can't distinguish BSU vs Carousel, so we
    never invent them. Same cohort as the performers + Trial Reels (_scope flagship + feed), so the
    numbers reconcile; it populates on every platform (IG/FB/YT/LI). Raw published volume (includes
    trials, hence the separate Trial Reels line + the published-counts note the formatter adds)."""
    where, params = _scope(api, platform, start, end, feed_only=True, flagship_only=True)
    rows = conn.execute(
        f"""{api.LATEST_METRICS_CTE}
        SELECT week_day(p.published_at) AS d, {api.IS_VIDEO_SQL} AS is_video,
               COUNT(DISTINCT p.post_id) AS n
        FROM posts p JOIN lm ON lm.post_id = p.post_id
        WHERE {where} GROUP BY d, is_video""",
        params,
    ).fetchall()
    by_day: dict[str, dict] = {}
    reels = statics = 0
    for r in rows:
        slot = by_day.setdefault(r["d"], {"reel": 0, "static": 0})
        if r["is_video"]:
            slot["reel"] += r["n"]
            reels += r["n"]
        else:
            slot["static"] += r["n"]
            statics += r["n"]
    per_day = [{"date": d, "reel": by_day[d]["reel"], "static": by_day[d]["static"]}
               for d in sorted(by_day)]
    return {
        "per_day": per_day,
        "totals": {"reel": reels, "static": statics, "total": reels + statics},
        "trial_reels": (trial_count if trial_count is not None
                        else _trial_reels_count(conn, api, platform, start, end)),
        # Curated-slot bridging stats (receipt line: "{t}/{s} curated slots live-linked").
        **(slot_stats or {}),
        "source": "post_side",
        "has_data": (reels + statics) > 0,
    }


# --------------------------------------------------------------------------- #
# Performers (top/bottom, video=Reels + static=in-feed) with the credited editor
# --------------------------------------------------------------------------- #
def _trial_reels(conn, api, platform: Optional[str], start: str, end: str,
                 limit: int = 2) -> list[dict]:
    """Standalone form of the featured-trials computation (kept for direct callers/tests;
    _assemble reuses its precomputed buckets via _featured_trials instead)."""
    return _featured_trials(api, _trial_day_buckets(conn, api, platform, start, end), limit)


def _performers(conn, api, platform, start, end, notes: list, reach_available: bool = True,
                trial_ids: Optional[set] = None) -> dict:
    # feed_only: Top/Bottom in-feed are FEED posts — Stories are excluded (category fix), so a
    # 788-reach Story can't surface as "bottom in-feed". Counts/WoW keep their full cohort.
    # flagship_only: the cohort dissects Founder's FLAGSHIP posts only — the FounderHQ Video
    # Experience clips account (and international variants) reach ~70x lower, so a clip would
    # otherwise be the "bottom performer". Principled tier scope, not a reach floor.
    # trial_ids: burst-day surplus reels (the SAME set the Trial slide + count read) — kept out
    # of BOTH the top and bottom Reel pools; trials compare on their own slide, never here.
    where, params = _scope(api, platform, start, end, feed_only=True, flagship_only=True)
    rows = conn.execute(
        f"""
        {api.LATEST_METRICS_CTE}
        SELECT p.post_id, p.platform, p.handle, p.post_format, p.permalink,
               p.native_post_id, p.published_at, cap.title AS caption,
               {api.EFFECTIVE_VIEWS_SQL} AS views, lm.impressions, lm.reach, lm.engagements,
               lm.likes, lm.comments, lm.shares, lm.saves,
               {api.VIEWS_FLAG_SQL} AS views_are_impressions,
               {api.IS_VIDEO_SQL}   AS is_video
        FROM posts p JOIN lm ON lm.post_id = p.post_id
        LEFT JOIN content cap ON cap.content_id = p.content_id
        WHERE {where}
        """,
        params,
    ).fetchall()

    def shape(r: dict) -> dict:
        is_video = bool(r["is_video"])
        return {
            "post_id": r["post_id"], "platform": r["platform"], "handle": r["handle"],
            "handle_type": api._segment(r["handle"]),
            "post_format": r["post_format"], "is_video": is_video,
            # In-feed ranks by REACH: the slide headlines "Accounts reached" and the team
            # curates by reach, so sort matches display (W27 QA: their bottom pair was
            # exactly our weakest-two by reach). Reels keep views (their headline metric).
            "metric": "views" if is_video else "reach",
            "value": (r["views"] or 0) if is_video else (r["reach"] or 0),
            # views/interactions kept None-able (NOT coerced) for the stats card's per-line honesty
            # (a not-captured metric is omitted, not shown as a fabricated 0); ranking uses `value`,
            # which coerces independently above, so the cohort ordering is unaffected.
            "views": r["views"], "views_are_impressions": bool(r["views_are_impressions"]),
            "impressions": r["impressions"] or 0, "reach": r["reach"] or 0,
            "interactions": r["engagements"],
            # Engagement-row metrics for the reconstructed stats card — also None-able for the same
            # honesty reason (omit what Sprout didn't capture vs. show a real 0).
            "likes": r["likes"], "comments": r["comments"], "shares": r["shares"],
            "saves": r["saves"],
            "display_title": api.display_title(r["caption"]),
            "permalink": r["permalink"],
            "published_at": r["published_at"],   # receipts derive the ET day label from this
            # thumbnail REFERENCE: slice 2 resolves the actual image (oEmbed/Graph/Drive);
            # for now the dereferenceable handles travel with each performer.
            "native_post_id": r["native_post_id"],
            "thumbnail": None,
            "editor": None,   # filled by the post_key bridge below
        }

    video = [shape(dict(r)) for r in rows if bool(r["is_video"])]
    static = [shape(dict(r)) for r in rows if not bool(r["is_video"])]
    # TRIAL EXCLUSION (team feedback 2026-07-14, after a trial surfaced as Bottom Reel): the
    # burst-day surplus set — the exact posts the Trial slide counts/features — never enters
    # the Reel performer pools, top OR bottom. Trials have their own comparison context; a
    # 300K-view trial is not a "top reel" and a 116K-view trial is not a believed-in flop.
    trials_dropped = 0
    if trial_ids:
        trials_dropped = sum(1 for x in video if x["post_id"] in trial_ids)
        video = [x for x in video if x["post_id"] not in trial_ids]
    if trials_dropped:
        notes.append(f"{trials_dropped} trial reel(s) excluded from Top/Bottom Reels — trials "
                     "compare on the Trial Reels slide, never against the curated flagships.")
    # Reach guard: the in-feed slides headline "Accounts reached", so a Top/Bottom in-feed
    # performer MUST have reach. Drop reach-0/null statics (e.g. a Facebook air_meta reach gap)
    # so a "top performer" can never render "0 viewers". Reels rank by VIEWS and are NOT guarded.
    reach_dropped = sum(1 for x in static if (x["reach"] or 0) <= 0)
    static = [x for x in static if (x["reach"] or 0) > 0]
    if reach_dropped:
        notes.append(f"{reach_dropped} in-feed post(s) excluded from Top/Bottom performers — no "
                     "reach reported (the slide headlines Accounts Reached). Reels are unaffected.")
    video.sort(key=lambda x: x["value"], reverse=True)
    static.sort(key=lambda x: x["value"], reverse=True)

    def split(lst: list, bottom_min_views: int = 0, top_min_reach: Optional[int] = None,
              bottom_below_reach: Optional[int] = None) -> dict:
        nonzero = [x for x in lst if x["value"] > 0]
        # BENCHMARK GATE (team convention, web/deck_config.py): a post joins the DISPLAYED top
        # list only at/above the stated accounts-reached benchmark — the week's best post below
        # it stays off the slide (the caller renders the honest under-benchmark line instead).
        qualified = ([x for x in nonzero if (x["reach"] or 0) >= top_min_reach]
                     if top_min_reach else nonzero)
        top = qualified[:PERFORMER_N]
        out: dict[str, Any] = {}
        if bottom_below_reach is not None:
            # BOTTOM THRESHOLD MODE (team decision 2026-08-03 — web/deck_config.py
            # BOTTOM_REACH_THRESHOLDS; currently Instagram only): bottom membership is
            # ABSOLUTE, not positional — every post whose MEASURED reach sits below the
            # stated accounts-reached bar is a bottom performer, weakest first (the
            # cohort's own ranking metric, via the same reversed() walk the position
            # branch uses). A DISPLAYED Top post never repeats here; a reach-gap post
            # (reach NULL/0) is a data gap, not a measured sub-bar reach — the bar
            # compares `reach` explicitly, NEVER `value` (value = VIEWS for reels).
            displayed = {x["post_id"] for x in top}
            below = [x for x in nonzero if 0 < (x["reach"] or 0) < bottom_below_reach]
            overlap = sum(1 for x in below if x["post_id"] in displayed)
            pool = [x for x in reversed(nonzero)
                    if 0 < (x["reach"] or 0) < bottom_below_reach
                    and x["post_id"] not in displayed]
            out["bottom_threshold"] = {"below_reach": bottom_below_reach,
                                       "below": len(below), "overlap_excluded": overlap}
        else:
            # POSITION MODE (unchanged — every platform without a BOTTOM_REACH_THRESHOLDS
            # entry keeps this exact path): bottom = weakest non-zero performers
            # (ascending). The pool excludes the DISPLAYED top AND the notional (ungated)
            # best-ranked posts: a sub-benchmark near-miss is neither a top performer nor
            # a "weakest this week" — it simply stays off both lists.
            top_ids = ({x["post_id"] for x in top}
                       | {x["post_id"] for x in nonzero[:PERFORMER_N]})
            pool = [x for x in reversed(nonzero) if x["post_id"] not in top_ids]
        # Believed-in floor (reels only): the BOTTOM must be the lowest reel that got REAL
        # distribution, not trial-territory. Reels rank by views, so the floor keys on `value`
        # (= views for video) — excludes value < bottom_min_views from the bottom pool ONLY; the
        # TOP and the cohort size `n` are untouched. On a quiet week where too few clear the line,
        # the pool (and so the bottom) shrinks or empties — shown as fewer, never backfilled with a
        # sub-line trial. (Applies in BOTH bottom modes: under the threshold rule a sub-bar reel
        # must still have cleared the believed-in line to show as a flop.)
        excluded = 0
        if bottom_min_views:
            kept = [x for x in pool if (x["value"] or 0) >= bottom_min_views]
            excluded = len(pool) - len(kept)
            pool = kept
        bottom = pool[:PERFORMER_N]
        out.update({"top": top, "bottom": bottom, "n": len(nonzero),
                    "bottom_below_floor": excluded})
        if bottom_below_reach is not None:
            out["bottom_threshold"]["shown"] = len(bottom)
            out["bottom_threshold"]["truncated"] = max(0, len(pool) - PERFORMER_N)
        return out

    # The Bottom-Reel believed-in floor is VIEWS-based and applied on the platforms where Founder's
    # reels run at that scale — the reach-reporting ones (IG/FB). Reach-less YouTube Shorts run an
    # order of magnitude lower, so the 100K line doesn't fit them: they keep their genuine lowest
    # reel (reels rank by views). The reach<5000 Trial-Reels COUNT is a SEPARATE informational
    # proxy (tracks the team's hand-count) and is likewise reach-gated.
    # Team benchmarks for the TOP slides (config, per platform — web/deck_config.py).
    from web.deck_config import (BOTTOM_REACH_THRESHOLDS, PERFORMER_BENCHMARKS,  # noqa: PLC0415
                                 benchmark_label)
    from web.deck_generate import fmt_k as _fmt_compact  # noqa: PLC0415 — one number voice
    bm = PERFORMER_BENCHMARKS.get(platform) or {}
    static_min, video_min = bm.get("static_min_reach"), bm.get("video_min_reach")
    # Bottom THRESHOLD bars (config; Instagram only today). A reach bar is meaningless on a
    # platform that reports no reach, so both bars require reach_available — if reach ever
    # went dark on a thresholded platform the bottoms would degrade to position mode (and
    # the payload would say so via the missing bottom_threshold block).
    bt_cfg = (BOTTOM_REACH_THRESHOLDS.get(platform) or {}) if reach_available else {}
    static_bar = bt_cfg.get("static_below_reach")
    video_bar = bt_cfg.get("video_below_reach")

    if reach_available:
        # Low-reach signal: REAL-but-low reach only (0 < reach < threshold). A reach-0/NULL reel
        # is a reach data gap, not a never-took-off trial — the floor keeps this honest on the
        # sparse-reach Facebook weeks (reach>0 is a no-op on Instagram).
        low_reach_reels = sum(1 for x in video if 0 < (x["reach"] or 0) < LOW_REACH_REEL_THRESHOLD)
        video_split = split(video, bottom_min_views=BOTTOM_REEL_MIN_VIEWS, top_min_reach=video_min,
                            bottom_below_reach=video_bar)
        floor_applied = True
        floor_note = (f"Bottom Reel = the lowest flagship reel that cleared {BOTTOM_REEL_MIN_VIEWS:,} "
                      "views — Founder's believed-in line. Reels below it are trial-territory (the "
                      "median flagship reel sits well under it) and are excluded from the bottom "
                      "slot, so the bottom is a real flop, not a trial. On a quiet week where too "
                      "few clear the line, the slot shows fewer (or none) rather than backfilling a "
                      "trial.")
    else:
        low_reach_reels = 0
        video_split = split(video)   # reach-less platform (YouTube): keep the genuine lowest reel
        floor_applied = False
        floor_note = ("Bottom-Reel views floor not applied: this platform reports no reach and its "
                      f"reels run well below the {BOTTOM_REEL_MIN_VIEWS:,}-view line, so the bottom "
                      "is the genuine lowest-viewed reel (reels rank by views).")

    static_split = split(static, top_min_reach=static_min, bottom_below_reach=static_bar)

    def _benchmark_block(kind: str, min_reach: Optional[int], ranked: list,
                         grp: dict) -> Optional[dict]:
        """The honest under-benchmark state for a TOP slide: how many qualified, and — when
        NONE did — the closest miss (by reach) so the slide can say 'closest: X at 940K'
        instead of going blank or padding with sub-benchmark posts."""
        if not min_reach:
            return None
        label = benchmark_label(min_reach)
        block: dict[str, Any] = {"min_reach": min_reach, "label": label,
                                 "qualified": len(grp["top"])}
        if not grp["top"]:
            pool = [x for x in ranked if (x["reach"] or 0) > 0]
            noun = "Reel" if kind == "video" else "in-feed post"
            if pool:
                closest = max(pool, key=lambda x: x["reach"] or 0)
                block["closest"] = {"post_id": closest["post_id"], "reach": closest["reach"],
                                    "views": closest["views"],
                                    "display_title": closest["display_title"]}
                block["message"] = (f"No {noun} reached the {label} benchmark this week — "
                                    f"closest: {_fmt_compact(closest['reach'])} reached")
                if kind == "video" and closest.get("views"):
                    block["message"] += f" ({_fmt_compact(closest['views'])} views)"
            else:
                block["message"] = f"No {noun} reached the {label} benchmark this week"
            notes.append(block["message"] + ".")
        return block

    video_split["benchmark"] = _benchmark_block("video", video_min if reach_available else None,
                                                video, video_split)
    static_split["benchmark"] = _benchmark_block("static", static_min, static, static_split)

    def _bottom_absence_block(kind: str, grp: dict, bar: Optional[int]) -> Optional[dict]:
        """THRESHOLD MODE ONLY: the honest state of an EMPTY Bottom slide, in plain language
        that names WHICH emptiness is true — never a generic "no data". Rendered onto the
        slide's own reach line by deck_generate.reach_line_requests (the *_bot1_reach twin
        of the Top slides' under-benchmark message). Position-mode platforms return None
        and keep their existing byte-identical payloads."""
        bt = grp.get("bottom_threshold")
        if bar is None or bt is None or grp["bottom"]:
            return None
        label = benchmark_label(bar)
        noun = "Reel" if kind == "video" else "in-feed post"
        below, overlap = bt["below"], bt["overlap_excluded"]
        if grp["n"] == 0:
            if kind == "static" and reach_dropped:
                reason, message = "no_measured_reach", (
                    f"{reach_dropped} {noun}(s) this week, but none reported reach — "
                    "nothing rankable on an Accounts-Reached slide.")
            elif kind == "video" and trials_dropped:
                reason, message = "all_trials", (
                    f"All {trials_dropped} Reels this week were trials — trials compare "
                    "on the Trial Reels slide, not here.")
            else:
                reason, message = "no_posts", f"No {noun}s this week."
        elif below == 0:
            reason = "all_cleared"
            message = (f"The week's only {noun} cleared the {label} accounts-reached bar "
                       "— no bottom performer to show." if grp["n"] == 1 else
                       f"All {grp['n']} {noun}s cleared the {label} accounts-reached bar "
                       "this week — no bottom performer to show.")
        elif below - overlap == 0:
            reason = "all_on_top"
            message = (f"Every {noun} under the {label} bar is already on the Top slide "
                       "this week.")
        else:
            # Reels only by construction: statics have no floor, so a non-empty sub-bar
            # pool always yields a bottom for them.
            reason = "all_below_believed_in_floor"
            message = (f"{below - overlap} Reel(s) under the {label} bar all sat below "
                       f"the {BOTTOM_REEL_MIN_VIEWS:,}-view believed-in line "
                       "(trial-territory) — no believed-in flop to show.")
        notes.append(message)
        return {"reason": reason, "message": message}

    # Attached ONLY when a message exists (threshold platforms with an empty bottom), so
    # position-mode payloads (YouTube/LinkedIn/Facebook-generic) stay byte-identical.
    static_absence = _bottom_absence_block("static", static_split, static_bar)
    if static_absence:
        static_split["bottom_absence"] = static_absence
    video_absence = _bottom_absence_block("video", video_split, video_bar)
    if video_absence:
        video_split["bottom_absence"] = video_absence
    # Honest cap: threshold membership can exceed the PERFORMER_N display cap — say so.
    # The stated count is EVERYTHING under the bar (minus Top-displayed), not just the
    # floor-cleared survivors — "8 under the bar, showing 5" must never read as "only 8
    # existed" when the believed-in floor dropped more.
    # The SLIDE renders at most RENDERED_BOTTOM_CARDS (2 — deck_bottom_pair); the payload
    # list keeps up to PERFORMER_N. Whenever more sit under the bar than the slide shows,
    # say so — naming the rendered count AND the preview list when they differ.
    from web.deck_config import RENDERED_BOTTOM_CARDS  # noqa: PLC0415
    for grp, noun in ((static_split, "in-feed posts"), (video_split, "Reels")):
        bt = grp.get("bottom_threshold")
        if not bt:
            continue
        under = bt["below"] - bt["overlap_excluded"]
        rendered = min(RENDERED_BOTTOM_CARDS, bt["shown"])
        if under > rendered:
            floored = " that cleared the believed-in views line" if grp["bottom_below_floor"] else ""
            listed = (f"; the preview lists the weakest {bt['shown']}"
                      if bt["shown"] > rendered else "")
            notes.append(f"Bottom {noun}: {under} under the "
                         f"{benchmark_label(bt['below_reach'])} accounts-reached bar this "
                         f"week — the slide renders the weakest {rendered}{floored}{listed}.")

    out = {"video": video_split, "static": static_split,
           "scope": "flagship",  # FOUNDER_MAIN_HANDLES only (no FVVE clips / international)
           "editor_basis": ("post_key() attribution bridge (post -> ClickUp ticket -> credit; "
                            "designer credit preferred, assignee-based editor otherwise)"),
           "bottom_reel_floor": {
               "min_views": BOTTOM_REEL_MIN_VIEWS if floor_applied else None,
               "applied": floor_applied,
               "excluded": video_split["bottom_below_floor"],
               "note": floor_note,
           },
           "low_reach_reels": {
               "count": low_reach_reels,
               "threshold_reach": LOW_REACH_REEL_THRESHOLD,
               "reach_reported": reach_available,
               "note": (f"~{low_reach_reels} reels under {LOW_REACH_REEL_THRESHOLD:,} reach this "
                        "week — trials that never took off (informational). The Posts-slide "
                        "Trial Reels COUNT uses the team's cadence-surplus definition instead; "
                        "the Bottom-Reel slot uses the separate believed-in views floor above."),
           }}
    # Honest cohort note: performers are flagship-tier only (the principled fix for the FVVE-clip
    # "bottom performer", not a reach floor). Surfaced so a thin flagship week reads as scope, not loss.
    notes.append("Top/Bottom performers are scoped to Founder's flagship accounts only — the FounderHQ "
                 "Video Experience clips (and international variants) reach ~70x lower and are a "
                 "separate cohort, so they're excluded here (not a reach floor).")
    if video_split["bottom_below_floor"]:
        notes.append(f"Bottom Reel excludes {video_split['bottom_below_floor']} reel(s) below "
                     f"{BOTTOM_REEL_MIN_VIEWS:,} views (trial-territory), so it's the lowest reel "
                     "that cleared Founder's believed-in line.")
    if floor_applied and video and not video_split["bottom"] and video_bar is None:
        # POSITION MODE ONLY: its "below the top tier" phrasing describes the positional
        # rule; threshold platforms state their emptiness via bottom_absence above.
        notes.append("Bottom Reel omitted this week: no flagship reel below the top tier cleared "
                     f"the {BOTTOM_REEL_MIN_VIEWS:,}-view believed-in line, so the slot shows "
                     "nothing rather than presenting a trial-territory reel as a flop (honest "
                     "degrade, not a gap).")

    # Resolve the credited editor for every shown performer, in ONE query scoped to their
    # post_keys. Mirrors web.api.post_detail's bridge: post permalink -> post_key -> the
    # ClickUp post(s) sharing that key -> their content (and ticket siblings) -> editor.
    shown = [x for grp in (out["video"], out["static"]) for x in (grp["top"] + grp["bottom"])]
    link_of = {x["post_id"]: api.post_key(x["permalink"]) for x in shown}
    want = sorted({k for k in link_of.values() if k})
    automated_skipped = 0
    automated_checkable = True
    if want:
        from web import credit as credit_mod  # noqa: PLC0415 — display copy, request-time
        # is_automated is a NEWER column and this read path never migrates — the same
        # deploy-before-sync window web.api.editors probes for. Selecting it unguarded would
        # 503 the WHOLE deck in that window (adversarial review caught exactly that), which is
        # the outage this file already learned about once (see _profile_metrics_present).
        # Probe, and when it's absent say so rather than either crashing or asserting humanity.
        automated_checkable = any(row["name"] == "is_automated"
                                  for row in conn.execute("PRAGMA table_info(people)"))
        automated_expr = "COALESCE(pe.is_automated, 0)" if automated_checkable else "NULL"
        marks = ",".join("?" for _ in want)
        # Per link, per role: a DESIGNER credit (the explicit ClickUp "Designer" field,
        # prospective-only) beats the assignee-derived editor for the shoutout; tickets
        # without one behave byte-identically to before. Setting the field on an old
        # ticket corrects that post's shoutout with no backfill project.
        by_link: dict[str, dict[str, list]] = {}
        for r in conn.execute(
            f"""
            SELECT post_key(cp.permalink) AS link, pe.person_id, pe.display_name,
                   LOWER(cr.role) AS role, cr.attribution_method AS method,
                   {automated_expr} AS is_automated
            FROM posts cp
            JOIN content cc  ON cc.content_id = cp.content_id
            JOIN content sib ON sib.content_id = cc.content_id
                             OR (cc.clickup_task_id IS NOT NULL
                                 AND sib.clickup_task_id = cc.clickup_task_id)
            JOIN credits cr  ON cr.content_id = sib.content_id
                             AND LOWER(cr.role) IN ('editor', 'designer')
            JOIN people pe   ON pe.person_id = cr.person_id
            WHERE cp.source = 'clickup' AND cp.permalink IS NOT NULL
              AND post_key(cp.permalink) IN ({marks})
            """,
            want,
        ).fetchall():
            # D3 DEFENCE-IN-DEPTH. No automated agent can reach this query today — all 7,870
            # automated_rule credits sit on sprout-origin content and this bridge requires
            # cp.source='clickup' (measured 2026-07-27: 0 automated credits on a clickup-source
            # post). But 725 of them DO sit on deck-platform posts (FB 688 / IG 34 / YT 3), held
            # out only by that join. The deck is protected by an accident of the join, not by a
            # rule — so state the rule. An agent is not a person and is never shouted out.
            if r["is_automated"]:
                automated_skipped += 1
                continue
            bucket = by_link.setdefault(r["link"], {"designer": [], "editor": []})[r["role"]]
            prior = next((e for e in bucket if e["person_id"] == r["person_id"]), None)
            # STRONGEST TIER WINS, not the first row back. This bridge joins a ticket's
            # SIBLING content rows, so one person legitimately arrives twice — an `assignee`
            # credit on `clickup:<id>` and an `asset_provider_fallback` on its Drive-asset
            # sibling. Taking whichever row SQLite returned first made the rendered provenance
            # depend on rowid order: adversarial review reproduced a confirmed assignee
            # rendering "via asset drop" purely by creating the sibling row first. That is the
            # inverse error — a real person marked with weaker evidence they did not earn —
            # so rank by credit.tier_rank, the same precedence resolve_editor_credit uses.
            if prior is not None:
                cand = credit_mod.tier_for(r["role"], r["method"])
                if credit_mod.tier_rank(cand) < credit_mod.tier_rank(prior["credit_via"]):
                    prior.update({
                        "credit_via": cand,
                        "credit_method": r["method"],
                        "credit_label": (credit_mod.tier_label(cand) if cand is not None
                                         else credit_mod.UNVERIFIED_LABEL),
                        "credit_is_weaker": (cand in credit_mod.WEAKER_TIERS
                                             if cand is not None else True),
                    })
            if prior is None:
                # D2. Carry the credit's PROVENANCE CLASS, not just the name. An
                # asset_provider_fallback is a weaker evidence class than a confirmed
                # assignment, and a bare name renders as confirmed — the tier + its house
                # label (web/credit.py, one vocabulary everywhere) travel with the person so
                # the shoutout can say which it is.
                via = credit_mod.tier_for(r["role"], r["method"])
                # FAIL CLOSED on an unresolved tier. Every _CREDIT_TIERS predicate requires
                # role='editor' (or 'ideator'), but this bridge also selects — and PREFERS —
                # 'designer'. There are 0 designer credits today, so this is latent, not live;
                # but the Designer field is prospective-only by design, so the day it gets used
                # every designer credit would render as confirmed regardless of its method,
                # which is exactly the D2 defect surviving its own fix. An unclassifiable
                # credit is marked unverified, never silently promoted to confirmed.
                resolved = via is not None
                bucket.append({"person_id": r["person_id"], "display_name": r["display_name"],
                               "credit_via": via,
                               "credit_method": r["method"],
                               "credit_label": (credit_mod.tier_label(via) if resolved
                                                else credit_mod.UNVERIFIED_LABEL),
                               "credit_is_weaker": (via in credit_mod.WEAKER_TIERS
                                                    if resolved else True)})
        for x in shown:
            roles = by_link.get(link_of[x["post_id"]] or "", {"designer": [], "editor": []})
            eds = roles["designer"] or roles["editor"]   # designer-first, else assignee-based
            x["editor"] = eds[0] if eds else None
            x["editors"] = eds
    # Honest per-reason note whenever a SHOWN performer carries no editor — the deck clears
    # that Shoutout line rather than shipping "Shoutout  🫶", and this says WHY. Two distinct
    # reasons: the permalink form doesn't key at all (FB pfbid//share/ slugs, LinkedIn — a
    # known abstain beats a false credit), or the key exists but no ClickUp ticket carries
    # that post's live link (a coverage gap the Review Queue's match-accept flow closes).
    no_key = sum(1 for x in shown if not link_of[x["post_id"]] and x.get("editor") is None)
    no_ticket = sum(1 for x in shown if link_of[x["post_id"]] and x.get("editor") is None)
    if no_key or no_ticket:
        reasons = []
        if no_key:
            reasons.append(f"{no_key} whose permalink form can't be keyed (post_key abstains — "
                           "e.g. FB pfbid//share/ forms, LinkedIn)")
        if no_ticket:
            reasons.append(f"{no_ticket} with no ClickUp ticket carrying that post's live link "
                           "(the Review Queue's match-accept flow closes these)")
        notes.append("Editor credit unavailable for " + " and ".join(reasons) + " — the deck "
                     "clears those Shoutout lines (or use the Shoutouts fields to write them "
                     "yourself; your text lands verbatim).")
    # Provenance notes: the deck says out loud when a shown credit rests on weaker evidence
    # than a confirmed assignment, and when an automated agent was held out of the shoutouts.
    weaker = sorted({(x["editor"] or {}).get("credit_label")
                     for x in shown if (x.get("editor") or {}).get("credit_is_weaker")} - {None})
    if weaker:
        n = sum(1 for x in shown if (x.get("editor") or {}).get("credit_is_weaker"))
        notes.append(f"{n} shown credit(s) rest on weaker evidence than a confirmed ticket "
                     f"assignment ({', '.join(weaker)}). Every shown credit carries its "
                     "provenance class in the payload, and the Shoutout slots that render a "
                     "name render the provenance beneath it — so a fallback is never read as "
                     "a confirmed credit.")
    if automated_skipped:
        notes.append(f"{automated_skipped} automated (non-human) credit(s) excluded from the "
                     "Shoutout lines — an automated agent ranks nowhere on this deck and is "
                     "never thanked as a person.")
    if not automated_checkable and any(x.get("editor") for x in shown):
        # Honest degrade, NOT a silent one: we could not check non-humanness this request.
        # Suppressing every credit instead would strip real editors of their shoutout over a
        # transient metadata gap — the inverse error, and the one that hurts people.
        notes.append("Automated-entity check unavailable this request (the people.is_automated "
                     "column resolves on the next sync) — shown credits are NOT verified as "
                     "human. Their evidence class is still shown; re-generate after a sync for "
                     "the verified state.")
    return out


# --------------------------------------------------------------------------- #
def _wow_account(this_a: dict, prior_a: dict) -> dict:
    """Slide-8 WoW on the ACCOUNT basis (the W27 numbers-QA basis switch). Same shape as the
    old per-post _wow — {current, prior, delta, pct} per metric — but None-able throughout:
    a metric whose source is absent for either week carries None values and a None pct,
    which every consumer already renders as an omitted figure (never a fabricated 0 or a
    -100% cliff). `views` and `impressions` both carry the account views sum — at account
    level they are ONE number (the template's "Views (Impressions)" label says exactly
    that); both payload keys are kept so no consumer breaks. `engaged` rides along for
    consumers that can show it (the template has no slot for it today)."""
    def d(cur: Optional[int], prev: Optional[int]) -> dict:
        pct = None
        if cur is not None and prev:
            # + 0.0 normalizes IEEE -0.0 (a sub-rounding-step decline), which would otherwise
            # render "+0.0%" green for a down week (-0.0 >= 0 is True in the renderers).
            pct = round(100.0 * (cur - prev) / prev, 1) + 0.0
        return {"current": cur, "prior": prev,
                "delta": (cur - prev) if (cur is not None and prev is not None) else None,
                "pct": pct}
    views = d(this_a.get("views"), prior_a.get("views"))
    return {"views": views, "impressions": dict(views),
            "reach": d(this_a.get("reach"), prior_a.get("reach")),
            "interactions": d(this_a.get("interactions"), prior_a.get("interactions")),
            "engaged": d(this_a.get("engaged"), prior_a.get("engaged"))}


def _profile_metrics_present(conn) -> bool:
    """The read path never migrates; a hosted DB can predate the profile_metrics table. Probe so a
    missing table degrades (None / no followers) instead of 500ing (the is_automated-outage lesson)."""
    return bool(conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='profile_metrics'"
    ).fetchone())


def _followers_count_at(conn, profile_id: str, day: str) -> Optional[int]:
    """The followers_count snapshot on/just-before `day` for one Sprout profile, or None when there
    is no snapshot at/before that day (e.g. a week before the followers ingest began). Degrade-safe:
    a missing table or a query error returns None, never raises."""
    if not profile_id or not _profile_metrics_present(conn):
        return None
    try:
        r = conn.execute(
            "SELECT followers_count FROM profile_metrics "
            "WHERE profile_id = ? AND source_system = 'sprout' "
            "AND followers_count IS NOT NULL AND captured_at <= ? "
            "ORDER BY captured_at DESC LIMIT 1",
            (profile_id, day),
        ).fetchone()
    except sqlite3.Error:
        return None
    return r[0] if r else None


def _weekly_insights_present(conn) -> bool:
    """The read path never migrates; a hosted DB can predate profile_weekly_insights. Probe so
    a missing table degrades (None reach/engaged) instead of 500ing."""
    return bool(conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='profile_weekly_insights'"
    ).fetchone())


def _account_week(conn, platform: Optional[str], start: str, end: str) -> dict:
    """One Sun–Sat week's ACCOUNT-level figures (the basis of slide 8 + the 10-week table
    since the W27 numbers-QA basis switch):

      views        — SUM of the profile's daily `impressions` (Sprout account analytics; on
                     IG this is the account's total views incl. Stories — the weekly sum
                     reproduced the team's manual "Views" to 0.001%),
      interactions — Graph `total_interactions` range total when the weekly snapshot carries
                     it (digit-matches the manual's "Content Interactions" within 0.03% on
                     settled weeks), else the SUM of the profile's daily `engagements`
                     (Sprout — an account-level approximation that runs ~-3% fresh and up to
                     ~-20% on settled weeks; still the same metric universe),
      reach        — the week's UNIQUE accounts reached (Meta Graph period=week snapshot in
                     profile_weekly_insights — digit-exact vs the manual table, W26 9,062,242),
      engaged      — accounts_engaged (Graph range total of daily uniques — ALSO digit-exact
                     vs the manual's "Accounts Engaged" row on W24/W25/W26).

    DEGRADE-HONEST: every figure is None (a blank, never 0) where its source is absent — a
    pre-ingest week, a platform without the daily columns, or a DB without the Graph
    snapshot (e.g. local without META_SYSTEM_USER_TOKEN). All queries are guarded so an
    unmigrated DB degrades instead of erroring (the read path never migrates)."""
    pid = MAIN_PROFILE_BY_PLATFORM.get(platform or "")
    out: dict[str, Optional[int]] = {"views": None, "interactions": None,
                                     "reach": None, "engaged": None}
    if not pid or not _profile_metrics_present(conn):
        return out
    try:
        r = conn.execute(
            "SELECT SUM(impressions) AS vs, SUM(engagements) AS eng FROM profile_metrics "
            "WHERE profile_id = ? AND source_system = 'sprout' AND captured_at BETWEEN ? AND ?",
            (pid, start, end),
        ).fetchone()
        out["views"] = int(r["vs"]) if r and r["vs"] is not None else None
        out["interactions"] = int(r["eng"]) if r and r["eng"] is not None else None
    except sqlite3.Error:
        pass  # pre-migration profile_metrics (no impressions column) -> honest blanks
    if _weekly_insights_present(conn):
        try:
            w = conn.execute(
                "SELECT reach, accounts_engaged, total_interactions FROM profile_weekly_insights "
                "WHERE profile_id = ? AND week_start = ?", (pid, start),
            ).fetchone()
            if w:
                out["reach"] = w["reach"]
                out["engaged"] = w["accounts_engaged"]
                if w["total_interactions"] is not None:   # Graph-verified figure wins
                    out["interactions"] = w["total_interactions"]
        except sqlite3.Error:
            pass  # pre-migration weekly table (no total_interactions column) -> Sprout sum stands
    return out


def _followers(conn, platform: Optional[str], week_end: str, prior_end: str) -> Optional[dict]:
    """Slide-1 total followers + slide-8 WoW Followers % for ONE deck platform, via the daily
    followers_count snapshot diff: pct = (followers[week_end] - followers[prior_end]) / prior.
    Universal — works on YouTube too, where net_follower_growth is null but followers_count isn't.
    Returns {current, prior, delta, pct, source} or None when there's no usable data.

    DEGRADE-SAFE BY DESIGN — returns None (never raises) when profile_metrics is ABSENT
    (pre-ingest / pre-migration DB) or EMPTY for this profile, so /api/deck renders fine and the
    manual ?followers= / ?wow_followers= overrides keep working. All-Platforms (platform=None)
    returns None for now: the cross-platform aggregation is deferred pending the keep/restrict call."""
    if not platform:
        return None
    pid = MAIN_PROFILE_BY_PLATFORM.get(platform)
    if not pid:
        return None
    cur = _followers_count_at(conn, pid, week_end)
    if cur is None:
        return None
    prev = _followers_count_at(conn, pid, prior_end)
    pct = (round(100.0 * (cur - prev) / prev, 2) + 0.0) if prev else None   # + 0.0: never -0.0
    return {"current": cur, "prior": prev,
            "delta": (cur - prev) if prev is not None else None,
            "pct": pct, "source": "sprout_profiles"}


# --------------------------------------------------------------------------- #
# 10-Week Average (slide 9): rolling per-week table + This-Week-vs-average comparison.
# --------------------------------------------------------------------------- #
def _trend_metric_keys(avail: dict, has_followers: bool, has_engaged: bool = False) -> list[str]:
    """The metric columns to show, in display order, honest per platform/data: followers only
    when the profile has snapshots, reach only where the platform reports it (YouTube has
    none), engaged only when the Graph weekly snapshot carries it, the rest always. Since the
    W27 numbers-QA basis switch the values are ACCOUNT-level (weekly sums of the daily profile
    pull + the Graph weekly uniques) — the team's basis, matching their manual table."""
    keys: list[str] = []
    if has_followers:
        keys.append("followers")
    if avail.get("reach"):
        keys.append("reach")
    keys.append("views")
    if has_engaged:
        keys.append("engaged")
    if avail.get("interactions"):
        keys.append("interactions")
    keys.append("posts")
    return keys


TREND_METRIC_LABELS = {"followers": "Followers", "reach": "Accounts Reached",
                       "views": "Views", "engaged": "Accounts Engaged",
                       "interactions": "Interactions", "posts": "Posts"}


def compute_trends(conn, api, platform: str, week: Optional[str] = None,
                   weeks: int = TREND_WEEKS) -> dict[str, Any]:
    """The 10-Week-Average slide's data: a per-week rolling table over the `weeks` complete weeks
    BEFORE the selected week (the trailing baseline), plus the This-Week-vs-10-week-average
    comparison (the 'Difference' the manual sheet got wrong).

    BASIS (the W27 numbers-QA item-9 switch): the performance rows are ACCOUNT-level — the
    team's basis, matching their manual table: views/interactions are weekly SUMS of the daily
    profile pull (_account_week; views reproduced the manual to 0.001%), reach/engaged are the
    weekly-unique Graph snapshot (digit-exact vs the manual). posts stays the per-post count
    and followers the snapshot diff. HONESTY:
      * followers degrade PER-LINE before FOLLOWERS_HISTORY_START — None in that week's row (never a
        fabricated 0), and the average is taken over only the weeks that carry a snapshot;
      * every account figure is None (a blank) where its source is absent — pre-ingest weeks,
        platforms without the daily columns, or a DB without the Graph weekly snapshot;
      * the metric COLUMNS omit what a platform doesn't report (YouTube has no reach) and the
        engaged column shows only when the Graph snapshot carries it;
      * the Difference is computed in Python (current - average) so a spreadsheet #VALUE! can't recur;
      * `average` is the trailing `weeks` weeks STRICTLY BEFORE the selected week and never
        includes it — that exclusion is the only reason the This-Week-vs-average comparison
        means anything. The rolling table now draws the selected week as its own row, so both
        renderers label the footer/column "Prior 10-Wk Avg" rather than "10-Wk Avg";
      * `week_is_partial` says the selected week is still in flight (or not yet fully synced) —
        generation is not schedule-locked to post-close, so the table SUPPRESSES the selected
        week's row entirely in that case; a row present always means final numbers;
      * each rolling row carries wow_pct (its week-over-week Δ% per performance metric, seeded by
        one extra undisplayed trailing week) for the hand-built table's green/red Δ treatment —
        None whenever either side of the Δ is a data gap.
    Read-only; derived at request, no schema."""
    # Resolve the selected week the same way _assemble does (default = latest COMPLETE week).
    today = deck_today()
    maxd = conn.execute(
        "SELECT MAX(substr(published_at,1,10)) FROM posts WHERE published_at IS NOT NULL"
    ).fetchone()[0]
    real_max = date.fromisoformat(maxd) if maxd else today
    data_through = min(real_max, today)
    current_week_start = _week_start(today)
    selectable = _recent_weeks(today, WEEKS_BACK)


    default_week = resolve_default_week(selectable, current_week_start, data_through)
    sel_week = week if (week in selectable) else default_week
    # Is the selected week still in flight? Generation is NOT schedule-locked to post-close:
    # the in-progress week stays selectable (see _assemble) and nothing gates generate on this
    # flag, so a human can generate mid-week. The rolling table draws the selected week as its
    # own row, and a part-week row sitting beside ten settled weeks reads as a real decline
    # however it is captioned — so the renderer SUPPRESSES that row when this is true. Same rule
    # as _assemble's week_is_partial (identical `today`/data_through derivation) so the two
    # cannot disagree about whether the week has closed.
    sel_end_d = date.fromisoformat(_week_bounds(sel_week)[1])
    week_is_partial = sel_end_d >= current_week_start or sel_end_d > data_through

    # The N complete weeks strictly BEFORE the selected week, oldest -> newest — plus ONE
    # extra trailing week (computed, never displayed) that anchors the oldest displayed
    # row's week-over-week Δ, like the hand-built table's colored Δ rows.
    prev_weeks: list[str] = []
    w = sel_week
    while len(prev_weeks) < weeks + 1:
        w = _prev_week_label(w)
        prev_weeks.append(w)
    prev_weeks.reverse()

    pid = MAIN_PROFILE_BY_PLATFORM.get(platform)
    avail = _available_metrics(conn, api, platform)

    def _row(wk: str, is_current: bool) -> dict:
        s, e = _week_bounds(wk)
        tot = _window_totals(conn, api, platform, s, e)   # per-post: the posts count only
        acct = _account_week(conn, platform, s, e)        # account basis (None = honest blank)
        fol = _followers_count_at(conn, pid, e) if pid else None
        # A PERFORMANCE metric of 0 means "no data", not a real zero (an account with posts
        # always views/engages someone) — surface 0 as None so it is OMITTED from the average
        # + the Difference. `posts` is the one metric where 0 is a true value.
        def perf(v: Optional[int]) -> Optional[int]:
            return v if v else None
        return {"week": wk, "range": fmt_short_range_safe(s, e), "week_start": s, "week_end": e,
                "is_current": is_current,
                "followers": fol, "reach": perf(acct["reach"]), "views": perf(acct["views"]),
                "engaged": perf(acct["engaged"]), "interactions": perf(acct["interactions"]),
                "posts": tot["counts"]["posts"]}

    all_rows = [_row(wk, False) for wk in prev_weeks]
    anchor, rows = all_rows[0], all_rows[1:]   # anchor only seeds the oldest row's Δ; never shown
    current = _row(sel_week, True)

    # Per-row week-over-week Δ% (the hand-built table's colored Δ cells), PERFORMANCE metrics
    # only — posts is a plain count and carries no Δ row in the hand-built table. HONEST: a Δ
    # exists only between two REAL values (either side None -> None, rendered as a neutral
    # blank — never a fabricated 0% or a ±100% cliff). Followers keep 2-decimal precision
    # (their weekly moves are small, e.g. 0.21%); the rest use the deck's usual 1 decimal.
    wow_keys = ("followers", "reach", "views", "engaged", "interactions")
    for prev, r in zip([anchor, *rows], rows):
        # + 0.0 normalizes IEEE -0.0 (a decline smaller than the rounding step) to plain 0.0 —
        # otherwise a down week would carry a positive-signed zero into the JSON + renderer.
        r["wow_pct"] = {
            k: (round(100.0 * (r[k] - prev[k]) / prev[k], 2 if k == "followers" else 1) + 0.0
                if (r.get(k) is not None and prev.get(k)) else None)
            for k in wow_keys
        }
        # Net Followers +/- (the manual table's "followers gained" row): the absolute weekly
        # net from the same snapshot-diff chain. HONEST: None (a blank, never a fabricated 0)
        # when either anchor lacks a snapshot — e.g. weeks before the Sprout history starts.
        r["followers_net"] = ((r["followers"] - prev["followers"])
                              if (r.get("followers") is not None and prev.get("followers") is not None)
                              else None)

    has_followers = any(r["followers"] is not None for r in rows) or current["followers"] is not None
    has_engaged = any(r["engaged"] is not None for r in rows) or current["engaged"] is not None
    keys = _trend_metric_keys(avail, has_followers, has_engaged)

    # Average over the previous weeks. Followers: over only the weeks that carry a snapshot (degrade,
    # never average in a 0). Others: plain mean over the window.
    def _avg(key: str) -> Optional[float]:
        vals = [r[key] for r in rows if r.get(key) is not None]
        return (sum(vals) / len(vals)) if vals else None
    average = {k: _avg(k) for k in keys}
    # Net-followers average over only the weeks that carry a net (same degrade as followers).
    # Deliberately NOT in metric_keys, so the comparison block is untouched — the table
    # renderer alone picks it up as a column beside Followers.
    average["followers_net"] = _avg("followers_net")

    # Comparison: This Week vs the 10-week average, with the CLEAN difference + pct.
    comparison: dict[str, dict] = {}
    for k in keys:
        cur, avg = current.get(k), average.get(k)
        if cur is None or avg is None:
            comparison[k] = {"current": cur, "average": avg, "delta": None, "pct": None}
        else:
            delta = cur - avg
            pct = (round(100.0 * delta / avg, 1) + 0.0) if avg else None   # + 0.0: never -0.0
            comparison[k] = {"current": cur, "average": round(avg, 1) if isinstance(avg, float) else avg,
                             "delta": round(delta, 1) if isinstance(delta, float) else delta, "pct": pct}

    notes: list[str] = []
    fol_missing = [r["week"] for r in rows if "followers" in keys and r["followers"] is None]
    if fol_missing:
        notes.append(f"Followers degrade per-line for {len(fol_missing)} week(s) before the Sprout "
                     f"profiles history starts ({FOLLOWERS_HISTORY_START}): {', '.join(fol_missing)} "
                     "show no followers and are excluded from the 10-week followers average (never a "
                     "fabricated 0).")
    if not has_followers:
        notes.append("Followers omitted: no profile_metrics snapshots cover this window (run the "
                     "Sprout profiles ingest to populate them).")
    # Per-metric data-gap honesty: a shown performance metric missing in some weeks (sparse FB
    # reach, or pre-ingest weeks) is named so the "—" cells + any "—" Difference read as a data gap.
    for k in ("reach", "views", "engaged", "interactions"):
        if k not in keys:
            continue
        miss = [r["week"] for r in rows if r.get(k) is None]
        if current.get(k) is None:
            miss.append(current["week"] + " (this week)")
        if miss:
            notes.append(f"{TREND_METRIC_LABELS[k]} unavailable for {len(miss)} week(s) "
                         f"({', '.join(miss)}) — no account-level {k} data there (a pre-ingest "
                         "week, or reach/engaged without the Graph weekly snapshot); omitted "
                         "from the average + Difference (never a fabricated 0).")

    return {
        "platform": platform,
        "platform_label": PLATFORM_LABEL.get(platform, platform),
        "current_week": sel_week,
        "current_week_range": fmt_short_range_safe(*_week_bounds(sel_week)),
        "weeks_window": weeks,
        "metric_keys": keys,
        "metric_labels": {k: TREND_METRIC_LABELS[k] for k in keys},
        "rows": rows,
        "current": current,
        "week_is_partial": week_is_partial,
        "average": average,
        "comparison": comparison,
        "followers_history_start": FOLLOWERS_HISTORY_START,
        "notes": notes,
    }


def fmt_short_range_safe(start: str, end: str) -> str:
    """'2026-06-15','2026-06-21' -> '6/15-6/21' (a tiny local twin of deck_generate.fmt_short_range,
    kept here so compute_trends has no import-time dependency on the generator module)."""
    try:
        s, e = date.fromisoformat(start), date.fromisoformat(end)
        return f"{s.month}/{s.day}-{e.month}/{e.day}"
    except (ValueError, TypeError):
        return ""


def _available_metrics(conn, api, platform) -> dict:
    """Per-platform descriptor so the template OMITS (not zeroes) metrics a platform doesn't
    report. Data-driven over the platform's all-time main-handle, metric-bearing posts: a
    metric is 'available' when any post carries it > 0. effective_views_share flags
    static-heavy platforms (LinkedIn) whose 'views' are really impressions."""
    main_clause, main_params = api._main_handle_clause()
    where = ["lm.post_id IS NOT NULL", main_clause]
    params: list[Any] = [*main_params]
    if platform:
        where.append("p.platform = ?")
        params.append(platform)
    r = conn.execute(
        f"""
        {api.LATEST_METRICS_CTE}
        SELECT COUNT(*)                                              AS n,
               SUM(CASE WHEN COALESCE(lm.views,0) > 0 THEN 1 ELSE 0 END)       AS has_views,
               SUM(CASE WHEN COALESCE(lm.impressions,0) > 0 THEN 1 ELSE 0 END) AS has_impr,
               SUM(CASE WHEN COALESCE(lm.reach,0) > 0 THEN 1 ELSE 0 END)       AS has_reach,
               SUM(CASE WHEN COALESCE(lm.engagements,0) > 0 THEN 1 ELSE 0 END) AS has_eng,
               SUM(CASE WHEN {api.VIEWS_FLAG_SQL} THEN 1 ELSE 0 END)           AS eff_views
        FROM posts p JOIN lm ON lm.post_id = p.post_id
        WHERE {' AND '.join(where)}
        """,
        params,
    ).fetchone()
    n = r["n"] or 0
    eff_share = round((r["eff_views"] or 0) / n, 3) if n else None
    return {
        "views": (r["has_views"] or 0) > 0,
        "impressions": (r["has_impr"] or 0) > 0,
        "reach": (r["has_reach"] or 0) > 0,
        "interactions": (r["has_eng"] or 0) > 0,
        "counts": {"posts": n, "with_views": r["has_views"] or 0,
                   "with_impressions": r["has_impr"] or 0, "with_reach": r["has_reach"] or 0,
                   "with_interactions": r["has_eng"] or 0},
        "effective_views_share": eff_share,
    }

"""Bucketed candidate inventory for the TEXT (title-hook) orphan matcher.

For each matchable orphan (main-pipeline clickup content, status complete/ready
to post, no linked post, platform instagram|facebook via COALESCE(dropdown,
title tag)), this yields the Sprout posts on Founder's MAIN properties in the same
platform + format + month bucket.

Main-property filters are the established ones (posts.handle_type cannot be
used — ingest/sprout.py writes 'alt' on every Sprout row): the IG handle string
from ingest.candidates.MAIN_HANDLES and the FB page id from
ingest.fb_candidates.FB_MAIN_PAGE_ID.

Windowing: date_done [-1, +14] days when the orphan has date_done (the
v_orphan_candidates convention), else the title_month [-1 day, month-end +14].
Format bucket maps title_format (fallback: asset_type) onto Sprout post_format;
an unknown/missing format widens to every non-story format on the platform.

Candidates whose permalink is already carried by a clickup-linked posts row are
excluded — a post that already belongs to a ticket must never be proposed for a
second one. Captions come from the Sprout companion content row (sprout.py
stores the post text as content.title).

Read-only helpers; nothing here writes.
"""
from __future__ import annotations

import calendar
import datetime as dt
import sys
from pathlib import Path
from typing import Optional

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from ingest.predicates import (eff_platform_sql, matchable_platform_sql,  # the ONE definitions
                               unlinked_sql)
from ingest.candidates import MAIN_HANDLES          # noqa: E402
from ingest.fb_candidates import FB_MAIN_PAGE_ID    # noqa: E402
from matcher.text_match import TextCandidate        # noqa: E402
from web import vocab

# The matchable-orphan predicate for the text matcher. Event pipeline and
# standby/in-progress tickets are OUT OF SCOPE by decision (a not-yet-posted
# ticket has no live post to match).
# Ticket platform labels that name a DESTINATION we can search.
DESTINATION_LABELS = ("instagram", "facebook")

# Labels that describe the CONTENT TYPE, not where it was published. A `[POD]`
# ticket is a podcast CLIP posted to the same core social handles as everything
# else — `platform='podcast'` says what the footage is, not where it went. The
# old predicate treated every label as a destination and therefore dropped these
# tickets before scoring: they were never selected as orphans at all, so they
# never abstained, they were never CONSIDERED.
#
# Measured 2026-08-21 against the 938 addressable tickets: 208 were excluded this
# way, 162 of them podcast. That is 22% of the backlog invisible to the matcher.
#
# These get searched across DESTINATION_LABELS instead of one inferred platform.
# NULL is included deliberately — 266 tickets carry no platform field, and 252 of
# those are only rescued by the title parser (api /diag/unlinked:
# platform_resolved_by_title_only). An unknown destination is a reason to search
# BOTH, not a reason to skip.
CONTENT_TYPE_LABELS = ("podcast", "article", "substack", "")

# NOT admitted yet, on purpose: youtube / tiktok / linkedin / "international fv".
# Those name real destinations, but `candidates_for` has main-property gating for
# Instagram (handle list) and Facebook (page id) ONLY — there is no handle branch
# for the others, and "international fv" posts live on alt-tier handles that the
# main-handle gate excludes by design. Admitting them here would produce
# guaranteed abstains, which reads as "the matcher tried and failed" rather than
# "the matcher has no gate for this platform". They need their own branch.
def matchable_orphan_where(statuses=vocab.SCOPE_ASSET_EXPECTED) -> str:
    """The orphan predicate, with the ticket-status population STATED.

    `statuses` was a literal `('complete','ready to post')` baked into this
    string, which meant no caller could tell whether `ready to post` was a
    deliberate inclusion or an inherited default — and no caller could opt out.
    That matters now: the live-link suggestion pilot is `complete`-only
    (vocab.SCOPE_PILOT) because affirming a `ready to post` ticket flips its
    STATUS and moves an editor's throughput numbers, so a false positive there
    corrupts the figures the pilot exists to make trustworthy.

    The DEFAULT is unchanged (vocab.SCOPE_ASSET_EXPECTED == the old literal), so
    the nightly text cascade that produced the existing 545 human accepts keeps
    exactly the population it has always had. Narrowing is opt-in, per caller.

    The status comparison now goes through vocab.status_sql, so it tolerates the
    stored spellings history left behind ('Complete', 'completed') instead of the
    old bare LOWER() — which agreed with the matcher but not with web/api.py's
    case-sensitive `= 'complete'`.
    """
    return (
        "origin = 'clickup' AND pipeline = 'main' "
        "AND " + vocab.status_sql("clickup_status", statuses) + " "
        "AND " + unlinked_sql("content") + " "
        # ONE expression for "can the matcher act on this ticket's platform",
        # shared with the projection below (ingest.predicates). It prefers the
        # first VALID label rather than blindly preferring `platform` (which held
        # 'international fv' and excluded 9 tickets outright), and it still
        # admits the NO-PLATFORM case — unknown is not wrong, and the matcher
        # works from title text alone.
        "AND " + matchable_platform_sql()
    )


# Back-compat: the default-scope predicate, unchanged in meaning. Existing
# readers (scripts/run_title_orphans.py, tests) keep working.
MATCHABLE_ORPHAN_WHERE = matchable_orphan_where()


def destinations_for(eff_platform: Optional[str]) -> tuple:
    """Which platforms to search for this ticket's live post.

    A destination label searches itself. A content-type label (or no label at
    all) searches every destination we can gate correctly — because we do not
    know where it went, and guessing one platform is how 162 podcast tickets
    ended up gated against the Facebook main page id by falling through an
    `if platform == 'instagram' else facebook` branch.
    """
    p = (eff_platform or "").strip().lower()
    if p in DESTINATION_LABELS:
        return (p,)
    return DESTINATION_LABELS

# title_format / asset_type -> Sprout post_format bucket, per platform.
_IG_FORMATS = {"reel": ("INSTAGRAM_REEL",), "carousel": ("INSTAGRAM_MEDIA",),
               "bsu": ("INSTAGRAM_MEDIA",), "text": ()}
_FB_FORMATS = {"reel": ("FACEBOOK_REEL",), "carousel": ("FACEBOOK_POST",),
               "bsu": ("FACEBOOK_POST",), "text": ("FACEBOOK_POST",)}
_IG_ALL = ("INSTAGRAM_REEL", "INSTAGRAM_MEDIA")
_FB_ALL = ("FACEBOOK_REEL", "FACEBOOK_POST")
_ASSET_FALLBACK = {"video": "reel", "carousel": "carousel", "static": "bsu"}


def format_bucket(platform: str, title_format: Optional[str],
                  asset_type: Optional[str]) -> tuple:
    """Sprout post_format tuple for the orphan's format; widened when unknown."""
    fmt = title_format or _ASSET_FALLBACK.get((asset_type or "").lower())
    table = _IG_FORMATS if platform == "instagram" else _FB_FORMATS
    if fmt in table:
        bucket = table[fmt]
        if bucket:  # 'text' on IG maps to nothing -> widen
            return bucket
    return _IG_ALL if platform == "instagram" else _FB_ALL


# The candidate window, in days either side of the ticket's date.
#
# NOT a scoring weight — a HARD FILTER applied before anything is scored. It
# decides which posts a ticket is even compared against, so it is the only knob
# that can cost recall outright.
#
# MEASURED, on 738 already-linked pairs (/api/diag/ticket-post-lag, 2026-08-24):
#
#     median lag ...................... 21.6 hours
#     p75 ............................. 2.7 days
#     p90 ............................. 6.6 days
#     max ............................. 97 days
#     post published AFTER close ...... 95.7%
#
# BACKWARD is small on purpose: only 4.3% of posts precede their ticket's close,
# and those are the "posted, then updated the ticket late" cases.
#
# FORWARD carries the mass. `complete` marks an EDITOR'S APPROVAL, not
# publication — the post follows on a schedule, typically the next day.
#
# One caveat that argues for generosity: the lag above is measured on ALREADY
# LINKED pairs, i.e. the tickets someone got around to. The population we are
# trying to match is the one nobody linked, and a plausible reason a ticket was
# forgotten is that its post came unusually late. The true unlinked lag is
# probably shifted RIGHT of the measurement, so the forward side is sized past
# what the linked sample alone would justify.
WINDOW_BACK_DAYS = 3
WINDOW_FWD_DAYS = 21


def candidate_window(date_done: Optional[str],
                     title_month: Optional[str],
                     back_days: int = WINDOW_BACK_DAYS,
                     fwd_days: int = WINDOW_FWD_DAYS) -> Optional[tuple]:
    """(start, end) ISO dates around the ticket's date. None when it has neither.

    `back_days`/`fwd_days` are parameters rather than constants so the window can
    be A/B'd against real data without a code change — see
    /api/diag/suggest-preview, which scores every ticket at two widths and
    reports how many change their TOP match. A window that changes nobody's
    winner is free recall; one that does was carrying precision.
    """
    if date_done:
        d = dt.date.fromisoformat(date_done[:10])
        return ((d - dt.timedelta(days=back_days)).isoformat(),
                (d + dt.timedelta(days=fwd_days)).isoformat())
    if title_month:
        y, m = int(title_month[:4]), int(title_month[5:7])
        first = dt.date(y, m, 1)
        last = dt.date(y, m, calendar.monthrange(y, m)[1])
        return ((first - dt.timedelta(days=back_days)).isoformat(),
                (last + dt.timedelta(days=fwd_days)).isoformat())
    return None


# THE ONE TICKET PROJECTION. Every consumer of a ticket row — the production
# matcher AND the backtest that grades it — reads exactly these columns.
#
# 🔴 WHY IT IS A CONSTANT. It used to live inside matchable_orphans() while the
# backtest wrote its own `SELECT content.*`. Those are not the same row:
# `eff_platform` is an ALIAS computed here, not a column, so the backtest's rows
# silently lacked it, platform scoping silently did not apply, and an 883-pair
# run measured the OLD behaviour and reported it as the new one (2026-10-03).
#
# A grader that reads a different row from the thing it grades is not a
# measurement. One projection, one place; add a column once and both get it.
TICKET_PROJECTION = """content_id, title, title_hook, clickup_status,
                   """ + eff_platform_sql() + """ AS eff_platform,
                   title_format, asset_type, date_done, title_month,
                   -- went_live_at is ms_to_iso(ClickUp date_done) — a FULL
                   -- timestamp (ingest/clickup.py:822). `date_done` is that same
                   -- value truncated to a day for windowing. Both are selected:
                   -- the date does the candidate WINDOW, the timestamp is the
                   -- only proximity evidence a ticket can offer.
                   went_live_at, drive_duration_secs,
                   -- The ticket half of the hashtag signal (ingest/clickup.py
                   -- clickup_tags). Selected here because from_ticket reads its
                   -- row directly; omit it and the tag channel stays dead on the
                   -- ticket side no matter how rich the post side gets.
                   clickup_tags,
                   -- The ticket's Drive asset: its poster frame is the ticket's
                   -- VISUAL evidence, hashed by A.I.R. (matcher/ticket_adapter §5).
                   -- Three places a FILE id can live (measured 2026-09-24 over 1,040
                   -- unlinked tickets): primary_asset_file_id (57), source_drive_file_id
                   -- (3), a /file/d/ url (3); 166 urls are FOLDER links, which have no
                   -- thumbnail of their own.
                   source_drive_url, primary_asset_file_id, source_drive_file_id,
                   clickup_task_id, clickup_url
"""


def _ticket_rows(conn, where: str) -> list:
    """Ticket rows under `where`, in the ONE projection. The only row-builder."""
    return conn.execute(
        f"SELECT {TICKET_PROJECTION} FROM content WHERE {where} ORDER BY content_id"
    ).fetchall()


def matchable_orphans(conn, statuses=vocab.SCOPE_ASSET_EXPECTED) -> list:
    """The text-matchable orphan rows, with effective platform + parsed fields.

    `statuses` names the ticket population. Default = the cascade's historical
    scope; pass `vocab.SCOPE_PILOT` for the complete-only suggestion pilot.
    """
    return _ticket_rows(conn, matchable_orphan_where(statuses))


def confirmed_pairs_where(statuses=vocab.SCOPE_ASSET_EXPECTED) -> str:
    """The EXACT INVERSE of matchable_orphan_where: tickets a human resolved.

    Derived from the orphan predicate by flipping its one clause, never restated.
    The backtest grades the matcher against these, so any drift between "the
    population we score" and "the population we grade on" would silently corrupt
    every accuracy number the system reports.
    """
    where = matchable_orphan_where(statuses)
    flipped = where.replace(
        "AND " + unlinked_sql("content") + " ",
        "AND EXISTS (SELECT 1 FROM posts p WHERE p.content_id = content.content_id "
        "            AND p.source = 'clickup' AND p.permalink IS NOT NULL) ")
    if flipped == where:          # the clause moved: fail loudly, never silently
        raise RuntimeError(
            "confirmed_pairs_where could not invert matchable_orphan_where — the "
            "orphan clause changed shape. Fix the flip rather than letting the "
            "backtest grade a different population from the one production scores.")
    return flipped


def confirmed_pairs(conn, statuses=vocab.SCOPE_ASSET_EXPECTED, limit=None) -> list:
    """Tickets a human already linked, in the SAME projection as matchable_orphans,
    plus the permalink they chose. The backtest's ground truth."""
    where = confirmed_pairs_where(statuses)
    sql = (f"SELECT {TICKET_PROJECTION}, ("
           "  SELECT p.permalink FROM posts p WHERE p.content_id = content.content_id "
           "   AND p.source = 'clickup' AND p.permalink IS NOT NULL LIMIT 1"
           ") AS truth_permalink "
           f"FROM content WHERE {where} ORDER BY content_id")
    if limit:
        sql += f" LIMIT {int(limit)}"
    return conn.execute(sql).fetchall()


def linked_permalinks(conn) -> set:
    """Identity keys of posts already carried by a ticket-linked posts row —
    post_key-normalized (plus the raw string for keyless URLs). ClickUp Live
    Links and Sprout permalinks systematically differ in URL FORM (`?hl=en`
    suffixes, m.facebook story_fbid vs /reel/ forms), which is exactly what
    web.api.post_key exists to bridge; raw equality missed ~52% of linked IG
    posts (adversarial-review finding). Computed ONCE per run and applied in
    candidates_for — a per-candidate NOT EXISTS made the full pass quadratic."""
    from web.api import post_key  # noqa: PLC0415 — single source of truth for the key

    linked: set = set()
    for (pl,) in conn.execute(
            "SELECT DISTINCT permalink FROM posts "
            "WHERE source = 'clickup' AND permalink IS NOT NULL"):
        linked.add(pl)
        k = post_key(pl)
        if k:
            linked.add(k)
    return linked


# The post sources a candidate may come from. Sprout has always been one; A.I.R.
# joins it now that ingest/air_posts.py lands rows (PR #91 wired it into SOURCES).
# Both are metric-source-scoped by uq_posts_post_key_metric_src, so one real post
# cannot appear twice across them.
CANDIDATE_SOURCES = ("sprout", "air")


def _platform_gate(platform: str) -> tuple:
    """Main-property predicate + args for ONE destination platform.

    TWO GATES, BECAUSE THE TWO SOURCES CARRY DIFFERENT EVIDENCE.

    SPROUT rows are gated exactly as before, and deliberately unchanged:
    Instagram on the handle string (ingest/candidates.MAIN_HANDLES — measured
    correct for Sprout, whose IG flagship is spelled `Founder Pr-I-Me`), and
    Facebook on the PAGE ID, because several FB pages share the "Founder Prime"
    handle and only the id is unambiguous (ingest/air_meta.py's docstring and
    ingest/fb_candidates.FB_MAIN_PAGE_ID both say so).

    A.I.R. rows are gated on `handle_type = 'main'` instead, and that is STRICTER
    evidence rather than looser. ingest/air_posts.py resolves the tier from
    A.I.R.'s brand ID — 8170 FounderHQ(TM) and 8167 FV Experience are 'main',
    everything else in the portfolio is 'alt' — after already declining every
    row outside the FounderHQ portfolio. A brand id cannot be spelled two ways.

    WHY THE SPROUT GATE COULD NOT SIMPLY BE REUSED. It would have matched
    NOTHING. A.I.R.'s IG flagship handle is `founderhq` (4,578 posts in the
    2025-01-01 preview); MAIN_HANDLES holds the single string `founder
    pr-i-me`. And A.I.R.'s FB post ids arrive in TWO id spaces — ~45%
    `{page}_{post}`, ~55% bare reel/video ids — so the substr(page-id) form
    rejects the bare-id majority outright. Widening the handle LIST instead
    would have loosened the Facebook gate for Sprout too, admitting the
    same-name pages FB_MAIN_PAGE_ID exists to keep out.

    `handle_type` is meaningless for Sprout rows and is not consulted for them:
    ingest/sprout.py:439 writes 'alt' unconditionally for every row it inserts.
    """
    air_gate = "(sp.source = 'air' AND sp.handle_type = 'main')"
    if platform == "instagram":
        sprout_gate = (f"(sp.source = 'sprout' AND LOWER(sp.handle) IN "
                       f"({','.join('?' * len(MAIN_HANDLES))}))")
        return (f"({sprout_gate} OR {air_gate})", [h.lower() for h in MAIN_HANDLES])
    # Exact page-id equality, the v_fb_orphan_candidates form. NOT LIKE
    # '<id>_%': SQLite's `_` is a single-char wildcard, so a future page id that
    # prefix-collides with the main page would silently pass.
    sprout_gate = ("(sp.source = 'sprout' AND instr(sp.native_post_id, '_') > 0 AND "
                   "substr(sp.native_post_id, 1, instr(sp.native_post_id, '_') - 1) = ?)")
    return (f"({sprout_gate} OR {air_gate})", [FB_MAIN_PAGE_ID])


def candidates_for(conn, orphan, linked: Optional[set] = None,
                   back_days: int = WINDOW_BACK_DAYS,
                   fwd_days: int = WINDOW_FWD_DAYS) -> list:
    """TextCandidate list for one orphan row (destination + format + month
    bucket, main properties only, already-ticket-linked posts excluded via
    `linked` — pass linked_permalinks(conn) when scanning many orphans).

    A ticket whose platform label is a CONTENT TYPE (`podcast`) or absent is
    searched across EVERY destination — see destinations_for(). Candidates are
    unioned and de-duplicated by post_id; the scorer ranks them afterwards, so a
    wider search costs nothing in precision (the caption still has to match).
    """
    window = candidate_window(orphan["date_done"], orphan["title_month"],
                              back_days, fwd_days)
    if window is None:
        return []
    if linked is None:
        linked = linked_permalinks(conn)

    from web.api import post_key  # noqa: PLC0415 — same key as linked_permalinks

    out: list = []
    seen: set = set()
    for platform in destinations_for(orphan["eff_platform"]):
        # Per-DESTINATION: a ticket marked `bsu` means INSTAGRAM_MEDIA on
        # Instagram and FACEBOOK_POST on Facebook, so the bucket cannot be
        # computed once outside this loop.
        formats = format_bucket(platform, orphan["title_format"], orphan["asset_type"])
        main_pred, main_args = _platform_gate(platform)
        sql = f"""
            SELECT sp.post_id, sp.permalink, sp.native_post_id, sp.published_at,
                   sp.post_format, sp.source, sp.duration_secs, c.title AS caption,
                   sp.hashtags, sp.mentions, sp.tags, sp.caption_description,
                   sp.platform
            FROM posts sp
            LEFT JOIN content c ON c.content_id = sp.content_id
            WHERE sp.source IN ({','.join('?' * len(CANDIDATE_SOURCES))})
              AND sp.platform = ? AND {main_pred}
              AND sp.post_format IN ({','.join('?' * len(formats))})
              AND substr(sp.published_at, 1, 10) BETWEEN ? AND ?
              AND sp.permalink IS NOT NULL
              -- A.I.R. FOUND THIS PERMALINK DEAD. Excluded here rather than at
              -- ingest, so a post that dies AFTER we stored it also disappears
              -- from the queue on the next pass. COALESCE, because NULL means
              -- "never checked" and that is not a reason to withhold a
              -- candidate -- only an observed death is. This mirrors A.I.R.'s
              -- own fetch (link_posts / crosspost sweep), and it matters more
              -- here than there: our accept path WRITES the permalink into a
              -- ClickUp Live Link field.
              AND COALESCE(sp.url_dead, 0) = 0
            ORDER BY sp.published_at
        """
        for r in conn.execute(sql, [*CANDIDATE_SOURCES, platform, *main_args,
                                    *formats, *window]):
            if r["post_id"] in seen:
                continue
            if r["permalink"] in linked:
                continue
            if (post_key(r["permalink"]) or r["permalink"]) in linked:
                continue
            seen.add(r["post_id"])
            out.append(TextCandidate(post_id=r["post_id"], permalink=r["permalink"],
                                     native_post_id=r["native_post_id"],
                                     published_at=r["published_at"],
                                     post_format=r["post_format"], caption=r["caption"],
                                     source=r["source"], duration_secs=r["duration_secs"],
                                     hashtags=r["hashtags"], mentions=r["mentions"],
                                     tags=r["tags"],
                                     caption_description=r["caption_description"],
                                     platform=r["platform"]))
    return out

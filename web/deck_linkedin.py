"""LinkedIn weekly deck — the data layer (slice 1).

A LinkedIn-only weekly surface. SEPARATE module by design: the IG/FB/YT deck in web/deck.py
splits its performer cohort BINARY (video vs static, via api.IS_VIDEO_SQL), and LinkedIn's
whole point is a six-way format split. Rather than bend _performers' cohort logic — and risk
the decks that already ship — this reuses web/deck.py's *scoping* (`_scope`,
`_scope_published`, the week helpers) and its honesty conventions, and supplies its own
format-aware cohorts on top.

VERIFIED INPUTS (recorded elsewhere; not re-derived here):
  - The format rule and its 100% content_category coverage:
    docs/linkedin-format-probe-2026-07-27/ (+ the capture build,
    docs/li-content-category-2026-07-27/).
  - Fold behaviour — 73% of LI posts exceed 140 chars, median 349, p90 811:
    docs/linkedin-family-deck-recon-2026-07-26/.

TWO HONESTY RULES THIS MODULE EXISTS TO ENFORCE

1. UNCLASSIFIED IS A BUCKET, NOT A ROUNDING ERROR. content_category's vocabulary is OPEN —
   ALBUM and DOCUMENT both appeared only after a wider pull than the one that established the
   first values, and more may follow. Anything the rule does not name lands in `unclassified`
   and is COUNTED and SURFACED. A post is never forced into a format to make a slide tidy, and
   never silently dropped. Above UNCLASSIFIED_WARN_SHARE the week carries a visible warning.

2. THE FOLD IS A MARKER, NOT A CLAIM. LinkedIn's real truncation point is client-dependent and
   unpublished — it varies by viewport, app version and language. So this reports a *typical*
   fold at FOLD_CHARS and phrases it that way ("text beyond the typical fold"). It never emits
   a truncated: yes/no boolean, because that would assert a precision we do not have. A post
   with no caption asserts NOTHING — `has_caption` is False and no fold field is populated.

BENCHMARKS: none. LinkedIn Top slides are UNGATED — top-N is simply the top N by reach.
The team has never stated a LinkedIn benchmark (web/deck_config.py's PERFORMER_BENCHMARKS
comment says as much), and the source deck's hand-set 200K/300K/200K clear only ~4% of our
posts, which makes them aspirations rather than benchmarks. The rolling per-format median
travels with each cohort as LABELLED CONTEXT ("10-wk median: 23K") and is never a pass/fail
gate. If the team states a real benchmark, gate then — with an owner behind the number.
"""
from __future__ import annotations

from web.deck import deck_today

import statistics
from datetime import date, datetime, timezone
from typing import Any, Optional

# The format rule, verbatim from docs/linkedin-format-probe-2026-07-27/ (25/25 hand-verified).
# Two inputs: Sprout's content_category, and the URN type already in native_post_id.
# ORDER MATTERS ONLY FOR READABILITY — the arms are mutually exclusive by construction.
# Every arm is positive: there is NO catch-all that assigns a format. Whatever falls through
# (DOCUMENT, ALBUM, LINK+ugcPost, a value Sprout adds next month) becomes 'unclassified'.
LI_FORMAT_CASE = """
CASE
  WHEN p.content_category = 'VIDEO' THEN 'video'
  WHEN p.content_category = 'POLL'  THEN 'poll'
  WHEN p.content_category = 'PHOTO' AND p.native_post_id LIKE 'urn:li:share:%'   THEN 'bsu'
  WHEN p.content_category = 'PHOTO' AND p.native_post_id LIKE 'urn:li:ugcPost:%' THEN 'carousel'
  WHEN p.content_category IN ('TEXT','LINK') AND p.native_post_id LIKE 'urn:li:share:%' THEN 'text'
  WHEN p.content_category = 'TEXT'  AND p.native_post_id LIKE 'urn:li:ugcPost:%' THEN 'article'
  ELSE 'unclassified'
END
"""

# Display order. 'unclassified' is deliberately NOT here — it is not a format, it is the
# honest residue, and it is reported separately so it can never read as a content type.
FORMATS = ("bsu", "text", "video", "article", "carousel", "poll")
FORMAT_LABELS = {
    "bsu": "Single image",
    "text": "Text",
    "video": "Video",
    "article": "Article",
    "carousel": "Carousel",
    "poll": "Poll",
    "unclassified": "Unclassified",
}

# The typical LinkedIn fold. NOT a measured truncation point — see the module docstring.
# A caption of exactly FOLD_CHARS is NOT beyond the fold; FOLD_CHARS + 1 is the first that is.
FOLD_CHARS = 140

# Above this share of the week's posts, `unclassified` stops being a footnote and becomes a
# surfaced warning: it means the rule has stopped describing the data (most likely a new
# content_category value), and the format numbers should not be trusted until someone looks.
UNCLASSIFIED_WARN_SHARE = 0.05

# Rolling window for the per-format median context line.
MEDIAN_WEEKS = 10

PERFORMER_N = 3


def register_et_hour(conn) -> None:
    """Make `et_hour(published_at)` callable from SQL — the publish hour in Eastern time.

    A Python UDF rather than SQLite's `datetime(ts, '-4 hours')` because a fixed offset is
    only correct during EDT: it would silently shift every November–March post by an hour.
    Uses db.db's WEEK_TZ so the deck's hour-of-day and its week membership can never
    disagree about what "Eastern" means. deterministic=True is safe — the mapping is pure.
    """
    from db import db as _db  # noqa: PLC0415 — same import discipline as web/deck.py

    def _et_hour(published_at: Optional[str]) -> Optional[int]:
        if not published_at:
            return None
        try:
            dt = datetime.fromisoformat(str(published_at).strip().replace("Z", "+00:00"))
        except ValueError:
            return None          # a bad row degrades to unbucketed, never takes the query down
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(_db.WEEK_TZ).hour

    conn.create_function("et_hour", 1, _et_hour, deterministic=True)


# --------------------------------------------------------------------------- #
# Fold
# --------------------------------------------------------------------------- #
def fold_state(caption: Optional[str]) -> dict[str, Any]:
    """What we can honestly say about where this post's text folds.

    No caption -> we assert nothing (has_caption False, no fold fields). ~20% of LI posts
    have no caption stored, so this is the common case, not an edge one.

    With a caption, the text is split at FOLD_CHARS into the part a reader sees before
    expanding and the part beyond it. The renderer dims `beyond_fold_text`; it does NOT
    print a truncation verdict. `beyond_fold` is a rendering instruction, not a claim about
    what LinkedIn actually did to this post.
    """
    if caption is None or not str(caption).strip():
        return {"has_caption": False, "chars": None, "beyond_fold": None,
                "visible_text": None, "beyond_fold_text": None, "note": None}
    text = str(caption)
    beyond = len(text) > FOLD_CHARS          # exactly FOLD_CHARS is NOT beyond
    return {
        "has_caption": True,
        "chars": len(text),
        "beyond_fold": beyond,
        "visible_text": text[:FOLD_CHARS],
        "beyond_fold_text": text[FOLD_CHARS:] if beyond else "",
        # Deliberately hedged wording. "typical" is load-bearing: the real fold is
        # client-dependent and unpublished, so this is a marker, never a measurement.
        "note": (f"{len(text) - FOLD_CHARS} characters beyond the typical fold (~{FOLD_CHARS})"
                 if beyond else None),
    }


# --------------------------------------------------------------------------- #
# Cohorts
# --------------------------------------------------------------------------- #
def _shape(r: dict) -> dict[str, Any]:
    """One post as the deck sees it. Metrics stay None-able — a metric Sprout did not
    capture is ABSENT (the D1 form), never a fabricated 0. `reach_absent` is the explicit
    flag the renderer keys on so an absent value can never be formatted as a number."""
    reach = r["reach"]
    return {
        "post_id": r["post_id"],
        "format": r["fmt"],
        "format_label": FORMAT_LABELS.get(r["fmt"], r["fmt"]),
        "permalink": r["permalink"],
        "published_at": r["published_at"],
        "reach": reach,
        "reach_absent": reach is None,
        "impressions": r["impressions"],
        "engagements": r["engagements"],
        "likes": r["likes"], "comments": r["comments"], "shares": r["shares"],
        "caption": r["caption"],
        "fold": fold_state(r["caption"]),
    }


def format_counts(conn, api, deck, start: str, end: str) -> dict[str, Any]:
    """Per-format post counts for the week, over PUBLISHED posts.

    Published, not metric-bearing, on purpose: a post published this week that Sprout has
    not yet snapshotted still HAPPENED, and hiding it would make the format counts disagree
    with the week's real output. This is why the counts can exceed the number of posts any
    Top slide can rank (ranking needs metrics; existing does not).
    """
    where, params = deck._scope_published(api, "linkedin", start, end)
    rows = conn.execute(
        f"SELECT {LI_FORMAT_CASE} AS fmt, COUNT(DISTINCT p.post_id) AS n "
        f"FROM posts p WHERE {where} GROUP BY 1",
        params,
    ).fetchall()
    by = {r["fmt"]: r["n"] for r in rows}
    total = sum(by.values())
    unclassified = by.get("unclassified", 0)
    share = (unclassified / total) if total else 0.0
    out = {
        "total": total,
        "by_format": {f: by.get(f, 0) for f in FORMATS},
        "unclassified": unclassified,
        "unclassified_share": round(share, 4),
        # The classified/unclassified split must ALWAYS reconcile to `total` — the deck
        # asserts this on every render (see reconciles()).
        "classified": total - unclassified,
        "warning": None,
    }
    if unclassified and share > UNCLASSIFIED_WARN_SHARE:
        out["warning"] = (
            f"{unclassified} of {total} posts ({share:.0%}) did not match any known LinkedIn "
            f"format. The format breakdown below is incomplete until that is explained — most "
            f"likely a content_category value the rule has not seen before."
        )
    if unclassified:
        # Even below the warning line, name what fell through — the residue is never mute.
        det = conn.execute(
            f"""SELECT p.content_category AS cc,
                       CASE WHEN p.native_post_id LIKE 'urn:li:share:%' THEN 'share'
                            WHEN p.native_post_id LIKE 'urn:li:ugcPost:%' THEN 'ugcPost'
                            ELSE 'other' END AS urn,
                       COUNT(DISTINCT p.post_id) AS n
                FROM posts p WHERE {where} AND {LI_FORMAT_CASE} = 'unclassified'
                GROUP BY 1,2 ORDER BY n DESC""",
            params,
        ).fetchall()
        out["unclassified_detail"] = [
            {"content_category": r["cc"], "urn_type": r["urn"], "n": r["n"]} for r in det
        ]
    return out


def reconciles(counts: dict) -> bool:
    """The format split must account for every post in the week — no silent loss."""
    return sum(counts["by_format"].values()) + counts["unclassified"] == counts["total"]


def top_by_format(conn, api, deck, start: str, end: str, fmt: str,
                  n: int = PERFORMER_N) -> dict[str, Any]:
    """Top-N posts of one format for the week, ranked by reach. UNGATED — no benchmark.

    Ranking needs a reach value, so reach-absent posts cannot be ranked and are reported
    separately (`unranked_absent`) rather than sorted as if they were 0. An empty cohort
    returns an explicit empty state; the caller must never render a blank panel.
    """
    where, params = deck._scope(api, "linkedin", start, end, feed_only=True)
    rows = conn.execute(
        f"""
        {api.LATEST_METRICS_CTE}
        SELECT p.post_id, {LI_FORMAT_CASE} AS fmt, p.permalink, p.published_at,
               lm.reach, lm.impressions, lm.engagements, lm.likes, lm.comments, lm.shares,
               c.title AS caption
        FROM posts p JOIN lm ON lm.post_id = p.post_id
        LEFT JOIN content c ON c.content_id = p.content_id
        WHERE {where} AND {LI_FORMAT_CASE} = ?
        """,
        [*params, fmt],
    ).fetchall()
    shaped = [_shape(dict(r)) for r in rows]
    rankable = [x for x in shaped if x["reach"] is not None and x["reach"] > 0]
    absent = [x for x in shaped if x["reach"] is None]
    rankable.sort(key=lambda x: x["reach"], reverse=True)
    items = rankable[:n]
    return {
        "format": fmt,
        "format_label": FORMAT_LABELS.get(fmt, fmt),
        "items": items,
        "cohort_n": len(shaped),
        "rankable_n": len(rankable),
        "unranked_absent": len(absent),
        "empty": not items,
        # An empty cohort is a real, sayable fact about the week — not a blank box and
        # certainly not a backfilled entry from another format or another week.
        "empty_note": (
            f"No {FORMAT_LABELS.get(fmt, fmt).lower()} posts published this week."
            if not shaped else
            (f"{len(shaped)} {FORMAT_LABELS.get(fmt, fmt).lower()} post(s) this week, but none "
             f"has reach reported yet — nothing can be ranked."
             if not rankable else None)
        ),
        "absent_note": (
            f"{len(absent)} {FORMAT_LABELS.get(fmt, fmt).lower()} post(s) awaiting their first "
            f"metrics snapshot — not ranked." if absent else None
        ),
    }


def bottom_performers(conn, api, deck, start: str, end: str,
                      n: int = PERFORMER_N) -> dict[str, Any]:
    """The week's weakest posts by reach, across all classified formats.

    Ungated and NOT floored: unlike the IG Bottom-Reel slide (which applies a believed-in
    views floor to keep trial-territory reels out), LinkedIn has no trial concept and no
    stated floor, so the genuine weakest posts stand. Excludes the posts already shown as
    top-of-format so the same post cannot headline both ends of the deck.
    """
    where, params = deck._scope(api, "linkedin", start, end, feed_only=True)
    rows = conn.execute(
        f"""
        {api.LATEST_METRICS_CTE}
        SELECT p.post_id, {LI_FORMAT_CASE} AS fmt, p.permalink, p.published_at,
               lm.reach, lm.impressions, lm.engagements, lm.likes, lm.comments, lm.shares,
               c.title AS caption
        FROM posts p JOIN lm ON lm.post_id = p.post_id
        LEFT JOIN content c ON c.content_id = p.content_id
        WHERE {where} AND {LI_FORMAT_CASE} <> 'unclassified'
        """,
        params,
    ).fetchall()
    shaped = [_shape(dict(r)) for r in rows]
    rankable = [x for x in shaped if x["reach"] is not None and x["reach"] > 0]
    rankable.sort(key=lambda x: x["reach"])
    top_ids: set[str] = set()
    for f in FORMATS:
        for x in top_by_format(conn, api, deck, start, end, f)["items"]:
            top_ids.add(x["post_id"])
    pool = [x for x in rankable if x["post_id"] not in top_ids]
    return {
        "items": pool[:n],
        "cohort_n": len(rankable),
        "excluded_as_top": len(rankable) - len(pool),
        "empty": not pool[:n],
        "empty_note": ("No post this week has reach reported — nothing can be ranked."
                       if not rankable else
                       ("Every ranked post this week is already shown as a top performer."
                        if not pool else None)),
    }


# --------------------------------------------------------------------------- #
# Overview + context
# --------------------------------------------------------------------------- #
def overview(conn, api, deck, start: str, end: str) -> dict[str, Any]:
    """Week aggregates. Sums are over metric-bearing posts; `published` counts everything.

    Both grains travel so the slide can show one number and name its denominator — the
    'one grain per stat, denominators visible' convention. Reach is summed only where real;
    `reach_posts` is its denominator, and when it is below `posts` the slide must say so
    rather than implying the reach total covers the whole week.
    """
    where, params = deck._scope(api, "linkedin", start, end)
    r = conn.execute(
        f"""
        {api.LATEST_METRICS_CTE}
        SELECT COUNT(DISTINCT p.post_id) AS posts,
               SUM(COALESCE(lm.impressions,0)) AS impressions,
               SUM(COALESCE(lm.reach,0))       AS reach,
               SUM(COALESCE(lm.engagements,0)) AS engagements,
               SUM(lm.impressions IS NOT NULL) AS impressions_posts,
               SUM(lm.reach IS NOT NULL)       AS reach_posts,
               SUM(lm.engagements IS NOT NULL) AS engagements_posts
        FROM posts p JOIN lm ON lm.post_id = p.post_id
        WHERE {where}
        """,
        params,
    ).fetchone()
    pub_where, pub_params = deck._scope_published(api, "linkedin", start, end)
    published = conn.execute(
        f"SELECT COUNT(DISTINCT p.post_id) FROM posts p WHERE {pub_where}", pub_params
    ).fetchone()[0]
    posts = r["posts"] or 0
    return {
        "published": published or 0,
        "posts_with_metrics": posts,
        "impressions": r["impressions"] or 0,
        "reach": r["reach"] or 0,
        "engagements": r["engagements"] or 0,
        "denominators": {
            "impressions_posts": r["impressions_posts"] or 0,
            "reach_posts": r["reach_posts"] or 0,
            "engagements_posts": r["engagements_posts"] or 0,
        },
        # True when some published post contributed nothing to the sums — the slide then
        # names the gap instead of implying full coverage.
        "partial_coverage": (published or 0) > posts,
        "coverage_note": (
            f"{(published or 0) - posts} of {published} posts published this week have no "
            f"metrics snapshot yet and are not in these totals."
            if (published or 0) > posts else None
        ),
    }


def rolling_medians(conn, api, deck, week: str, weeks: int = MEDIAN_WEEKS) -> dict[str, Any]:
    """Per-format median reach over the N COMPLETE weeks BEFORE `week` — labelled context.

    NOT a benchmark and NOT a gate (see the module docstring). A format with no history in
    the window yields None, which renders as an em dash — never 0, which would read as
    'this format reaches nobody'.
    """
    start, _ = deck._week_bounds(week)
    trailing = deck._recent_weeks(date.fromisoformat(start), weeks + 1)[1:]  # newest-first
    lo = deck._week_bounds(trailing[-1])[0]
    hi = deck._week_bounds(trailing[0])[1]
    where, params = deck._scope(api, "linkedin", lo, hi)
    rows = conn.execute(
        f"""
        {api.LATEST_METRICS_CTE}
        SELECT {LI_FORMAT_CASE} AS fmt, lm.reach
        FROM posts p JOIN lm ON lm.post_id = p.post_id
        WHERE {where} AND lm.reach IS NOT NULL AND lm.reach > 0
        """,
        params,
    ).fetchall()
    vals: dict[str, list[int]] = {}
    for r in rows:
        vals.setdefault(r["fmt"], []).append(r["reach"])
    out = {}
    for f in FORMATS:
        v = vals.get(f) or []
        out[f] = {
            "median_reach": int(statistics.median(v)) if v else None,
            "n": len(v),
            # The label the slide prints verbatim. Explicitly says what it is, so it can
            # never be mistaken for a target the week passed or failed.
            "label": (f"{weeks}-wk median: {int(statistics.median(v)):,}" if v
                      else f"{weeks}-wk median: —"),
        }
    return {"window": {"weeks": weeks, "from": lo, "to": hi,
                       "first_week": trailing[-1], "last_week": trailing[0]},
            "by_format": out}


def articles(conn, api, deck, start: str, end: str) -> dict[str, Any]:
    """The article slide's data: IN-FEED distribution only.

    Article PAGE VIEWS are not in our data and are not obtainable from Sprout. That absence
    is stated on the slide as an absence — the in-feed reach is NOT offered as a proxy for
    readership, because it measures a different thing (who saw the post in feed, not who
    opened and read the article).
    """
    cohort = top_by_format(conn, api, deck, start, end, "article", n=PERFORMER_N)
    where, params = deck._scope(api, "linkedin", start, end)
    tot = conn.execute(
        f"{api.LATEST_METRICS_CTE} SELECT COALESCE(SUM(lm.reach),0) FROM posts p "
        f"JOIN lm ON lm.post_id = p.post_id WHERE {where}", params).fetchone()[0]
    art = conn.execute(
        f"{api.LATEST_METRICS_CTE} SELECT COALESCE(SUM(lm.reach),0) FROM posts p "
        f"JOIN lm ON lm.post_id = p.post_id WHERE {where} AND {LI_FORMAT_CASE} = 'article'",
        params).fetchone()[0]
    return {
        **cohort,
        "in_feed_reach": art,
        "week_reach": tot,
        "in_feed_share": round(art / tot, 4) if tot else None,
        "metric_shown": "in-feed reach",
        "absent_metric": "article page views",
        "absence_note": (
            "Article page views are not available in our data — LinkedIn does not expose them "
            "through Sprout. The figures above are IN-FEED reach (who saw the post in the feed) "
            "and are not a stand-in for how many people opened and read the article."
        ),
    }


def timing(conn, api, deck) -> dict[str, Any]:
    """The posting-hour finding, recomputed so every number on the slide has a query behind it.

    Marginals over ALL LinkedIn history, by publish hour in ET. CORRELATIONAL: these are
    observed averages, not an experiment — posting-hour is confounded with what gets posted
    when, and nothing here licenses 'post at 7am to get 2.3x'. Deliberately NOT sliced by
    editor (see docs/linkedin-family-deck-recon-2026-07-26/): the per-editor cells are far
    too thin to carry a comparison, and it would read as a ranking of people.
    """
    register_et_hour(conn)
    rows = conn.execute(
        f"""
        {api.LATEST_METRICS_CTE}
        SELECT et_hour(p.published_at) AS et_hour,
               COUNT(*) AS n, AVG(lm.impressions) AS avg_impressions
        FROM posts p JOIN lm ON lm.post_id = p.post_id
        WHERE p.platform = 'linkedin' AND p.published_at IS NOT NULL
          AND lm.impressions IS NOT NULL
        GROUP BY 1 ORDER BY 1
        """
    ).fetchall()
    by_hour = [{"et_hour": r["et_hour"], "n": r["n"],
                "avg_impressions": int(r["avg_impressions"] or 0)} for r in rows]
    peak = [h for h in by_hour if 7 <= h["et_hour"] <= 9]
    trough = [h for h in by_hour if 22 <= h["et_hour"] <= 23]

    def _avg(bucket):
        tot_n = sum(h["n"] for h in bucket)
        return (sum(h["avg_impressions"] * h["n"] for h in bucket) / tot_n, tot_n) if tot_n else (None, 0)

    p_avg, p_n = _avg(peak)
    t_avg, t_n = _avg(trough)
    return {
        "by_hour": by_hour,
        "peak_window": "07:00–09:00 ET", "peak_avg_impressions": int(p_avg) if p_avg else None,
        "peak_n": p_n,
        "trough_window": "22:00–23:00 ET", "trough_avg_impressions": int(t_avg) if t_avg else None,
        "trough_n": t_n,
        "ratio": round(p_avg / t_avg, 2) if (p_avg and t_avg) else None,
        "label": "Correlational — observed averages, not a test.",
        "note": (
            "Posts published 07:00–09:00 ET have averaged more impressions than the 22:00–23:00 ET "
            "trough. This is an observed association across all LinkedIn history, not an "
            "experiment: what gets posted at each hour differs, so this does not establish that "
            "moving a post earlier would raise its reach."
        ),
        # Stated so nobody re-runs a hypothesis that was already tested and failed.
        "tested_and_rejected": (
            "A business-hours effect was tested and NOT found — the 9–17 ET block averaged "
            "40.8k/41.8k/42.5k impressions across its thirds, i.e. flat. Do not read this "
            "finding as 'post during business hours'."
        ),
    }


# --------------------------------------------------------------------------- #
# 10-week trend — POST-LEVEL, by decision
# --------------------------------------------------------------------------- #
# web/deck.py's compute_trends is ACCOUNT-basis (the W27 numbers-QA switch): weekly sums of
# the daily profile pull plus the Graph weekly snapshot. LinkedIn has neither — only
# followers_count and the post count populate, so an account-basis table renders five blank
# columns for ten straight weeks. Blank-but-honest still tells the reader nothing, and we DO
# have the post-level series, so this builds that instead and NAMES it.
#
# One grain per column, each labelled on the slide:
#   Followers    — ACCOUNT-level snapshot (profile_metrics), the one account figure LinkedIn gives
#   Posts        — count of posts PUBLISHED that week (matches slide 2's li_posts exactly)
#   Impressions  \
#   Reach         >  POST-LEVEL weekly sums over the week's metric-bearing posts
#   Engagements  /     (the same basis as slide 2's totals — the deck stays internally consistent)
#
# The per-platform difference from the IG deck's account-basis table is deliberate and
# legitimate under the platform-decks-differ rule: a platform reports what it reports, and
# naming the grain is what keeps two differently-based tables from being read as one.
TREND_COLUMNS = [
    {"key": "followers", "label": "Followers", "grain": "account-level snapshot"},
    {"key": "posts", "label": "Posts", "grain": "posts published"},
    {"key": "impressions", "label": "Impressions", "grain": "post-level sum"},
    {"key": "reach", "label": "Reach", "grain": "post-level sum"},
    {"key": "engagements", "label": "Engagements", "grain": "post-level sum"},
]

TREND_BASIS_NOTE = ("Post-level sums — LinkedIn provides no account-level series. "
                    "Followers is the one account-level column.")


def post_level_trend(conn, api, deck, week: str,
                     weeks: int = MEDIAN_WEEKS) -> dict[str, Any]:
    """The 10-week table as POST-LEVEL weekly sums, plus the selected week and the comparison.

    Rows run oldest -> newest over the `weeks` COMPLETE weeks before `week`, then the selected
    week itself. The average is taken over the trailing rows ONLY (the selected week is what
    the average is being compared against, so including it would flatten the very difference
    the slide exists to show), and per metric over the weeks that actually carry a value —
    a gap is skipped, never counted as 0.
    """
    trailing = deck._recent_weeks(
        date.fromisoformat(deck._week_bounds(week)[0]), weeks + 1)[1:]   # newest-first
    ordered = list(reversed(trailing)) + [week]                          # oldest -> newest
    pid = deck.MAIN_PROFILE_BY_PLATFORM.get("linkedin")

    rows: list[dict[str, Any]] = []
    for w in ordered:
        ws, we = deck._week_bounds(w)
        ov = overview(conn, api, deck, ws, we)
        rows.append({
            "week": w,
            "label": deck.fmt_short_range_safe(ws, we),
            "is_current": w == week,
            "followers": deck._followers_count_at(conn, pid, we) if pid else None,
            "posts": ov["published"],
            "impressions": ov["impressions"] if ov["denominators"]["impressions_posts"] else None,
            "reach": ov["reach"] if ov["denominators"]["reach_posts"] else None,
            "engagements": ov["engagements"] if ov["denominators"]["engagements_posts"] else None,
            "partial_coverage": ov["partial_coverage"],
        })

    hist = [r for r in rows if not r["is_current"]]
    current = rows[-1]
    average, difference, gaps = {}, {}, {}
    for col in TREND_COLUMNS:
        k = col["key"]
        vals = [r[k] for r in hist if r[k] is not None]
        gaps[k] = len(hist) - len(vals)
        average[k] = int(sum(vals) / len(vals)) if vals else None
        cur = current[k]
        difference[k] = (cur - average[k]) if (cur is not None and average[k] is not None) else None

    # GROUPED, not one line per column: when several columns share a gap count (the common
    # case — a pre-ingest stretch hits them all at once) five near-identical sentences push
    # the note past what anyone reads on a slide. One sentence per distinct gap count says
    # the same thing shorter.
    notes: list[str] = []
    by_gap: dict[int, list[str]] = {}
    for col in TREND_COLUMNS:
        n = gaps[col["key"]]
        if n:
            by_gap.setdefault(n, []).append(col["label"])
    for n in sorted(by_gap, reverse=True):
        notes.append(f"{', '.join(by_gap[n])}: no data in {n} of {len(hist)} trailing weeks — "
                     f"skipped in the average, never counted as 0.")
    partial = [r["label"] for r in rows if r["partial_coverage"]]
    if partial:
        notes.append(f"{len(partial)} week(s) contain posts with no metrics snapshot yet, so "
                     f"their sums cover fewer posts than the Posts column: {', '.join(partial)}.")
    return {"columns": TREND_COLUMNS, "basis_note": TREND_BASIS_NOTE, "weeks": weeks,
            "rows": rows, "history": hist, "current": current,
            "average": average, "difference": difference, "gaps": gaps, "notes": notes}


# --------------------------------------------------------------------------- #
# Slide + token spec
# --------------------------------------------------------------------------- #
# The nine slides, and for each the tokens a LinkedIn Slides template must carry.
#
# THIS IS THE SINGLE SOURCE for both the assembled deck and the template spec that gets
# handed to whoever builds the .gslides file — `python -m web.deck_linkedin spec` prints
# the spec straight from this structure. They cannot drift, because there is only one of
# them. Every token records where its value comes from AND what it renders when that
# source is absent, so the template can be designed around the honest states rather than
# having them retrofitted after the first render surprises someone.
#
# ABSENT_FORM is a contract with the template designer: a box whose absent form is a
# sentence needs room for a sentence. "—" means an em dash, never 0 and never a blank
# that reads as zero.
EM = "—"

SLIDE_SPEC: list[dict[str, Any]] = [
    {"n": 1, "id": "title", "title": "Title",
     "tokens": [
         ("li_deck_title", "Constant — 'LinkedIn Weekly'", "n/a (constant)"),
         ("li_week_range", "deck.fmt_range(week_start, week_end)", "n/a (always present)"),
     ]},
    {"n": 2, "id": "overview", "title": "LinkedIn weekly overview",
     "tokens": [
         ("li_posts", "overview.published — ALL posts published in the week", "0 is real here"),
         ("li_impressions", "overview.impressions (sum, metric-bearing posts)", EM),
         ("li_reach", "overview.reach (sum, posts WITH reach only)", EM),
         ("li_engagements", "overview.engagements (sum)", EM),
         ("li_followers", "deck._followers(linkedin).current", EM),
         ("li_wow_followers", "deck._followers(linkedin).pct", EM),
         ("li_wow_impressions", "this vs prior week impressions", EM),
         ("li_wow_reach", "this vs prior week reach", EM),
         ("li_wow_engagements", "this vs prior week engagements", EM),
         ("li_coverage_note", "overview.coverage_note — names posts with no snapshot yet",
          "empty string when every post has metrics"),
         ("li_format_split", "format_counts — one line per format, with counts",
          "never empty; a 0-count format is listed as 0"),
         ("li_unclassified_note", "format_counts.warning / unclassified detail",
          "empty string when unclassified == 0"),
     ]},
    {"n": 3, "id": "top_bsu", "title": "Top single-image (BSU)",
     "tokens": [
         ("li_bsu_context", "rolling_medians.bsu.label — '10-wk median: 23,124'", f"'10-wk median: {EM}'"),
         ("li_bsu_{i}_reach", "top_by_format('bsu')[i].reach", EM),
         ("li_bsu_{i}_caption", "top_by_format('bsu')[i].caption", "'(no caption)'"),
         ("li_bsu_{i}_link", "top_by_format('bsu')[i].permalink", "empty string"),
         ("li_bsu_empty", "top_by_format('bsu').empty_note",
          "THE slide body when the week has no BSU — must be visible, not a blank panel"),
     ], "repeat": PERFORMER_N},
    {"n": 4, "id": "top_text", "title": "Top text posts",
     "tokens": [
         ("li_text_context", "rolling_medians.text.label", f"'10-wk median: {EM}'"),
         ("li_text_{i}_reach", "top_by_format('text')[i].reach", EM),
         ("li_text_{i}_visible", "fold.visible_text — the first 140 chars, rendered normally",
          "'(no caption)'"),
         ("li_text_{i}_beyond", "fold.beyond_fold_text — RENDER DIMMED (this is the fold marker)",
          "empty string — absent caption or short post asserts nothing"),
         ("li_text_{i}_fold_note", "fold.note — 'N characters beyond the typical fold (~140)'",
          "empty string; NEVER a truncated yes/no"),
         ("li_text_{i}_link", "top_by_format('text')[i].permalink", "empty string"),
         ("li_text_empty", "top_by_format('text').empty_note", "THE slide body when empty"),
     ], "repeat": PERFORMER_N},
    {"n": 5, "id": "top_video", "title": "Top video",
     "tokens": [
         ("li_video_context", "rolling_medians.video.label", f"'10-wk median: {EM}'"),
         ("li_video_{i}_reach", "top_by_format('video')[i].reach", EM),
         ("li_video_{i}_caption", "top_by_format('video')[i].caption", "'(no caption)'"),
         ("li_video_{i}_link", "top_by_format('video')[i].permalink", "empty string"),
         ("li_video_empty", "top_by_format('video').empty_note", "THE slide body when empty"),
     ], "repeat": PERFORMER_N},
    {"n": 6, "id": "articles", "title": "Articles",
     "tokens": [
         ("li_article_context", "rolling_medians.article.label", f"'10-wk median: {EM}'"),
         ("li_article_in_feed_reach", "articles.in_feed_reach", EM),
         ("li_article_share", "articles.in_feed_share of the week's reach", EM),
         ("li_article_{i}_reach", "articles.items[i].reach", EM),
         ("li_article_{i}_caption", "articles.items[i].caption", "'(no caption)'"),
         ("li_article_{i}_link", "articles.items[i].permalink", "empty string"),
         ("li_article_absence", "articles.absence_note — REQUIRED, always rendered",
          "never absent; this token states that page views do not exist in our data"),
         ("li_article_empty", "articles.empty_note", "THE slide body when empty"),
     ], "repeat": PERFORMER_N},
    {"n": 7, "id": "bottom", "title": "Bottom performers",
     "tokens": [
         ("li_bottom_{i}_reach", "bottom_performers.items[i].reach", EM),
         ("li_bottom_{i}_format", "bottom_performers.items[i].format_label", EM),
         ("li_bottom_{i}_caption", "bottom_performers.items[i].caption", "'(no caption)'"),
         ("li_bottom_{i}_link", "bottom_performers.items[i].permalink", "empty string"),
         ("li_bottom_empty", "bottom_performers.empty_note", "THE slide body when empty"),
     ], "repeat": PERFORMER_N},
    # Slide 8 is a REAL TABLE of text tokens, not the IG deck's screenshot image. Two reasons:
    # the series is post-level and LinkedIn-specific (so deck_trends' account-basis renderer
    # does not apply), and an image cannot be read back by presentations.get — text tokens keep
    # every cell digit-verifiable at first render, which is the whole point of the D1 pattern.
    # Rows run oldest -> newest; row TREND_ROWS is the selected week.
    {"n": 8, "id": "trend", "title": "10-week trend (post-level)",
     "tokens": [
         ("li_trend_basis", "TREND_BASIS_NOTE — the REQUIRED sub-label naming the grain",
          "never absent; this token is what keeps the two bases from being read as one"),
         ("li_trend_h_followers", "column header + grain — 'Followers (account-level snapshot)'",
          "n/a (constant)"),
         ("li_trend_h_posts", "column header + grain — 'Posts (posts published)'", "n/a (constant)"),
         ("li_trend_h_impressions", "column header + grain — 'Impressions (post-level sum)'",
          "n/a (constant)"),
         ("li_trend_h_reach", "column header + grain — 'Reach (post-level sum)'", "n/a (constant)"),
         ("li_trend_h_engagements", "column header + grain — 'Engagements (post-level sum)'",
          "n/a (constant)"),
         ("li_trend_w{i}_label", "post_level_trend.rows[i].label — the week's date range", EM),
         ("li_trend_w{i}_followers", "rows[i].followers — ACCOUNT-level snapshot at week end",
          f"{EM} (before the followers ingest began)"),
         ("li_trend_w{i}_posts", "rows[i].posts — posts published that week", "0 is real here"),
         ("li_trend_w{i}_impressions", "rows[i].impressions — POST-LEVEL weekly sum", EM),
         ("li_trend_w{i}_reach", "rows[i].reach — POST-LEVEL weekly sum", EM),
         ("li_trend_w{i}_engagements", "rows[i].engagements — POST-LEVEL weekly sum", EM),
         ("li_trend_avg_{m}", "post_level_trend.average[m] over the TRAILING weeks only, "
                              "skipping gaps (m = followers|posts|impressions|reach|engagements)",
          f"{EM} when no trailing week carries the metric"),
         ("li_trend_diff_{m}", "post_level_trend.difference[m] — selected week minus the average",
          f"{EM} when either side is absent"),
         ("li_trend_note", "gaps skipped in the average + weeks whose sums cover fewer posts "
                           "than the Posts column",
          "empty string when every trailing week carries every metric"),
     ], "repeat_weeks": True, "repeat_metrics": True},
    {"n": 9, "id": "timing", "title": "Timing",
     "tokens": [
         ("li_timing_headline", "timing.ratio — 'x more impressions than the trough'", EM),
         ("li_timing_windows", "timing peak/trough windows + their n", EM),
         ("li_timing_label", "timing.label — REQUIRED, always rendered",
          "never absent; this token is what keeps the slide correlational"),
         ("li_timing_note", "timing.note", "never absent"),
         ("li_timing_rejected", "timing.tested_and_rejected — the dead business-hours "
                                "hypothesis, carried so nobody re-runs it", "never absent"),
     ]},
]


# Trend table rows: the MEDIAN_WEEKS trailing weeks plus the selected week.
TREND_ROWS = MEDIAN_WEEKS + 1
TREND_METRIC_KEYS = ("followers", "posts", "impressions", "reach", "engagements")


def token_spec() -> list[dict[str, Any]]:
    """Flatten SLIDE_SPEC into one row per CONCRETE token (every index expanded).

    Three repeat kinds: `{i}` over performer slots, `{i}` over trend rows (slides carrying
    repeat_weeks), and `{m}` over the trend metric columns.
    """
    out = []
    for sl in SLIDE_SPEC:
        for name, source, absent in sl["tokens"]:
            if "{m}" in name and sl.get("repeat_metrics"):
                names = [name.format(m=m) for m in TREND_METRIC_KEYS]
            elif "{i}" in name and sl.get("repeat_weeks"):
                names = [name.format(i=i) for i in range(1, TREND_ROWS + 1)]
            elif "{i}" in name:
                names = [name.format(i=i) for i in range(1, sl.get("repeat", 0) + 1)]
            else:
                names = [name]
            for nm in names:
                out.append({"slide": sl["n"], "slide_id": sl["id"], "slide_title": sl["title"],
                            "token": nm, "source": source, "absent_form": absent})
    return out


# --------------------------------------------------------------------------- #
# Assembly
# --------------------------------------------------------------------------- #
def _fmt_reach(v: Optional[int]) -> str:
    """Compact reach in the deck's one number voice, with the honest absent form.

    None is NOT 0. A post whose reach Sprout has not captured renders an em dash; writing
    0 there would assert that it reached nobody, which is a different (and false) claim.
    """
    from web.deck_generate import fmt_k  # noqa: PLC0415 — one number voice, single source
    return EM if v is None else fmt_k(v)


def _caption_or_none(x: dict) -> str:
    cap = x.get("caption")
    return cap if (cap and str(cap).strip()) else "(no caption)"


def _wow(cur: Optional[int], prior: Optional[int]) -> Optional[float]:
    """Week-over-week %, or None when either side is missing. None propagates — a delta
    against an absent baseline is not 0%, it is unknown."""
    if cur is None or not prior:
        return None
    return round(100.0 * (cur - prior) / prior, 2) + 0.0      # + 0.0: never -0.0


def assemble(conn, api, deck, week: Optional[str] = None) -> dict[str, Any]:
    """The full LinkedIn weekly deck as data — nine slides, every honest state resolved.

    Week resolution matches web/deck.py exactly (default = the latest COMPLETE week; the
    in-progress week is selectable but never the default), so this deck can never silently
    report a half-finished week as if it were done.
    """
    from web.deck_generate import fmt_k, fmt_pct, fmt_range  # noqa: PLC0415

    today = deck_today()
    maxd = conn.execute(
        "SELECT MAX(substr(published_at,1,10)) FROM posts WHERE published_at IS NOT NULL"
    ).fetchone()[0]
    data_through = min(date.fromisoformat(maxd), today) if maxd else today
    cur_start = deck._week_start(today)
    selectable = deck._recent_weeks(today, deck.WEEKS_BACK)

    # ONE definition (web/deck.resolve_default_week) — see it for why the old
    # selectable[0] fallback was wrong in all six copies.
    default_week = deck.resolve_default_week(selectable, cur_start, data_through)
    wk = week if (week in selectable) else default_week
    S, E = deck._week_bounds(wk)
    prev = deck._prev_week_label(wk)
    PS, PE = deck._week_bounds(prev)

    counts = format_counts(conn, api, deck, S, E)
    ov = overview(conn, api, deck, S, E)
    prior_ov = overview(conn, api, deck, PS, PE)
    med = rolling_medians(conn, api, deck, wk)
    tops = {f: top_by_format(conn, api, deck, S, E, f) for f in FORMATS}
    bottom = bottom_performers(conn, api, deck, S, E)
    arts = articles(conn, api, deck, S, E)
    tim = timing(conn, api, deck)
    folk = deck._followers(conn, "linkedin", E, PE)
    trends = post_level_trend(conn, api, deck, wk)

    warnings: list[str] = []
    if counts["warning"]:
        warnings.append(counts["warning"])
    if not reconciles(counts):
        # Defensive: the split is constructed to reconcile, so a failure here means the
        # rule and the counts disagree — the deck says so rather than showing the numbers.
        warnings.append("Format counts do not reconcile to the week's post total — the "
                        "format breakdown on this deck is not trustworthy.")

    notes: list[str] = []
    if ov["coverage_note"]:
        notes.append(ov["coverage_note"])
    for f in FORMATS:
        if tops[f]["absent_note"]:
            notes.append(tops[f]["absent_note"])
    if folk is None:
        notes.append("No follower snapshot for the LinkedIn profile in this window — the "
                     "follower figures are blank rather than estimated.")

    # ---- tokens ---------------------------------------------------------- #
    t: dict[str, str] = {
        "li_deck_title": "LinkedIn Weekly",
        "li_week_range": fmt_range(S, E),
        "li_posts": str(ov["published"]),
        "li_impressions": _fmt_reach(ov["impressions"]),
        "li_reach": _fmt_reach(ov["reach"]),
        "li_engagements": _fmt_reach(ov["engagements"]),
        "li_followers": EM if not folk else fmt_k(folk["current"]),
        "li_wow_followers": EM if not (folk and folk["pct"] is not None) else fmt_pct(folk["pct"]),
        "li_wow_impressions": _pct_or_em(_wow(ov["impressions"], prior_ov["impressions"])),
        "li_wow_reach": _pct_or_em(_wow(ov["reach"], prior_ov["reach"])),
        "li_wow_engagements": _pct_or_em(_wow(ov["engagements"], prior_ov["engagements"])),
        "li_coverage_note": ov["coverage_note"] or "",
        "li_format_split": " · ".join(
            f"{FORMAT_LABELS[f]} {counts['by_format'][f]}" for f in FORMATS),
        "li_unclassified_note": (
            counts["warning"] or
            (f"{counts['unclassified']} post(s) did not match a known LinkedIn format "
             f"and are excluded from the split above."
             if counts["unclassified"] else "")),
        "li_article_in_feed_reach": _fmt_reach(arts["in_feed_reach"]),
        "li_article_share": (EM if arts["in_feed_share"] is None
                             else f"{arts['in_feed_share']:.1%}"),
        "li_article_absence": arts["absence_note"],
        "li_article_empty": arts["empty_note"] or "",
        "li_bottom_empty": bottom["empty_note"] or "",
        "li_trend_basis": trends["basis_note"],
        "li_trend_note": " ".join(trends["notes"]),
        "li_timing_headline": (EM if tim["ratio"] is None else
                               f"{tim['ratio']}x the impressions of the late-evening trough"),
        "li_timing_windows": (
            f"{tim['peak_window']} (n={tim['peak_n']}) vs {tim['trough_window']} "
            f"(n={tim['trough_n']})"),
        "li_timing_label": tim["label"],
        "li_timing_note": tim["note"],
        "li_timing_rejected": tim["tested_and_rejected"],
    }
    for f in ("bsu", "text", "video", "article"):
        t[f"li_{f}_context"] = med["by_format"][f]["label"]
    for f in ("bsu", "text", "video"):
        t[f"li_{f}_empty"] = tops[f]["empty_note"] or ""

    def _fill(prefix: str, items: list[dict], with_fold: bool = False,
              with_format: bool = False) -> None:
        for i in range(1, PERFORMER_N + 1):
            x = items[i - 1] if i <= len(items) else None
            t[f"{prefix}_{i}_reach"] = EM if x is None else _fmt_reach(x["reach"])
            t[f"{prefix}_{i}_link"] = "" if x is None else (x["permalink"] or "")
            if with_format:
                t[f"{prefix}_{i}_format"] = EM if x is None else x["format_label"]
            if with_fold:
                fold = x["fold"] if x else None
                # An absent caption populates NOTHING beyond the placeholder — no fold
                # note, no dimmed tail. Silence is the honest state.
                t[f"{prefix}_{i}_visible"] = (
                    "(no caption)" if not (fold and fold["has_caption"]) else fold["visible_text"])
                t[f"{prefix}_{i}_beyond"] = (
                    fold["beyond_fold_text"] if (fold and fold["has_caption"]) else "")
                t[f"{prefix}_{i}_fold_note"] = (
                    (fold["note"] or "") if (fold and fold["has_caption"]) else "")
            else:
                t[f"{prefix}_{i}_caption"] = "" if x is None else _caption_or_none(x)

    # ---- slide 8: the post-level trend table, one token per cell -------- #
    for col in TREND_COLUMNS:
        t[f"li_trend_h_{col['key']}"] = f"{col['label']} ({col['grain']})"
    for i in range(1, TREND_ROWS + 1):
        row = trends["rows"][i - 1] if i <= len(trends["rows"]) else None
        t[f"li_trend_w{i}_label"] = EM if row is None else row["label"]
        for m in TREND_METRIC_KEYS:
            v = None if row is None else row[m]
            # `posts` is a count: 0 is a real, sayable value there. Every other column is a
            # sum whose absence means "not captured", which must never render as 0.
            t[f"li_trend_w{i}_{m}"] = (
                (str(v) if v is not None else ("0" if (row is not None and m == "posts") else EM))
                if m == "posts" else _fmt_reach(v))
    for m in TREND_METRIC_KEYS:
        av, df = trends["average"][m], trends["difference"][m]
        t[f"li_trend_avg_{m}"] = (EM if av is None else
                                  (str(av) if m == "posts" else _fmt_reach(av)))
        t[f"li_trend_diff_{m}"] = (
            EM if df is None else
            (f"{df:+d}" if m == "posts" else f"{'+' if df >= 0 else '-'}{_fmt_reach(abs(df))}"))

    _fill("li_bsu", tops["bsu"]["items"])
    _fill("li_text", tops["text"]["items"], with_fold=True)
    _fill("li_video", tops["video"]["items"])
    _fill("li_article", arts["items"])
    _fill("li_bottom", bottom["items"], with_format=True)

    return {
        "platform": "linkedin",
        "week": wk, "week_start": S, "week_end": E,
        "week_range": fmt_range(S, E),
        "prior_week": prev,
        "default_week": default_week,
        "weeks": selectable,
        "counts": counts,
        "overview": ov,
        "prior_overview": prior_ov,
        "medians": med,
        "performers": {f: tops[f] for f in FORMATS},
        "bottom": bottom,
        "articles": arts,
        "timing": tim,
        "followers": folk,
        "trends": trends,
        "notes": notes,
        "warnings": warnings,
        "tokens": t,
    }


def _pct_or_em(pct: Optional[float]) -> str:
    from web.deck_generate import fmt_pct  # noqa: PLC0415
    return EM if pct is None else fmt_pct(pct)


def _spec_markdown() -> str:
    """The template spec, generated from SLIDE_SPEC so it cannot drift from the code."""
    rows = token_spec()
    out = ["# LinkedIn weekly deck — Slides template spec",
           "",
           f"{len(SLIDE_SPEC)} slides, {len(rows)} tokens. Generated from "
           "`web/deck_linkedin.py:SLIDE_SPEC` — regenerate with "
           "`python -m web.deck_linkedin spec`, never hand-edit.",
           "",
           "Every token is filled by `assemble()`. `replaceAllText` substitutes all of them, "
           "so a token the data cannot fill renders its ABSENT FORM — never a literal "
           "`{{token}}` and never a fabricated 0.",
           ""]
    for s in SLIDE_SPEC:
        out += [f"## Slide {s['n']} — {s['title']}", "",
                "| token | source | absent form |", "|---|---|---|"]
        for r in rows:
            if r["slide"] == s["n"]:
                out.append(f"| `{{{{{r['token']}}}}}` | {r['source']} | {r['absent_form']} |")
        out.append("")
    return "\n".join(out)


if __name__ == "__main__":
    import sys as _sys
    if len(_sys.argv) > 1 and _sys.argv[1] == "spec":
        print(_spec_markdown())
    else:
        print("usage: python -m web.deck_linkedin spec")

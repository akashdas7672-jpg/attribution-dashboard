"""Threads + X weekly deck — the data layer (slice 1).

The second half of the source deck's multi-platform shape. SEPARATE module, for the same
reason `web/deck_linkedin.py` is separate: it reuses web/deck.py's *scoping* (`_scope`,
`_scope_published`, the ET week helpers) and the honesty conventions, and supplies its own
cohort logic on top. **No existing deck path is modified** — the shipping IG/FB/YT/LinkedIn
decks are untouched by construction.

VERIFIED INPUTS (measured on the live hosted DB 2026-07-27; recorded in
docs/deck-threads-x-2026-07-27/recon.md — not re-derived here):

  - IMPRESSIONS IS THE ONLY RANKING KEY. Threads: views / reach / saves are 100% NULL
    (5,469 of 5,469 flagship rows); impressions 99.2% covered. X: reach / saves 100% NULL,
    views 78.6% NULL; impressions 98.9% covered. There is no second key to fall back to and
    no key to cross-check against, so every ranking on these slides says so out loud.
  - NO FORMAT SIGNAL EXISTS *YET*. `content_category` is populated on LinkedIn ONLY
    (1,255/1,255) and is 0% on Threads and X, and `post_format` is uniformly THREADS_POST /
    TWEET. So there is no format cut to make here, and this module must never imply one. (The
    source deck's Threads/X slides are flat "TOP tweets" / "TOP Threads" — no format
    breakdown — so nothing is lost.)
    THIS IS A TIMING STATE, NOT A PROPERTY OF THE DATA. The capture shipped on 2026-07-27
    (d068d0c, PR #19); the hosted backfill was scoped LinkedIn-only and that day's sync ran
    before the deploy, so the field populates on Threads/X from the NEXT sync forward. Every
    week this deck can currently report predates that. When coverage accumulates a format
    split becomes possible — as a QUEUED ENHANCEMENT with its own coverage measurement and
    its own format rule, never by mapping LinkedIn's rule across (its arms key on `urn:li:`
    URN types that do not exist off LinkedIn) and never before someone reads what values
    Sprout actually sends for these platforms. The vocabulary is OPEN.
  - REPOSTING IS REAL BUT DOES NOT REACH THE TOP. 14.5% of a week's flagship Threads posts
    (2.6% on X) share their exact line with another post in the same week, yet across
    W21..W30 ZERO duplicate pairs land inside the top-5 on either platform under any of the
    three matchers. The shallowest genuine collision anywhere is rank 10.

THREE HONESTY RULES THIS MODULE EXISTS TO ENFORCE

1. A RANKING KEY IS NEVER FABRICATED. A post whose impressions Sprout has not captured
   CANNOT be ranked — it is counted in `unranked_absent` and named, never sorted as if it
   were 0. Because impressions is the only covered key, "no impressions" means "not
   rankable", full stop; there is no substitute metric and this module will not invent one
   by falling back to engagements.

2. THE SCOPE IS STATED, NOT ASSUMED. Each platform's slides cover exactly ONE flagship
   account (§FLAGSHIP_HANDLE), and every slide carries a scope line naming it and counting
   what that choice excluded — derived from the data each week, never hardcoded. This is a
   TEAM DECISION (2026-07-27), not a data fact: `api.FOUNDER_MAIN_HANDLES` contains two live
   Threads accounts, `@founderhq` (2.58M followers) and `@founderprime` (23.8K, a separate
   recycling operation). Blending them made every per-post figure read ~2.8x weaker for no
   analytic gain. If the team reverses that, change FLAGSHIP_HANDLE and the scope note
   follows automatically.

3. AN EXCLUSION IS STATED WHERE IT HAPPENS, AND NOWHERE ELSE. X drops TWITTER_REPLY and
   RETWEET_COMMENT (27.3% of all X rows) because a reply is not a standalone post — the X
   slides say so and report the count. Threads has exactly one post format in our data, so
   the Threads slides state that NOTHING was excluded rather than borrowing X's disclaimer.
   A disclaimer that does not apply is as dishonest as a missing one.

BENCHMARKS: none, and no rolling median either. The team has never stated a Threads or X
benchmark, and unlike LinkedIn there is no format cohort to take a median *within* — a
single median across every post of a platform would compare a quote card to a video and
call the result context. Top-N is simply the top N by impressions.
"""
from __future__ import annotations

from web.deck import deck_today

import difflib
import re
from datetime import date
from typing import Any, Optional

# --------------------------------------------------------------------------- #
# Config — the team-stated conventions
# --------------------------------------------------------------------------- #
PLATFORMS: tuple[str, ...] = ("x", "threads")
PLATFORM_LABELS = {"x": "X", "threads": "Threads"}

# The ONE account each platform's slides cover. Decision of 2026-07-27 (see rule 2).
# Compared case-insensitively against posts.handle. Validated at import against
# api.FOUNDER_MAIN_HANDLES so this can never silently scope to something outside the
# established flagship predicate.
FLAGSHIP_HANDLE = {"x": "founder prime", "threads": "founderhq"}
FLAGSHIP_DISPLAY = {"x": "@founderhq on X", "threads": "@founderhq on Threads"}

# Sprout customer_profile_id for the account-level FOLLOWERS snapshot (the one account-level
# column either platform has — impressions are account-level for X only, and deliberately
# unused: see TREND_BASIS_NOTE).
MAIN_PROFILE = {"x": "7540948", "threads": "7540921"}

TOP_N = 3
TREND_WEEKS = 10
TREND_ROWS = TREND_WEEKS + 1
OVERVIEW_WINDOW_DAYS = 30

EM = "—"

# The one ranking key, and the metrics that do not exist to check it against. Stated on
# every slide that ranks anything.
RANK_KEY = "impressions"
ABSENT_METRICS = {
    "threads": ("views", "reach", "saves"),
    "x": ("reach", "saves"),
}
# X `views` is PARTIAL (21.4% of rows), which is a different and more dangerous state than
# absent: it is present often enough to look summable and is not. Named separately.
PARTIAL_METRICS = {"threads": (), "x": ("views",)}


def rank_basis_note(platform: str) -> str:
    """The REQUIRED sub-label under any Threads/X ranking. Says what ranked, and what does
    not exist to rank by — so 'ranked by impressions' can never read as a choice among
    several available metrics."""
    absent = ABSENT_METRICS[platform]
    partial = PARTIAL_METRICS[platform]
    s = (f"Ranked by impressions — the only metric Sprout reports for "
         f"{PLATFORM_LABELS[platform]}. ")
    if absent:
        s += f"{', '.join(absent).capitalize()} are not captured at all (0% coverage). "
    if partial:
        s += (f"{', '.join(partial).capitalize()} is captured on only some posts and is "
              f"never summed or ranked here. ")
    return s.strip()


def exclusion_note(platform: str, excluded_n: Optional[int] = None) -> str:
    """What this platform's cohort left out — stated where it happens, and only there."""
    if platform == "x":
        s = ("Replies and quote-retweets are excluded: a reply is not a standalone post.")
        if excluded_n is not None:
            s += f" {excluded_n} X post(s) this week were excluded on that rule."
        return s
    return ("Nothing is excluded — Threads has a single post format in our data, with no "
            "reply or repost type to drop.")


# --------------------------------------------------------------------------- #
# Validation — the scope cannot drift out of the established predicate
# --------------------------------------------------------------------------- #
def validate_scope(api) -> None:
    """Every FLAGSHIP_HANDLE must sit inside BOTH handle predicates it narrows.

    `_scope` filters on the flagship set and `_scope_published` on the main set; this module
    ANDs a single handle onto each. That is only equivalent to "the flagship account" if the
    handle is a member of both — otherwise the two scopes would silently disagree and the
    published count would cover an account the metric sums did not.
    """
    main_lower = {h.lower() for h in api.MAIN_HANDLES}
    for plat, h in FLAGSHIP_HANDLE.items():
        if h not in api.FOUNDER_MAIN_HANDLES:
            raise ValueError(
                f"FLAGSHIP_HANDLE[{plat!r}] = {h!r} is not in api.FOUNDER_MAIN_HANDLES — the "
                f"Threads/X deck may only narrow the flagship predicate, never step outside it.")
        if h not in main_lower:
            raise ValueError(
                f"FLAGSHIP_HANDLE[{plat!r}] = {h!r} is not in api.MAIN_HANDLES — the published "
                f"count and the metric sums would cover different populations.")


# --------------------------------------------------------------------------- #
# Scope — deck.py's, narrowed to one handle
# --------------------------------------------------------------------------- #
def _scope(api, deck, platform: str, start: str, end: str) -> tuple[str, list]:
    """Windowed, metric-bearing, non-reply, single-flagship-account.

    Built by narrowing `deck._scope(flagship_only=True)` rather than reimplementing it, so
    the ET week membership, the metric-bearing join and the TWITTER_REPLY/RETWEET_COMMENT
    exclusion are inherited from one source and cannot drift from the rest of the deck.
    """
    where, params = deck._scope(api, platform, start, end, flagship_only=True)
    return f"{where} AND LOWER(p.handle) = ?", [*params, FLAGSHIP_HANDLE[platform]]


def _scope_published(api, deck, platform: str, start: str, end: str) -> tuple[str, list]:
    """Same, without the metric-bearing requirement — the raw published count."""
    where, params = deck._scope_published(api, platform, start, end)
    return f"{where} AND LOWER(p.handle) = ?", [*params, FLAGSHIP_HANDLE[platform]]


def scope_note(conn, api, deck, platform: str, start: str, end: str) -> dict[str, Any]:
    """Which account these slides cover, and what that cost — measured, not asserted.

    The excluded count is derived from the week's own data so the note stays true when the
    other accounts' volume changes, and so it reads 0 honestly in a week they did not post.
    """
    flag_where, flag_params = deck._scope_published(api, platform, start, end)
    total = conn.execute(
        f"SELECT COUNT(DISTINCT p.post_id) FROM posts p WHERE {flag_where} "
        f"AND LOWER(p.handle) IN ({','.join('?' for _ in api.FOUNDER_MAIN_HANDLES)})",
        [*flag_params, *sorted(api.FOUNDER_MAIN_HANDLES)],
    ).fetchone()[0] or 0
    mine_where, mine_params = _scope_published(api, deck, platform, start, end)
    mine = conn.execute(
        f"SELECT COUNT(DISTINCT p.post_id) FROM posts p WHERE {mine_where}", mine_params
    ).fetchone()[0] or 0
    other = total - mine
    note = f"Scope: {FLAGSHIP_DISPLAY[platform]} only."
    if other > 0:
        note += (f" {other} post(s) from other Founder-main {PLATFORM_LABELS[platform]} handles "
                 f"this week are not included.")
    return {"handle": FLAGSHIP_HANDLE[platform], "display": FLAGSHIP_DISPLAY[platform],
            "posts_in_scope": mine, "posts_excluded_other_handles": other, "note": note}


def excluded_reply_count(conn, api, deck, platform: str, start: str, end: str) -> int:
    """How many posts the reply/retweet rule dropped this week — so the slide's disclaimer
    carries a number instead of being a standing caveat nobody can size."""
    if platform != "x" or not api.EXCLUDED_FORMATS:
        return 0
    ph = ",".join("?" for _ in api.EXCLUDED_FORMATS)
    return conn.execute(
        f"""SELECT COUNT(DISTINCT p.post_id) FROM posts p
            WHERE p.platform = ? AND p.published_at IS NOT NULL
              AND substr(p.published_at,1,10) BETWEEN date(?,'-1 day') AND date(?,'+1 day')
              AND week_day(p.published_at) BETWEEN ? AND ?
              AND LOWER(p.handle) = ?
              AND COALESCE(p.post_format,'') IN ({ph})""",
        [platform, start, end, start, end, FLAGSHIP_HANDLE[platform], *api.EXCLUDED_FORMATS],
    ).fetchone()[0] or 0


# --------------------------------------------------------------------------- #
# The variant guard  (decision D3, 2026-07-27)
# --------------------------------------------------------------------------- #
# Reposting within a week is real (14.5% of flagship Threads posts) but has never reached a
# rendered slot: ZERO duplicate pairs inside the top-5 across W21..W30 on either platform.
# So this guard is INERT on today's data by design. It exists so that the week reposting
# does reach the top, the deck SAYS SO — the duplicate is disclosed, never silently dropped.
#
# THRESHOLD, PINNED ON MEASURED DATA (docs/deck-threads-x-2026-07-27/recon.md §6):
# across every top-10 pair in 10 weeks x 2 platforms, the highest-scoring pair that is
# genuinely a DIFFERENT line scores 0.587, and the one true duplicate scores 1.000. The
# band 0.587..1.000 is empty. 0.90 sits in it with 0.31 of margin below — a false "variant"
# label is a wrong claim printed on a slide, so the margin runs that way on purpose.
FUZZY_THRESHOLD = 0.90
_HIGHEST_MEASURED_NON_DUPLICATE = 0.587      # the floor the threshold must clear; see tests

# Mask characters that stand in for a censored letter. Treated as single-character
# WILDCARDS, not deleted: deleting turns "f*ck" into "fck", which never equals "fuck" —
# that bug made the first measurement of this question meaningless.
_MASK_CHARS = set("*#-_@$%!")
_URL_RE = re.compile(r"https?://\S+")


def _plain(text: Optional[str]) -> str:
    """Lowercased, URL-stripped, punctuation-flattened text for similarity comparison."""
    t = _URL_RE.sub(" ", (text or "").lower())
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9 ]+", " ", t)).strip()


def _words(text: Optional[str]) -> list[str]:
    t = _URL_RE.sub(" ", (text or "").lower())
    return [w for w in re.sub(r"[^a-z0-9*#\-_@$%!' ]+", " ", t).split() if w]


def _word_match(a: str, b: str) -> bool:
    """Two words equal when mask characters are read as single-character wildcards."""
    if len(a) != len(b):
        return False
    return all(x == y or x in _MASK_CHARS or y in _MASK_CHARS for x, y in zip(a, b))


def censor_equal(a: Optional[str], b: Optional[str]) -> bool:
    """Same line, differing only in censoring: 'f*ck' == 'fuck', 'f**king' == 'fucking'.

    Length-locked on both word count and word length, which makes it strictly conservative:
    it cannot merge two different lines that merely start alike.
    """
    wa, wb = _words(a), _words(b)
    if not wa or len(wa) != len(wb):
        return False
    return all(_word_match(x, y) for x, y in zip(wa, wb))


def similarity(a: Optional[str], b: Optional[str]) -> float:
    return difflib.SequenceMatcher(None, _plain(a), _plain(b)).ratio()


def comparable(text: Optional[str]) -> bool:
    """Whether a caption can be compared at all.

    A caption that is empty after URL stripping carries no text to match on — 7.9% of
    rankable X posts are a bare t.co link. Two of them normalise to "" and score 1.00
    against each other, which would manufacture a duplicate out of two unrelated link
    posts. Those captions are never compared, in either direction.
    """
    return bool(_plain(text))


def variant_scan(items: list[dict]) -> dict[str, Any]:
    """Flag near-duplicate lines INSIDE a rendered top-N. Disclose; never drop.

    `items` must already be sorted by impressions descending, so the first member of any
    pair is the higher-impressions copy: it keeps its rank untouched, and the later one is
    marked as a variant OF it with both figures visible.
    """
    pairs: list[dict[str, Any]] = []
    for j in range(len(items)):
        if not comparable(items[j].get("caption")):
            continue
        for i in range(j):
            a, b = items[i].get("caption"), items[j].get("caption")
            if not comparable(a):
                continue
            if _plain(a) == _plain(b):
                rule, score = "exact", 1.0
            elif censor_equal(a, b):
                rule, score = "censor_variant", similarity(a, b)
            else:
                score = similarity(a, b)
                if score < FUZZY_THRESHOLD:
                    continue
                rule = "fuzzy"
            pairs.append({
                "kept_rank": i + 1, "variant_rank": j + 1, "rule": rule,
                "similarity": round(score, 3),
                "kept_impressions": items[i].get("impressions"),
                "variant_impressions": items[j].get("impressions"),
            })
            items[j]["variant_of_rank"] = i + 1
            items[j]["variant_note"] = (
                f"Same line as #{i + 1} ({_RULE_WORDS[rule]}). Both are shown with their own "
                f"impressions — neither is removed.")
            break            # one attribution per post: the highest-ranked match wins
    return {
        "fired": bool(pairs), "pairs": pairs,
        "note": (f"{len(pairs)} of the posts below repeat a line already shown above. Both "
                 f"copies are listed with their own impressions."
                 if pairs else None),
    }


_RULE_WORDS = {"exact": "identical text", "censor_variant": "differing only in censoring",
               "fuzzy": "near-identical wording"}


# --------------------------------------------------------------------------- #
# Cohorts
# --------------------------------------------------------------------------- #
def _shape(r: dict) -> dict[str, Any]:
    """One post as the deck sees it. `impressions` stays None-able and carries an explicit
    absent flag — the renderer keys on the flag so an absent value can never be formatted
    as a number, and 0 is never written where nothing was captured."""
    imp = r["impressions"]
    return {
        "post_id": r["post_id"],
        "platform": r["platform"],
        "permalink": r["permalink"],
        "published_at": r["published_at"],
        "impressions": imp,
        "impressions_absent": imp is None,
        "engagements": r["engagements"],
        "likes": r["likes"], "comments": r["comments"], "shares": r["shares"],
        "caption": r["caption"],
        "variant_of_rank": None,
        "variant_note": None,
    }


def top_posts(conn, api, deck, platform: str, start: str, end: str,
              n: int = TOP_N) -> dict[str, Any]:
    """Top-N posts of the week by impressions. UNGATED — no benchmark was ever stated.

    Ranking needs an impressions value and there is no second key to fall back to, so
    impressions-absent posts are reported separately (`unranked_absent`) rather than sorted
    as if they were 0. An empty cohort returns an explicit empty state; the caller must
    never render a blank panel.
    """
    where, params = _scope(api, deck, platform, start, end)
    rows = conn.execute(
        f"""
        {api.LATEST_METRICS_CTE}
        SELECT p.post_id, p.platform, p.permalink, p.published_at,
               lm.impressions, lm.engagements, lm.likes, lm.comments, lm.shares,
               c.title AS caption
        FROM posts p JOIN lm ON lm.post_id = p.post_id
        LEFT JOIN content c ON c.content_id = p.content_id
        WHERE {where}
        """,
        params,
    ).fetchall()
    shaped = [_shape(dict(r)) for r in rows]
    rankable = [x for x in shaped if x["impressions"] is not None and x["impressions"] > 0]
    absent = [x for x in shaped if x["impressions"] is None]
    # A REPORTED zero is a third state, not a rounding of either: the post exists and Sprout
    # says nobody saw it. It cannot head a "top" slide, but it is not "awaiting metrics"
    # either, so it gets its own bucket — otherwise the cohort would contain posts accounted
    # for in neither, and the three counts below would stop reconciling. Currently EMPTY on
    # hosted (0 such posts all-time on both platforms, measured 2026-07-27); the bucket
    # exists so the day one appears it is visible rather than silently swallowed.
    zero_valued = [x for x in shaped if x["impressions"] == 0]
    # post_id as the tiebreaker keeps the order deterministic when two posts tie — an
    # unstable top-N would make the digit-verify irreproducible.
    rankable.sort(key=lambda x: (-x["impressions"], x["post_id"]))
    items = rankable[:n]
    label = PLATFORM_LABELS[platform]
    excluded = excluded_reply_count(conn, api, deck, platform, start, end)
    return {
        "platform": platform,
        "platform_label": label,
        "items": items,
        "cohort_n": len(shaped),
        "rankable_n": len(rankable),
        "unranked_absent": len(absent),
        "zero_valued": len(zero_valued),
        # Every post in the cohort lands in exactly one bucket. Asserted, not assumed: a
        # silent shortfall here would mean posts vanishing between the count and the slide.
        "reconciles": len(rankable) + len(absent) + len(zero_valued) == len(shaped),
        "empty": not items,
        "rank_basis": rank_basis_note(platform),
        "exclusion_note": exclusion_note(platform, excluded if platform == "x" else None),
        "excluded_replies": excluded,
        "scope": scope_note(conn, api, deck, platform, start, end),
        "variants": variant_scan(items),
        "empty_note": (
            f"No {label} posts published this week."
            if not shaped else
            (f"{len(shaped)} {label} post(s) this week, but none has impressions reported "
             f"yet — nothing can be ranked."
             if not rankable else None)
        ),
        "absent_note": " ".join(filter(None, [
            (f"{len(absent)} {label} post(s) awaiting their first metrics snapshot — not "
             f"ranked." if absent else None),
            (f"{len(zero_valued)} {label} post(s) reported 0 impressions — counted in the "
             f"week, not ranked." if zero_valued else None),
        ])) or None,
    }


def overview(conn, api, deck, platform: str, start: str, end: str) -> dict[str, Any]:
    """Week aggregates. Sums are over metric-bearing posts; `published` counts everything.

    Both grains travel so the slide can show one number and name its denominator. Reach and
    views are NOT here: they are 0% covered on Threads and (reach) on X, and a column of
    em dashes invites someone to read it as zero. What is missing is stated in words
    instead, via `absent_metrics`.
    """
    where, params = _scope(api, deck, platform, start, end)
    r = conn.execute(
        f"""
        {api.LATEST_METRICS_CTE}
        SELECT COUNT(DISTINCT p.post_id)         AS posts,
               SUM(COALESCE(lm.impressions,0))   AS impressions,
               SUM(COALESCE(lm.engagements,0))   AS engagements,
               SUM(lm.impressions IS NOT NULL)   AS impressions_posts,
               SUM(lm.engagements IS NOT NULL)   AS engagements_posts
        FROM posts p JOIN lm ON lm.post_id = p.post_id
        WHERE {where}
        """,
        params,
    ).fetchone()
    pub_where, pub_params = _scope_published(api, deck, platform, start, end)
    published = conn.execute(
        f"SELECT COUNT(DISTINCT p.post_id) FROM posts p WHERE {pub_where}", pub_params
    ).fetchone()[0]
    posts = r["posts"] or 0
    published = published or 0
    return {
        "platform": platform,
        "published": published,
        "posts_with_metrics": posts,
        "impressions": r["impressions"] or 0,
        "engagements": r["engagements"] or 0,
        "denominators": {
            "impressions_posts": r["impressions_posts"] or 0,
            "engagements_posts": r["engagements_posts"] or 0,
        },
        "absent_metrics": list(ABSENT_METRICS[platform]),
        "partial_metrics": list(PARTIAL_METRICS[platform]),
        "partial_coverage": published > posts,
        "coverage_note": (
            f"{published - posts} of {published} posts published this week have no metrics "
            f"snapshot yet and are not in these totals."
            if published > posts else None
        ),
    }


def rolling_window(conn, api, deck, platform: str, end_day: str,
                   days: int = OVERVIEW_WINDOW_DAYS) -> dict[str, Any]:
    """The overview's trailing-window line — the source deck's 'X: …/month',
    'Threads: 52M views in the last 30 days'.

    Rendered as IMPRESSIONS with the window named. The source deck calls the Threads figure
    'views'; Threads views are 100% NULL in our data, and our 30-day flagship impressions
    sum lands on the same magnitude (52.15M against their stated 52M). So this reproduces
    the quantity they are already reporting, under the name our data can defend.
    """
    # The window is an N-day span ending at `end_day`, resolved on the SAME ET membership day
    # the week bounds use — so the overview line and the weekly table cannot disagree about
    # which day a post belongs to.
    start_day = conn.execute("SELECT date(?, ?)", (end_day, f"-{days - 1} day")).fetchone()[0]
    where, params = _scope(api, deck, platform, start_day, end_day)
    r = conn.execute(
        f"""
        {api.LATEST_METRICS_CTE}
        SELECT COUNT(DISTINCT p.post_id)       AS posts,
               SUM(COALESCE(lm.impressions,0)) AS impressions,
               SUM(lm.impressions IS NOT NULL) AS impressions_posts
        FROM posts p JOIN lm ON lm.post_id = p.post_id
        WHERE {where}
        """,
        params,
    ).fetchone()
    return {
        "platform": platform, "days": days, "start": start_day, "end": end_day,
        "posts": r["posts"] or 0,
        "impressions": r["impressions"] or 0,
        "impressions_posts": r["impressions_posts"] or 0,
        "basis": (f"Post-level impressions for posts published in the {days} days ending "
                  f"{end_day}."),
    }


# --------------------------------------------------------------------------- #
# The 10-week table
# --------------------------------------------------------------------------- #
TREND_COLUMNS = [
    {"key": "followers", "label": "Followers", "grain": "account-level snapshot"},
    {"key": "posts", "label": "Posts", "grain": "posts published"},
    {"key": "impressions", "label": "Impressions", "grain": "post-level sum"},
    {"key": "engagements", "label": "Engagements", "grain": "post-level sum"},
]
TREND_METRIC_KEYS = ("followers", "posts", "impressions", "engagements")

# Decision of 2026-07-27 (D2). X — alone among our platforms — also has a COMPLETE
# account-level impressions series (7/7 days, 0 nulls, all 10 weeks). It is deliberately
# unused: it answers a different question (impressions the account received this week,
# including on older posts) and disagrees with the post-level sum by up to 1.8x. Two raw
# series that far apart on one slide read as a bug, not a signal. The valuable quantity is
# the DERIVED delta — account-level minus post-attributed, i.e. impressions earned this week
# by the back catalogue, which the source deck itself tracked as "IMPRESSIONS MADE FROM
# PREVIOUS POSTS". That is a queued enhancement with its own design, not a column here.
TREND_BASIS_NOTE = ("Post-level sums — impressions earned by posts published in each week. "
                    "Followers is the one account-level column.")


def post_level_trend(conn, api, deck, platform: str, week: str,
                     weeks: int = TREND_WEEKS) -> dict[str, Any]:
    """The 10-week table as post-level weekly sums, plus the selected week and the comparison.

    Rows run oldest -> newest over the `weeks` COMPLETE weeks before `week`, then the
    selected week. The average covers the trailing rows ONLY (the selected week is what the
    average is compared against), and per metric only the weeks that carry a value — a gap
    is skipped, never counted as 0.
    """
    trailing = deck._recent_weeks(
        date.fromisoformat(deck._week_bounds(week)[0]), weeks + 1)[1:]     # newest-first
    ordered = list(reversed(trailing)) + [week]                            # oldest -> newest
    pid = MAIN_PROFILE.get(platform)

    rows: list[dict[str, Any]] = []
    for w in ordered:
        ws, we = deck._week_bounds(w)
        ov = overview(conn, api, deck, platform, ws, we)
        rows.append({
            "week": w,
            "label": deck.fmt_short_range_safe(ws, we),
            "is_current": w == week,
            "followers": deck._followers_count_at(conn, pid, we) if pid else None,
            "posts": ov["published"],
            "impressions": ov["impressions"] if ov["denominators"]["impressions_posts"] else None,
            "engagements": ov["engagements"] if ov["denominators"]["engagements_posts"] else None,
            "partial_coverage": ov["partial_coverage"],
        })

    hist = [r for r in rows if not r["is_current"]]
    current = rows[-1]
    average, difference, gaps = {}, {}, {}
    for k in TREND_METRIC_KEYS:
        vals = [r[k] for r in hist if r[k] is not None]
        gaps[k] = len(hist) - len(vals)
        average[k] = int(sum(vals) / len(vals)) if vals else None
        cur = current[k]
        difference[k] = (cur - average[k]) if (cur is not None and average[k] is not None) else None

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
    return {"platform": platform, "columns": TREND_COLUMNS, "basis_note": TREND_BASIS_NOTE,
            "weeks": weeks, "rows": rows, "history": hist, "current": current,
            "average": average, "difference": difference, "gaps": gaps, "notes": notes}


# --------------------------------------------------------------------------- #
# Slide + token spec
# --------------------------------------------------------------------------- #
# THIS IS THE SINGLE SOURCE for both the assembled deck and the template spec — the spec is
# printed straight from this structure (`python -m web.deck_threads_x spec`), so the two
# cannot drift. Every token records where its value comes from AND what it renders when
# that source is absent.
SLIDE_SPEC: list[dict[str, Any]] = [
    {"n": 1, "id": "tx_overview", "title": "Overview — X & Threads",
     "tokens": [
         ("tx_coverage", "assemble().coverage_statement — REQUIRED; names which platforms "
                         "this deck covers and which it does not",
          "never absent; this token is what stops a partial deck reading as a whole one"),
         ("tx_x_line", "rolling_window('x') — '30.0M impressions (30 days to …)'", EM),
         ("tx_threads_line", "rolling_window('threads') — same shape", EM),
         ("tx_window_basis", "rolling_window().basis — REQUIRED; names the window and grain",
          "never absent"),
         ("tx_views_caveat", "REQUIRED — states that the source deck's 'Threads views' is "
                             "rendered here as impressions, because views are 0% captured",
          "never absent"),
         ("tx_x_posts", "overview('x').published — posts published in the week", "0 is real here"),
         ("tx_x_impressions", "overview('x').impressions (sum over metric-bearing posts)", EM),
         ("tx_x_engagements", "overview('x').engagements", EM),
         ("tx_x_wow_impressions", "this vs prior week impressions", EM),
         ("tx_threads_posts", "overview('threads').published", "0 is real here"),
         ("tx_threads_impressions", "overview('threads').impressions", EM),
         ("tx_threads_engagements", "overview('threads').engagements", EM),
         ("tx_threads_wow_impressions", "this vs prior week impressions", EM),
         ("tx_x_absent_metrics", "overview('x') absent/partial metric names, in words",
          "never absent"),
         ("tx_threads_absent_metrics", "overview('threads') absent metric names, in words",
          "never absent"),
         ("tx_x_coverage_note", "overview('x').coverage_note", "empty string at full coverage"),
         ("tx_threads_coverage_note", "overview('threads').coverage_note",
          "empty string at full coverage"),
     ]},
    {"n": 2, "id": "top_x", "title": "TOP tweets",
     "tokens": [
         ("x_rank_basis", "rank_basis_note('x') — REQUIRED sub-label under the ranking",
          "never absent; impressions is the ONLY covered key and the slide must say so"),
         ("x_exclusion", "exclusion_note('x', n) — REQUIRED; replies/quote-RTs excluded, with "
                         "the week's count", "never absent"),
         ("x_scope", "top_posts('x').scope.note — REQUIRED; names the one account covered",
          "never absent"),
         ("x_top_{i}_impressions", "top_posts('x').items[i].impressions", EM),
         ("x_top_{i}_caption", "top_posts('x').items[i].caption", "'(no caption)'"),
         ("x_top_{i}_link", "top_posts('x').items[i].permalink", "empty string"),
         ("x_top_{i}_variant", "items[i].variant_note — set ONLY when this post repeats a "
                               "line shown above it",
          "empty string — the guard is inert on W21..W30, so this is normally blank"),
         ("x_variant_note", "top_posts('x').variants.note — the slide-level duplicate notice",
          "empty string when no duplicate is present"),
         ("x_absent_note", "top_posts('x').absent_note — posts awaiting a first snapshot",
          "empty string when every post has metrics"),
         ("x_top_empty", "top_posts('x').empty_note",
          "THE slide body when the week has no rankable X post — must be visible, never a "
          "blank panel"),
     ], "repeat": TOP_N},
    {"n": 3, "id": "top_threads", "title": "TOP Threads",
     "tokens": [
         ("th_rank_basis", "rank_basis_note('threads') — REQUIRED", "never absent"),
         ("th_exclusion", "exclusion_note('threads') — REQUIRED; states that NOTHING is "
                          "excluded (Threads has one post format)",
          "never absent; must not borrow X's reply disclaimer"),
         ("th_scope", "top_posts('threads').scope.note — REQUIRED", "never absent"),
         ("th_top_{i}_impressions", "top_posts('threads').items[i].impressions", EM),
         ("th_top_{i}_caption", "top_posts('threads').items[i].caption", "'(no caption)'"),
         ("th_top_{i}_link", "top_posts('threads').items[i].permalink", "empty string"),
         ("th_top_{i}_variant", "items[i].variant_note", "empty string (guard normally inert)"),
         ("th_variant_note", "top_posts('threads').variants.note", "empty string when none"),
         ("th_absent_note", "top_posts('threads').absent_note", "empty string at full coverage"),
         ("th_top_empty", "top_posts('threads').empty_note", "THE slide body when empty"),
     ], "repeat": TOP_N},
    {"n": 4, "id": "trend_x", "title": "X — 10-week trend (post-level)",
     "tokens": [
         ("x_trend_basis", "TREND_BASIS_NOTE — REQUIRED sub-label naming the grain",
          "never absent; this token is what keeps the two possible bases from being read "
          "as one"),
         ("x_trend_h_{m}", "column header + grain (m = followers|posts|impressions|"
                           "engagements)", "n/a (constant)"),
         ("x_trend_w{i}_label", "post_level_trend('x').rows[i].label", EM),
         ("x_trend_w{i}_{m}", "rows[i][m] — followers is account-level; the rest are "
                              "post-level weekly sums",
          f"{EM} (posts renders 0, which is real)"),
         ("x_trend_avg_{m}", "average[m] over the TRAILING weeks only, skipping gaps",
          f"{EM} when no trailing week carries the metric"),
         ("x_trend_diff_{m}", "difference[m] — selected week minus the average",
          f"{EM} when either side is absent"),
         ("x_trend_note", "gaps skipped + weeks whose sums cover fewer posts than Posts",
          "empty string when every trailing week carries every metric"),
     ], "repeat_weeks": True, "repeat_metrics": True},
    {"n": 5, "id": "trend_threads", "title": "Threads — 10-week trend (post-level)",
     "tokens": [
         ("th_trend_basis", "TREND_BASIS_NOTE — REQUIRED", "never absent"),
         ("th_trend_h_{m}", "column header + grain", "n/a (constant)"),
         ("th_trend_w{i}_label", "post_level_trend('threads').rows[i].label", EM),
         ("th_trend_w{i}_{m}", "rows[i][m]", f"{EM} (posts renders 0, which is real)"),
         ("th_trend_avg_{m}", "average[m] over trailing weeks, skipping gaps", EM),
         ("th_trend_diff_{m}", "difference[m]", EM),
         ("th_trend_note", "gaps + partial-coverage weeks", "empty string when none"),
     ], "repeat_weeks": True, "repeat_metrics": True},
]


def _concrete_source(source: str, i: Optional[int], m: Optional[str]) -> str:
    """Point a token's source line at the concrete slot it fills.

    The spec is read by whoever builds the Slides template, one box at a time. A row saying
    `items[i]` three times over leaves them to work out which box is which; naming the index
    makes each row self-contained.
    """
    if i is not None:
        source = source.replace("items[i]", f"items[{i}]").replace("rows[i]", f"rows[{i}]")
    if m is not None:
        source = source.replace("[m]", f"[{m}]")
    return source


def token_spec() -> list[dict[str, Any]]:
    """Flatten SLIDE_SPEC into one row per CONCRETE token (every index expanded)."""
    out = []
    for sl in SLIDE_SPEC:
        for name, source, absent in sl["tokens"]:
            expanded: list[tuple[str, Optional[int], Optional[str]]] = [(name, None, None)]
            if "{i}" in name and "{m}" in name and sl.get("repeat_weeks"):
                expanded = [(name.format(i=i, m=m), i, m)
                            for i in range(1, TREND_ROWS + 1) for m in TREND_METRIC_KEYS]
            elif "{m}" in name and sl.get("repeat_metrics"):
                expanded = [(name.format(m=m), None, m) for m in TREND_METRIC_KEYS]
            elif "{i}" in name and sl.get("repeat_weeks"):
                expanded = [(name.format(i=i), i, None) for i in range(1, TREND_ROWS + 1)]
            elif "{i}" in name:
                expanded = [(name.format(i=i), i, None)
                            for i in range(1, sl.get("repeat", 0) + 1)]
            for nm, i, m in expanded:
                out.append({"slide": sl["n"], "slide_id": sl["id"], "slide_title": sl["title"],
                            "token": nm, "source": _concrete_source(source, i, m),
                            "absent_form": absent})
    return out


# --------------------------------------------------------------------------- #
# Assembly
# --------------------------------------------------------------------------- #
# Stated on the overview slide, every render. The deck covers three platforms of the source
# deck's four; Substack has ZERO rows anywhere in Pulse (one ClickUp-sourced ticket with no
# metrics), so there is nothing to abstain *from* — the honest move is to say what is here.
COVERAGE_STATEMENT = ("This deck covers LinkedIn, Threads and X. Substack is not included: "
                      "no Substack data source exists in Pulse.")
VIEWS_CAVEAT = ("Threads and X figures are IMPRESSIONS. The hand-built deck labels the "
                "Threads figure 'views'; Threads views are not captured in our data at all, "
                "so the same quantity is reported here under the name it actually has.")


def _fmt(v: Optional[int]) -> str:
    """Compact number in the deck's one voice, with the honest absent form. None is NOT 0."""
    from web.deck_generate import fmt_k  # noqa: PLC0415 — one number voice, single source
    return EM if v is None else fmt_k(v)


def _caption_or_none(x: dict) -> str:
    cap = x.get("caption")
    return cap if (cap and str(cap).strip()) else "(no caption)"


def _wow(cur: Optional[int], prior: Optional[int]) -> Optional[float]:
    """Week-over-week %, or None when either side is missing — a delta against an absent
    baseline is not 0%, it is unknown."""
    if cur is None or not prior:
        return None
    return round(100.0 * (cur - prior) / prior, 2) + 0.0


def _pct_or_em(pct: Optional[float]) -> str:
    from web.deck_generate import fmt_pct  # noqa: PLC0415
    return EM if pct is None else fmt_pct(pct)


def _absent_words(ov: dict) -> str:
    """The missing-metric statement, in words rather than a column of em dashes."""
    bits = []
    if ov["absent_metrics"]:
        bits.append(f"{', '.join(ov['absent_metrics'])} not captured (0% coverage)")
    if ov["partial_metrics"]:
        bits.append(f"{', '.join(ov['partial_metrics'])} captured on some posts only — "
                    f"never summed here")
    if not bits:
        return ""
    s = "; ".join(bits)
    return s[0].upper() + s[1:] + "."          # not .capitalize(): it lowercases the tail


def assemble(conn, api, deck, week: Optional[str] = None) -> dict[str, Any]:
    """The Threads + X deck section as data — five slides, every honest state resolved.

    Week resolution matches web/deck.py and web/deck_linkedin.py exactly (default = the
    latest COMPLETE week; the in-progress week is selectable but never the default), so this
    section can never silently report a half-finished week as if it were done.
    """
    from web.deck_generate import fmt_range  # noqa: PLC0415

    validate_scope(api)

    today = deck_today()
    maxd = conn.execute(
        "SELECT MAX(substr(published_at,1,10)) FROM posts WHERE published_at IS NOT NULL"
    ).fetchone()[0]
    data_through = min(date.fromisoformat(maxd), today) if maxd else today
    cur_start = deck._week_start(today)
    selectable = deck._recent_weeks(today, deck.WEEKS_BACK)

    # ONE definition (web/deck.resolve_default_week). Six copies of this existed,
    # every one falling back to selectable[0] — the IN-PROGRESS week each of them
    # documents it must never default to.
    default_week = deck.resolve_default_week(selectable, cur_start, data_through)
    wk = week if (week in selectable) else default_week
    S, E = deck._week_bounds(wk)
    prev = deck._prev_week_label(wk)
    PS, PE = deck._week_bounds(prev)

    ov = {p: overview(conn, api, deck, p, S, E) for p in PLATFORMS}
    prior_ov = {p: overview(conn, api, deck, p, PS, PE) for p in PLATFORMS}
    window = {p: rolling_window(conn, api, deck, p, E) for p in PLATFORMS}
    tops = {p: top_posts(conn, api, deck, p, S, E) for p in PLATFORMS}
    trends = {p: post_level_trend(conn, api, deck, p, wk) for p in PLATFORMS}

    notes: list[str] = []
    for p in PLATFORMS:
        if ov[p]["coverage_note"]:
            notes.append(f"{PLATFORM_LABELS[p]}: {ov[p]['coverage_note']}")
        if tops[p]["absent_note"]:
            notes.append(tops[p]["absent_note"])
        if tops[p]["variants"]["note"]:
            notes.append(f"{PLATFORM_LABELS[p]}: {tops[p]['variants']['note']}")

    PFX = {"x": "x", "threads": "th"}
    t: dict[str, str] = {
        "tx_coverage": COVERAGE_STATEMENT,
        "tx_views_caveat": VIEWS_CAVEAT,
        "tx_window_basis": window["x"]["basis"],
        "tx_x_line": (f"{_fmt(window['x']['impressions'])} impressions "
                      f"({window['x']['days']} days to {window['x']['end']}, "
                      f"{window['x']['posts']} posts)"),
        "tx_threads_line": (f"{_fmt(window['threads']['impressions'])} impressions "
                            f"({window['threads']['days']} days to {window['threads']['end']}, "
                            f"{window['threads']['posts']} posts)"),
    }
    for p in PLATFORMS:
        k = "x" if p == "x" else "threads"
        t[f"tx_{k}_posts"] = str(ov[p]["published"])
        t[f"tx_{k}_impressions"] = _fmt(ov[p]["impressions"])
        t[f"tx_{k}_engagements"] = _fmt(ov[p]["engagements"])
        t[f"tx_{k}_wow_impressions"] = _pct_or_em(
            _wow(ov[p]["impressions"], prior_ov[p]["impressions"]))
        t[f"tx_{k}_absent_metrics"] = _absent_words(ov[p])
        t[f"tx_{k}_coverage_note"] = ov[p]["coverage_note"] or ""

    for p in PLATFORMS:
        pre = PFX[p]
        top = tops[p]
        t[f"{pre}_rank_basis"] = top["rank_basis"]
        t[f"{pre}_exclusion"] = top["exclusion_note"]
        t[f"{pre}_scope"] = top["scope"]["note"]
        t[f"{pre}_variant_note"] = top["variants"]["note"] or ""
        t[f"{pre}_absent_note"] = top["absent_note"] or ""
        t[f"{pre}_top_empty"] = top["empty_note"] or ""
        for i in range(1, TOP_N + 1):
            x = top["items"][i - 1] if i <= len(top["items"]) else None
            t[f"{pre}_top_{i}_impressions"] = EM if x is None else _fmt(x["impressions"])
            t[f"{pre}_top_{i}_caption"] = "" if x is None else _caption_or_none(x)
            t[f"{pre}_top_{i}_link"] = "" if x is None else (x["permalink"] or "")
            t[f"{pre}_top_{i}_variant"] = "" if x is None else (x["variant_note"] or "")

        tr = trends[p]
        t[f"{pre}_trend_basis"] = tr["basis_note"]
        t[f"{pre}_trend_note"] = " ".join(tr["notes"])
        for col in TREND_COLUMNS:
            t[f"{pre}_trend_h_{col['key']}"] = f"{col['label']} ({col['grain']})"
        for i in range(1, TREND_ROWS + 1):
            row = tr["rows"][i - 1] if i <= len(tr["rows"]) else None
            t[f"{pre}_trend_w{i}_label"] = EM if row is None else row["label"]
            for m in TREND_METRIC_KEYS:
                v = None if row is None else row[m]
                # `posts` is a count: 0 is a real, sayable value. Every other column is a sum
                # whose absence means "not captured", which must never render as 0.
                t[f"{pre}_trend_w{i}_{m}"] = (
                    (str(v) if v is not None else ("0" if row is not None else EM))
                    if m == "posts" else _fmt(v))
        for m in TREND_METRIC_KEYS:
            av, df = tr["average"][m], tr["difference"][m]
            t[f"{pre}_trend_avg_{m}"] = (EM if av is None else
                                         (str(av) if m == "posts" else _fmt(av)))
            t[f"{pre}_trend_diff_{m}"] = (
                EM if df is None else
                (f"{df:+d}" if m == "posts"
                 else f"{'+' if df >= 0 else '-'}{_fmt(abs(df))}"))

    return {
        "section": "threads_x",
        "platforms": list(PLATFORMS),
        "week": wk, "week_start": S, "week_end": E,
        "week_range": fmt_range(S, E),
        "prior_week": prev,
        "default_week": default_week,
        "weeks": selectable,
        "coverage_statement": COVERAGE_STATEMENT,
        "overview": ov,
        "prior_overview": prior_ov,
        "window": window,
        "performers": tops,
        "trends": trends,
        "notes": notes,
        "warnings": [],
        "tokens": t,
    }


def _spec_markdown() -> str:
    """The template spec, generated from SLIDE_SPEC so it cannot drift from the code."""
    rows = token_spec()
    out = ["# Threads + X deck section — Slides template spec", "",
           f"{len(SLIDE_SPEC)} slides, {len(rows)} tokens. Generated from "
           "`web/deck_threads_x.py:SLIDE_SPEC` — regenerate with "
           "`python -m web.deck_threads_x spec`, never hand-edit.", ""]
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
        print("usage: python -m web.deck_threads_x spec")

"""Driver modelling v1 — correlational, never causal.

WHAT THIS IS
    For each platform, "what content properties are ASSOCIATED with reach" —
    effect direction, magnitude, sample size, confidence. Nothing here estimates
    a causal effect, and nothing here predicts uplift. It describes; it does not
    prescribe.

WHY THE COHORT GRAIN IS (platform, post_format, handle)
    Measured on the 2026-07-10 hosted snapshot: inside a single platform x format
    slice there are 8-36 distinct handles, and their per-handle mean views span
    3,031x on INSTAGRAM_REEL (104 -> 314,432) and 13,009x on TIKTOK_VIDEO. Pooling
    @founderhq with the alt/clipping accounts means any "driver" is really "which
    handle posted it". So every comparison happens INSIDE one (platform, format,
    handle) cohort. Format and handle size are therefore controlled BY
    CONSTRUCTION — a post is only ever compared with posts of the same format on
    the same handle. Platform-level findings are then produced by pooling those
    within-cohort effects (inverse-variance / fixed-effects), never by pooling
    raw posts across handles.

    Cost of that control, measured: at COHORT_FLOOR=50, 107 cohorts retain
    42,517 of 43,625 metric-bearing posts (97.5%) across all 7 platforms.

WHAT IS *NOT* A DRIVER
    A.I.R.'s distribution mix (TikTok For-You share, YouTube traffic sources) and
    view trajectories are OUTCOMES of the algorithm, not properties of the
    content. "Posts with a higher For You share get more views" is a tautology:
    For You share is *how* TikTok delivers views. So those series are reported
    separately as descriptive `distribution` context and are structurally barred
    from `findings` (FEATURES carries `derived_from_outcome`; the builder asserts
    on it, and tests lock it).

NO PEOPLE. EVER.
    This model reads `posts`, `content`, `post_metrics` and the A.I.R. feature
    tables. It never reads `people`, `credits`, or `post_attribution`, and emits
    no editor/person field. tests/web/test_drivers.py asserts that on the module
    source, so a future edit that slices by editor fails the suite.

OUTCOME METRIC
    Reuses the dashboard-wide ranking convention (api.RANK_VALUE_SQL): views for
    video formats, impressions for static ones. Each cohort is a single format,
    so a cohort's comparison is always metric-consistent; pooling combines
    *relative* (log-scale) effects, which is disclosed on every mixed-metric
    finding.
"""
from __future__ import annotations

import math
import threading
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Callable, Optional

# ---------------------------------------------------------------- floors ----
# Sample floors. Findings below any of these are HIDDEN (and reported in
# `hidden[]` with a reason) — the same discipline Format Patterns uses, applied
# at every level of the pool.
COHORT_FLOOR = 50        # posts in a (platform, format, handle) cohort
LEVEL_FLOOR = 30         # posts on EACH side of a feature split, within a cohort
FINDING_FLOOR = 200      # total posts backing one platform-level finding
MIN_COHORTS = 2          # >= 2 handles must contribute — never a one-handle artifact

# Share of contributing cohorts that must agree with the pooled SIGN. Without
# this, a platform "finding" can be a coin-flip across handles that only reads
# as significant because one huge cohort dominates the weights.
MIN_COHORT_AGREEMENT = 0.60

# ------------------------------------------------------------- stability ----
# A finding surfaces only if it is stable week-over-week. Weeks are Sun-Sat, the
# team convention already used by web/deck.py (_week_start).
ANALYSIS_WEEKS = 12          # the pooled effect is computed over this window
STABILITY_WEEKS = 4          # ... and re-computed inside each of the last 4 weeks
STABILITY_MIN_AGREE = 3      # >= 3 of 4 weeks must share the pooled sign
WEEK_COHORT_FLOOR = 15       # posts a cohort needs WITHIN one week to be judged
WEEK_LEVEL_FLOOR = 3         # per level, per cohort, within one week
WEEK_PLATFORM_FLOOR = 50     # total posts in a qualifying platform-week
WEEK_MIN_COHORTS = 2         # cohorts contributing in a qualifying platform-week

# False-discovery-rate target. Every (platform x feature x level) contrast is a
# hypothesis test; the 12-week run over the 2026-07-10 snapshot performs ~77 of
# them. At a raw two-sided alpha=0.05 that is ~3.9 expected false "significant"
# findings under the null — on a panel whose entire premise is honesty. The
# week-over-week stability gate thins those but does NOT control the rate (a null
# effect agrees in >=3 of 4 weeks with probability 5/16 ~= 0.31). So findings are
# held to a Benjamini-Hochberg FDR across the whole family instead.
FDR_Q = 0.05

# A descriptive distribution series must cover at least this share of the
# platform's metric-bearing posts, or it is suppressed. Measured 2026-07-10 over
# the 12-week window: TikTok impression mix 100%, YouTube traffic mix 11%. An
# 11%-covered median would render as a whole-platform fact; it is not one.
DISTRIBUTION_COVERAGE_FLOOR = 0.25

Z95 = 1.959963984540054

HIDDEN_BELOW_FLOOR = "below_sample_floor"
HIDDEN_FEW_COHORTS = "too_few_cohorts"
HIDDEN_NOT_SIGNIFICANT = "not_significant"
HIDDEN_UNSTABLE = "unstable"
HIDDEN_SIGN_FLIP = "sign_flip"
HIDDEN_SHORT_HISTORY = "insufficient_weekly_history"
HIDDEN_COHORTS_DISAGREE = "cohorts_disagree"
HIDDEN_FDR = "not_significant_after_multiple_comparisons"
HIDDEN_LEVEL_FLOOR = "below_level_floor"


def week_start(d: date) -> date:
    """Sunday of the week containing `d` — mirrors web/deck.py::_week_start."""
    return d - timedelta(days=(d.weekday() + 1) % 7)


def completed_weeks(anchor: date, n: int) -> list[tuple[date, date]]:
    """The `n` most recent COMPLETED Sun-Sat weeks before `anchor`'s own week,
    oldest first. The in-progress week is always excluded — a partial week would
    make every finding look unstable on the day it is read."""
    cur = week_start(anchor)
    out = [cur - timedelta(days=7 * (i + 1)) for i in range(n)][::-1]
    return [(w, w + timedelta(days=6)) for w in out]


# --------------------------------------------------------------- features ----
@dataclass(frozen=True)
class Feature:
    key: str
    label: str
    # level_of(row) -> level key, or None to EXCLUDE the row from this feature
    # entirely (e.g. no title text -> title features cannot see it).
    level_of: Callable[["Row"], Optional[str]]
    levels: tuple[tuple[str, str], ...]        # (level key, human label)
    confounders: tuple[str, ...]
    # Levels actually SURFACED. Optional: for a TWO-level feature the second level
    # is the arithmetic inverse of the first (x1.70 vs x0.59 is one fact, not two),
    # so arity alone decides — only the first level is emitted, whether or not this
    # tuple is set. Leaving it structural means a contributor who adds a yes/no
    # feature and forgets `emit_levels` cannot accidentally double-emit.
    emit_levels: tuple[str, ...] = ()
    # True => the value is computed from the outcome metric or the platform's
    # delivery of it. Structurally barred from `findings`.
    derived_from_outcome: bool = False
    # True => the team can actually TURN this dial when making a post (caption
    # shape, posting window, format choice). Only lever features surface as
    # findings — a non-lever property may be true and useless, and "worth
    # testing" must never suggest something nobody can act on. Non-lever context
    # belongs in `distribution` (or a future context payload), not here.
    lever: bool = True

    def surfaced_levels(self) -> tuple[tuple[str, str], ...]:
        if self.emit_levels:
            return tuple((k, lbl) for k, lbl in self.levels if k in self.emit_levels)
        if len(self.levels) == 2:
            return self.levels[:1]      # the complement is the same fact, inverted
        return self.levels


@dataclass(frozen=True)
class Row:
    post_id: str
    platform: str
    post_format: str
    handle: str
    published_at: str
    title: Optional[str]
    metric: float
    metric_name: str      # 'views' | 'impressions'
    day: date
    # Display-only (exemplar cards); never read by any statistic.
    permalink: Optional[str] = None


# Level labels are PREDICATE PHRASES: they slot into "Posts {label} typically
# saw ...", so they must read as a clause, not a noun. ("Posts whose caption
# under 60 characters" was the bug this shape fixes.)
_HOUR_BUCKETS = (
    ("late_night", "published 00:00–05:59 UTC", 0, 5),
    ("morning", "published 06:00–11:59 UTC", 6, 11),
    ("afternoon", "published 12:00–17:59 UTC", 12, 17),
    ("evening", "published 18:00–23:59 UTC", 18, 23),
)

_TIME_CONFOUNDERS = (
    "published_at is stored in UTC; the team posts across time zones, so an "
    "hour bucket mixes local morning and local night.",
    "Posting hour correlates with what gets posted at that hour (topic, format "
    "variant, campaign pushes) — the hour is not isolated from the content.",
)
_TITLE_CONFOUNDERS = (
    "Caption text correlates with topic and campaign; a caption property is "
    "never cleanly separable from what the post is about.",
    "Captions are only present on 93.6% of posts; findings are computed on that "
    "subset, not the full cohort.",
)


def _hour(row: Row) -> Optional[str]:
    try:
        h = int(row.published_at[11:13])
    except (ValueError, IndexError):
        return None
    for key, _label, lo, hi in _HOUR_BUCKETS:
        if lo <= h <= hi:
            return key
    return None


def _dow_type(row: Row) -> Optional[str]:
    return "weekend" if row.day.weekday() >= 5 else "weekday"


def _title_len(row: Row) -> Optional[str]:
    if not row.title:
        return None
    n = len(row.title.strip())
    if n == 0:
        return None
    if n < 60:
        return "short"
    if n <= 140:
        return "medium"
    return "long"


def _title_question(row: Row) -> Optional[str]:
    if not row.title:
        return None
    return "question" if "?" in row.title else "no_question"


def _title_number(row: Row) -> Optional[str]:
    if not row.title:
        return None
    return "has_number" if any(ch.isdigit() for ch in row.title) else "no_number"


def _title_hashtags(row: Row) -> Optional[str]:
    if not row.title:
        return None
    return "hashtag_heavy" if row.title.count("#") >= 3 else "hashtag_light"


FEATURES: tuple[Feature, ...] = (
    Feature("posting_hour", "Posting hour", _hour,
            tuple((k, lbl) for k, lbl, _lo, _hi in _HOUR_BUCKETS), _TIME_CONFOUNDERS),
    Feature("posting_day_type", "Weekend vs weekday", _dow_type,
            (("weekend", "published on a weekend"), ("weekday", "published on a weekday")),
            _TIME_CONFOUNDERS),
    Feature("caption_length", "Caption length", _title_len,
            (("short", "with a caption under 60 characters"),
             ("medium", "with a caption of 60–140 characters"),
             ("long", "with a caption over 140 characters")), _TITLE_CONFOUNDERS),
    Feature("caption_question", "Caption asks a question", _title_question,
            (("question", "whose caption contains a question mark"),
             ("no_question", "whose caption has no question mark")), _TITLE_CONFOUNDERS),
    Feature("caption_number", "Caption contains a number", _title_number,
            (("has_number", "whose caption contains a digit"),
             ("no_number", "whose caption contains no digit")), _TITLE_CONFOUNDERS),
    Feature("caption_hashtags", "Hashtag density", _title_hashtags,
            (("hashtag_heavy", "whose caption carries 3+ hashtags"),
             ("hashtag_light", "whose caption carries under 3 hashtags")), _TITLE_CONFOUNDERS),
)

# Structural guard: nothing derived from the outcome may ever be a driver.
assert not any(f.derived_from_outcome for f in FEATURES)


# ---------------------------------------------------------------- statistics --
def _mean_var(xs: list[float]) -> tuple[float, float]:
    n = len(xs)
    m = sum(xs) / n
    if n < 2:
        return m, 0.0
    return m, sum((x - m) ** 2 for x in xs) / (n - 1)


@dataclass(frozen=True)
class CohortEffect:
    cohort: tuple[str, str, str]
    delta: float          # mean log1p(metric) in-level  -  out-of-level
    var: float            # variance of that difference
    n_level: int
    n_rest: int
    metric_name: str


def _cohort_effect(rows: list[Row], in_level: Callable[[Row], bool],
                   level_floor: int) -> tuple[Optional[CohortEffect], str]:
    """Two-sample difference of mean log1p(metric) inside ONE cohort.

    log1p tames the heavy right tail of reach (a single viral post would
    otherwise carry the cohort) and makes the pooled quantity a multiplicative
    factor after exp(). Returns (effect, "ok") or (None, why) — the caller counts
    the whys, because a cohort dropped for zero variance is a real, non-neutral
    exclusion (it is usually a cohort whose actuals never landed) and must not
    vanish silently from the agreement denominator."""
    a = [math.log1p(max(r.metric, 0.0)) for r in rows if in_level(r)]
    b = [math.log1p(max(r.metric, 0.0)) for r in rows if not in_level(r)]
    if len(a) < level_floor or len(b) < level_floor:
        return None, "under_level_floor"
    ma, va = _mean_var(a)
    mb, vb = _mean_var(b)
    var = va / len(a) + vb / len(b)
    if var <= 0:
        return None, "degenerate"     # every metric identical on both sides
    r0 = rows[0]
    return CohortEffect((r0.platform, r0.post_format, r0.handle),
                        ma - mb, var, len(a), len(b), r0.metric_name), "ok"


@dataclass(frozen=True)
class Pooled:
    delta: float
    se: float
    lo: float
    hi: float
    n_posts: int
    n_level: int
    n_cohorts: int
    agreement: float          # share of cohorts whose sign matches the pooled sign
    i2: float                 # between-cohort heterogeneity, 0..1
    metric_name: str          # 'views' | 'impressions' | 'mixed'

    @property
    def significant(self) -> bool:
        return (self.lo > 0) or (self.hi < 0)

    @property
    def sign(self) -> int:
        return 1 if self.delta > 0 else (-1 if self.delta < 0 else 0)


def _pool(effects: list[CohortEffect]) -> Optional[Pooled]:
    """RANDOM-effects (DerSimonian-Laird) pool of within-cohort differences.

    Fixed-effects would be wrong here and dangerously over-confident. It assumes
    every handle shares one true effect, so its standard error shrinks with raw
    n — one 2,000-post handle can then drag a 'significant' platform finding out
    of cohorts that disagree on the very SIGN of the effect. (Observed: Facebook
    evening-posting, 21 cohorts, 52% sign agreement, CI still excluding 1 under
    fixed effects.)

    We are generalising across handles we did not sample at random, so the
    between-cohort spread tau^2 belongs INSIDE the uncertainty. DerSimonian-Laird
    adds it to every cohort's variance, which widens the interval exactly when
    handles disagree — the behaviour an honest panel needs."""
    k = len(effects)
    if k == 0:
        return None
    w = [1.0 / e.var for e in effects]
    wsum = sum(w)
    if wsum <= 0:
        return None
    d_fixed = sum(wi * e.delta for wi, e in zip(w, effects)) / wsum

    # tau^2: DerSimonian-Laird moment estimator of between-cohort variance.
    q = sum(wi * (e.delta - d_fixed) ** 2 for wi, e in zip(w, effects))
    c = wsum - (sum(wi ** 2 for wi in w) / wsum)
    tau2 = max(0.0, (q - (k - 1)) / c) if (k > 1 and c > 0) else 0.0
    i2 = max(0.0, (q - (k - 1)) / q) if q > 0 else 0.0

    wr = [1.0 / (e.var + tau2) for e in effects]
    wrsum = sum(wr)
    if wrsum <= 0:
        return None
    delta = sum(wi * e.delta for wi, e in zip(wr, effects)) / wrsum
    se = math.sqrt(1.0 / wrsum)

    sign = 1 if delta > 0 else (-1 if delta < 0 else 0)
    agree = sum(1 for e in effects
                if (1 if e.delta > 0 else -1 if e.delta < 0 else 0) == sign)
    metrics = {e.metric_name for e in effects}
    return Pooled(
        delta=delta, se=se, lo=delta - Z95 * se, hi=delta + Z95 * se,
        n_posts=sum(e.n_level + e.n_rest for e in effects),
        n_level=sum(e.n_level for e in effects),
        n_cohorts=k,
        agreement=agree / k,
        i2=min(1.0, i2),
        metric_name=metrics.pop() if len(metrics) == 1 else "mixed",
    )


@dataclass(frozen=True)
class PoolDiag:
    """Why cohorts did or didn't make it in — so `hidden` can name the real
    reason instead of collapsing every miss to "too few cohorts"."""
    cohorts_seen: int = 0
    over_cohort_floor: int = 0
    under_level_floor: int = 0
    degenerate: int = 0
    usable: int = 0
    # The (platform, format, handle) keys of the cohorts whose effects entered
    # the pool — exemplar posts are drawn ONLY from these, so "see the posts"
    # can never show a post from a cohort the number wasn't computed on.
    usable_cohorts: tuple = ()


def _pool_over(rows: list[Row], in_level: Callable[[Row], bool],
               level_floor: int, min_cohorts: int,
               cohort_floor: int) -> tuple[Optional[Pooled], PoolDiag]:
    """Cohort the rows, take each cohort's effect, pool. The ONLY path by which
    posts become a platform-level number — raw posts are never pooled directly.

    `cohort_floor` is a PARAMETER, not the module constant. It used to read
    COHORT_FLOOR (50) directly, which the weekly stability path also hit: a
    cohort then needed 50 posts *inside a single week* to be judged. Real handles
    post 10-20/week, so almost every weekly pool collapsed, every finding was
    suppressed as `insufficient_weekly_history`, and the few that survived did so
    only because one very-high-volume handle cleared 50 on its own. That made the
    stability test a volume filter. It also made WEEK_PLATFORM_FLOOR dead (two
    cohorts x 50 posts already exceed it)."""
    by_cohort: dict[tuple[str, str, str], list[Row]] = defaultdict(list)
    for r in rows:
        by_cohort[(r.platform, r.post_format, r.handle)].append(r)

    effects: list[CohortEffect] = []
    seen = len(by_cohort)
    over_floor = under_level = degenerate = 0
    for c_rows in by_cohort.values():
        if len(c_rows) < cohort_floor:
            continue
        over_floor += 1
        e, why = _cohort_effect(c_rows, in_level, level_floor)
        if e is not None:
            effects.append(e)
        elif why == "degenerate":
            degenerate += 1
        else:
            under_level += 1

    diag = PoolDiag(seen, over_floor, under_level, degenerate, len(effects),
                    tuple(e.cohort for e in effects))
    if len(effects) < min_cohorts:
        return None, diag
    return _pool(effects), diag


# ---------------------------------------------------------------- stability --
@dataclass(frozen=True)
class Stability:
    weeks_total: int
    weeks_agree: int
    qualified: bool           # every stability week had enough data to judge
    sign_flip: bool           # some week held a SIGNIFICANT opposite-sign effect

    @property
    def stable(self) -> bool:
        return (self.qualified and not self.sign_flip
                and self.weeks_agree >= STABILITY_MIN_AGREE)


def _stability(rows_by_week: list[list[Row]], in_level: Callable[[Row], bool],
               pooled_sign: int) -> Stability:
    """Re-pool inside each stability week and compare signs with the overall
    pooled effect. A week that cannot be judged (too thin) does NOT get the
    benefit of the doubt — it disqualifies the finding, because 'stable' must
    mean 'observed to hold', not 'never observed to fail'."""
    agree = 0
    qualified = True
    flip = False
    for wk_rows in rows_by_week:
        p, _diag = _pool_over(wk_rows, in_level, WEEK_LEVEL_FLOOR,
                              WEEK_MIN_COHORTS, WEEK_COHORT_FLOOR)
        if p is None or p.n_posts < WEEK_PLATFORM_FLOOR:
            qualified = False
            continue
        if p.sign == pooled_sign and pooled_sign != 0:
            agree += 1
        elif p.significant and p.sign == -pooled_sign:
            flip = True
    return Stability(len(rows_by_week), agree, qualified, flip)


# ------------------------------------------------ multiple comparisons -------
def _p_two_sided(delta: float, se: float) -> float:
    """Two-sided p for H0: delta = 0, from the pooled z. erfc is exact enough and
    keeps this module free of a scipy dependency."""
    if se <= 0:
        return 1.0
    return math.erfc(abs(delta / se) / math.sqrt(2.0))


def _bh_reject(pvals: list[float], q: float) -> set[int]:
    """Benjamini-Hochberg: indices of hypotheses rejected at FDR <= q.

    Every (platform x feature x level) contrast is one test. Testing ~77 of them
    at a raw alpha=0.05 yields ~3.9 expected false positives under the null —
    unacceptable on a panel that claims to hide anything it cannot stand behind.
    BH bounds the expected share of FALSE findings among those surfaced at q.

    BH is strictly stricter than the raw 95% interval, so a BH-rejected finding
    always also has a CI excluding zero: the interval on the card never
    contradicts the decision to show it."""
    m = len(pvals)
    if m == 0:
        return set()
    order = sorted(range(m), key=lambda i: pvals[i])
    kmax = 0
    for rank, i in enumerate(order, start=1):
        if pvals[i] <= (rank / m) * q:
            kmax = rank
    return set(order[:kmax])


def _confidence(p: Pooled, s: Stability) -> int:
    """3 dots = 'Higher', 2 = 'Moderate', 1 = 'Low' — the Format Patterns scale.
    Every surfaced finding is already significant and stable; the tier reports
    how much independent cohort + week support stands behind it."""
    if p.n_cohorts >= 5 and s.weeks_agree == STABILITY_WEEKS and p.n_posts >= 3 * FINDING_FLOOR:
        return 3
    if p.n_cohorts >= 3 and s.weeks_agree >= STABILITY_MIN_AGREE:
        return 2
    return 1


# ------------------------------------------------------------- exemplars ----
# "See the posts": each finding carries the top posts on each side of its
# comparison, drawn only from the cohorts that produced the pooled number.
# Honesty-through-usefulness — a human can instantly spot what no floor can
# ("those are all one campaign"). Selection is display-only: nothing here feeds
# back into any statistic.
EXAMPLES_PER_SIDE = 4

EXAMPLES_NOTE = (
    "The top posts on each side of this comparison, drawn only from the handles "
    "the number was computed on. Check these for confounds the model can't see — "
    "if one campaign, one clip family, or one week dominates a side, the "
    "association may be that, not the property."
)


def _exemplars(scoped: list[Row], in_level: Callable[[Row], bool],
               usable_cohorts: tuple, per_side: int = EXAMPLES_PER_SIDE) -> dict:
    """Top posts by the finding's own metric, per side, from contributing
    cohorts only. 'Top' (not random) is deliberate: the posts that carried the
    most weight in someone's mental model of the effect are exactly the ones to
    eyeball for a shared campaign or clip family."""
    allowed = set(usable_cohorts)
    pool = [r for r in scoped if (r.platform, r.post_format, r.handle) in allowed]

    def pick(side: bool) -> list[dict]:
        rows = sorted((r for r in pool if bool(in_level(r)) == side),
                      key=lambda r: -r.metric)[:per_side]
        return [{
            "post_id": r.post_id,
            "handle": r.handle,
            "published_on": r.published_at[:10],
            "caption": ((r.title or "").strip()[:140] or None),
            "permalink": r.permalink,
            "metric": int(round(r.metric)),
            "metric_name": r.metric_name,
        } for r in rows]

    return {"level": pick(True), "rest": pick(False)}


# ----------------------------------------------------------- suggestions ----
# "Worth testing": the SAME association each claim states, reframed as an
# experiment someone could run next week. Conditional voice, no effect size (the
# numbers stay on the fact line), and only ever emitted for lever features — a
# suggestion nobody can act on is noise wearing a badge.
_PLATFORM_NAMES = {
    "facebook": "Facebook", "instagram": "Instagram", "linkedin": "LinkedIn",
    "threads": "Threads", "tiktok": "TikTok", "x": "X", "youtube": "YouTube",
}
_HOUR_WINDOWS = {k: lbl.replace("published ", "") for k, lbl, _lo, _hi in _HOUR_BUCKETS}
_CAPTION_PHRASES = {
    "short": "captions under 60 characters",
    "medium": "mid-length captions (60–140 characters)",
    "long": "captions over 140 characters",
}


def _suggestion(feature_key: str, level: str, level_label: str,
                direction: str, platform: str) -> str:
    up = direction == "higher"
    if feature_key == "posting_hour":
        win = _HOUR_WINDOWS.get(level, level)
        core = (f"scheduling a few more posts in the {win} window" if up
                else f"shifting posts out of the {win} window")
    elif feature_key == "posting_day_type":
        weekend_favoured = (level == "weekend") == up
        core = ("moving a few posts to the weekend" if weekend_favoured
                else "keeping more posts to weekdays")
    elif feature_key == "caption_length":
        phr = _CAPTION_PHRASES.get(level, level_label)
        core = phr if up else f"moving away from {phr}"
    elif feature_key == "caption_question":
        asks = (level == "question") == up
        core = ("posing a question in the caption" if asks
                else "dropping the question from the caption")
    elif feature_key == "caption_number":
        has = (level == "has_number") == up
        core = ("working a concrete number into the caption" if has
                else "captions without a number")
    elif feature_key == "caption_hashtags":
        heavy = (level == "hashtag_heavy") == up
        core = ("leaning into hashtags (3+)" if heavy
                else "trimming hashtags to under 3")
    else:
        # A future lever feature without a template still gets an honest,
        # testable framing rather than a KeyError or a silent blank.
        core = f"testing posts {level_label} against the rest"
    plat = _PLATFORM_NAMES.get(platform, platform)
    return f"Try {core} on {plat} next week."


# ------------------------------------------------------------------ claims --
def _claim(feature: Feature, level_label: str, factor: float, metric: str) -> str:
    """Descriptive, never prescriptive.

    "typically" is load-bearing and not a hedge: the pooled quantity is a ratio
    of geometric means of (1 + metric), so it describes the TYPICAL post, not the
    arithmetic average (which one viral post would own). Saying "averaged" here
    would be a quiet lie about what was computed."""
    unit = {"views": "views", "impressions": "impressions",
            "mixed": "reach (views on video formats, impressions on static ones)"}[metric]
    pct = abs(factor - 1.0) * 100.0
    word = "more" if factor > 1.0 else "fewer"
    # level_label is a predicate phrase ("published 06:00–11:59 UTC", "with a
    # caption under 60 characters"), so it slots straight in after "Posts".
    return (f"Posts {level_label} typically saw {pct:.0f}% {word} {unit} "
            f"than otherwise-comparable posts — same format, same handle. "
            f"Associated with, not shown to cause.")


def build_findings(rows: list[Row], weeks: list[tuple[date, date]],
                   stability_weeks: int = STABILITY_WEEKS
                   ) -> tuple[list[dict], list[dict], int]:
    """The engine. Returns (findings, hidden, tests_run).

    Every posting from `rows` to a surfaced finding passes, in order:
      cohort floor -> level floor -> >= MIN_COHORTS -> finding floor ->
      >= MIN_COHORT_AGREEMENT -> Benjamini-Hochberg at FDR_Q across the WHOLE
      family of contrasts -> stable across the last `stability_weeks` weeks.
    Anything that falls out is recorded in `hidden` with the reason, so the
    panel can say how much it is NOT showing, and why."""
    stab_weeks = weeks[-stability_weeks:] if stability_weeks else []
    findings: list[dict] = []
    hidden: list[dict] = []

    by_platform: dict[str, list[Row]] = defaultdict(list)
    for r in rows:
        by_platform[r.platform].append(r)

    def hide(platform, feature, level, n, reason):
        hidden.append({"platform": platform, "feature": feature.key, "level": level,
                       "n": n, "reason": reason})

    # ---- Pass 1: every contrast that survives the floors becomes a HYPOTHESIS.
    # Nothing is declared significant yet — the family size isn't known until the
    # last platform is done, and BH needs the whole family.
    Candidate = tuple  # (platform, feature, level, level_label, pooled, in_level, wk_scoped)
    candidates: list[Candidate] = []

    for platform in sorted(by_platform):
        p_rows = by_platform[platform]
        wk_rows = [[r for r in p_rows if a <= r.day <= b] for a, b in stab_weeks]

        for feature in FEATURES:
            if feature.derived_from_outcome:      # belt & braces; assert covers it
                continue
            if not feature.lever:
                # Non-lever context is skipped ENTIRELY (like outcome-derived
                # features), not "hidden": it was never a candidate finding.
                continue
            # level_of() is pure per (feature, row) but was being recomputed inside
            # every in_level call, for every level, for every week — tens of calls
            # per row, each re-running strip()/count() on the caption. Once is enough.
            lvl = {r.post_id: feature.level_of(r) for r in p_rows}
            scoped = [r for r in p_rows if lvl[r.post_id] is not None]
            if not scoped:
                continue
            wk_scoped = [[r for r in wk if lvl[r.post_id] is not None] for wk in wk_rows]

            for level, level_label in feature.surfaced_levels():
                def in_level(r: Row, _lv=level, _lvl=lvl) -> bool:
                    return _lvl[r.post_id] == _lv

                pooled, diag = _pool_over(scoped, in_level, LEVEL_FLOOR,
                                          MIN_COHORTS, COHORT_FLOOR)
                if pooled is None:
                    # Name the real reason. Collapsing all of these to "too few
                    # cohorts" made the panel's own "what we're not showing" wrong.
                    if diag.over_cohort_floor < MIN_COHORTS:
                        reason = HIDDEN_FEW_COHORTS
                    elif diag.under_level_floor >= diag.over_cohort_floor - diag.degenerate:
                        reason = HIDDEN_LEVEL_FLOOR
                    else:
                        reason = HIDDEN_FEW_COHORTS
                    hide(platform, feature, level, len(scoped), reason)
                    continue
                if pooled.n_posts < FINDING_FLOOR:
                    hide(platform, feature, level, pooled.n_posts, HIDDEN_BELOW_FLOOR)
                    continue
                if pooled.agreement < MIN_COHORT_AGREEMENT:
                    hide(platform, feature, level, pooled.n_posts, HIDDEN_COHORTS_DISAGREE)
                    continue
                candidates.append((platform, feature, level, level_label, pooled,
                                   in_level, wk_scoped, diag, scoped))

    # ---- Pass 2: one Benjamini-Hochberg correction over the WHOLE family.
    pvals = [_p_two_sided(c[4].delta, c[4].se) for c in candidates]
    rejected = _bh_reject(pvals, FDR_Q)
    tests_run = len(candidates)

    # ---- Pass 3: the survivors still have to be stable.
    for i, (platform, feature, level, level_label, pooled, in_level, wk_scoped, diag,
            scoped) in enumerate(candidates):
        p = pvals[i]
        if i not in rejected:
            hide(platform, feature, level, pooled.n_posts,
                 HIDDEN_NOT_SIGNIFICANT if p > 0.05 else HIDDEN_FDR)
            continue

        stab = _stability(wk_scoped, in_level, pooled.sign)
        if not stab.qualified:
            hide(platform, feature, level, pooled.n_posts, HIDDEN_SHORT_HISTORY)
            continue
        if stab.sign_flip:
            hide(platform, feature, level, pooled.n_posts, HIDDEN_SIGN_FLIP)
            continue
        if not stab.stable:
            hide(platform, feature, level, pooled.n_posts, HIDDEN_UNSTABLE)
            continue

        factor = math.exp(pooled.delta)
        confounders = list(feature.confounders)
        if pooled.metric_name == "mixed":
            confounders.append(
                "This platform's cohorts span video and static formats, so the "
                "pooled number combines relative changes measured on views and "
                "on impressions.")
        if pooled.i2 >= 0.75:
            confounders.append(
                f"Handles disagree substantially on the size of this effect "
                f"({pooled.agreement:.0%} share its direction). The interval "
                f"already carries that spread, but the platform-level number "
                f"is a summary of dissimilar handles, not one shared truth.")
        if diag.degenerate:
            confounders.append(
                f"{diag.degenerate} of this platform's cohorts were dropped for having "
                f"no measurable variation in reach — usually cohorts whose actuals never "
                f"landed. They are absent from the handles counted here.")
        direction = "higher" if factor > 1.0 else "lower"
        findings.append({
            "id": f"{platform}.{feature.key}.{level}",
            "platform": platform,
            "feature": feature.key,
            "feature_label": feature.label,
            "level": level,
            "level_label": level_label,
            # Every surfaced finding is a lever by construction (non-lever
            # features are skipped in Pass 1); the flag rides along so the
            # client never has to assume it.
            "lever": feature.lever,
            "suggestion": _suggestion(feature.key, level, level_label,
                                      direction, platform),
            "examples": _exemplars(scoped, in_level, diag.usable_cohorts),
            "direction": direction,
            "factor": round(factor, 4),
            "ci": [round(math.exp(pooled.lo), 4), round(math.exp(pooled.hi), 4)],
            "metric": pooled.metric_name,
            "n_posts": pooled.n_posts,
            "n_level": pooled.n_level,
            "n_cohorts": pooled.n_cohorts,
            "cohort_agreement": round(pooled.agreement, 3),
            "heterogeneity_i2": round(pooled.i2, 3),
            "p_value": round(p, 6),
            "weeks_agree": stab.weeks_agree,
            "weeks_total": stab.weeks_total,
            "confidence": _confidence(pooled, stab),
            "claim": _claim(feature, level_label, factor, pooled.metric_name),
            "confounders": confounders,
            "basis": ("Within-cohort contrast (same platform, same format, same handle), "
                      "pooled across handles by random effects. The figure is a ratio of "
                      "geometric means of (1 + reach), so it describes the typical post, "
                      f"not the arithmetic average. Held to a {FDR_Q:.0%} false-discovery "
                      f"rate across all {tests_run} contrasts tested."),
        })

    findings.sort(key=lambda f: (-f["confidence"], -abs(f["factor"] - 1.0), f["platform"]))
    return findings, hidden, tests_run


# ------------------------------------------------------------------ loading --
def _parse_day(published_at: str) -> Optional[date]:
    try:
        return date(int(published_at[0:4]), int(published_at[5:7]), int(published_at[8:10]))
    except (ValueError, IndexError, TypeError):
        return None


def load_rows(conn, start: date, end: date, platform: Optional[str] = None) -> list[Row]:
    """Metric-bearing published Sprout posts in [start, end].

    Sprout is the metrics spine (docs/METRICS-SOURCE-DECISION.md). Replies are
    excluded exactly as every ranking surface excludes them — they are
    conversational, not original content, so a 'driver' computed over them would
    describe Founder's replies, not the team's work.

    The outcome metric and the video/static split are imported from web.api so
    this module can never drift from the dashboard-wide ranking convention. The
    import is deferred to call time: api imports drivers at module scope."""
    from web.api import (EXCLUDED_FORMATS, IS_VIDEO_SQL, LATEST_METRICS_CTE,
                         RANK_VALUE_SQL)

    placeholders = ", ".join("?" for _ in EXCLUDED_FORMATS)
    # week_day() = the v2 ET week convention (db.db) — the stability windows are Sun–Sat
    # team weeks, so membership moves with the single-sourced convention day. The padded
    # substr prefilter bounds the UDF's row set (performance, not semantics).
    where = ["p.source = 'sprout'", "p.published_at IS NOT NULL",
             "substr(p.published_at, 1, 10) >= date(?, '-1 day')",
             "substr(p.published_at, 1, 10) <= date(?, '+1 day')",
             "week_day(p.published_at) >= ?", "week_day(p.published_at) <= ?",
             f"COALESCE(p.post_format, '') NOT IN ({placeholders})"]
    params: list = [start.isoformat(), end.isoformat(),
                    start.isoformat(), end.isoformat(), *EXCLUDED_FORMATS]
    if platform:
        where.append("p.platform = ?")
        params.append(platform)

    sql = f"""
    {LATEST_METRICS_CTE}
    SELECT p.post_id, p.platform, p.post_format, p.handle, p.published_at,
           p.permalink,
           cap.title AS caption,
           {RANK_VALUE_SQL} AS metric,
           CASE WHEN {IS_VIDEO_SQL} THEN 'views' ELSE 'impressions' END AS metric_name
    FROM posts p
    JOIN lm ON lm.post_id = p.post_id
    LEFT JOIN content cap ON cap.content_id = p.content_id
    WHERE {' AND '.join(where)}
    """
    out: list[Row] = []
    for r in conn.execute(sql, params):
        day = _parse_day(r["published_at"])
        if day is None or not r["platform"] or not r["handle"] or not r["post_format"]:
            continue
        out.append(Row(
            post_id=r["post_id"], platform=r["platform"], post_format=r["post_format"],
            handle=r["handle"], published_at=r["published_at"],
            title=r["caption"], metric=float(r["metric"] or 0.0),
            metric_name=r["metric_name"], day=day, permalink=r["permalink"],
        ))
    return out


# ------------------------------------------------- descriptive distribution --
# NOT drivers. Each of these is the platform's own delivery of reach — an OUTCOME
# of the algorithm, not a property of the creative. Reporting "For You share
# correlates with views" as a driver would be circular: For You share IS how
# TikTok delivers views. They live in their own payload key, carry their own
# copy, and are never scored, ranked, or given a confidence dot.
#
# Rendered as ONE WRITTEN SENTENCE (`insight`), not a bar chart: the chart made
# a non-lever outcome look like a finding to act on. The sentence states the
# same median, plus what it means for the person choosing what to make.
_SOURCE_PHRASES = {
    # TikTok impression sources (A.I.R. labels, lowercased)
    "for_you": "the For You feed", "follow": "the Following feed",
    "profile": "profile visits", "sound": "sounds", "hashtag": "hashtags",
    "search": "search", "other": "other surfaces",
    # YouTube traffic sources
    "SHORTS": "the Shorts feed", "YT_SEARCH": "search", "SUBSCRIBER": "subscribers",
    "YT_CHANNEL": "the channel page", "YT_OTHER_PAGE": "other YouTube pages",
    "NOTIFICATION": "notifications", "PLAYLIST": "playlists",
    "EXT_URL": "external links",
}


def _dist_insight(platform: str, shares: list[dict]) -> Optional[str]:
    """The distribution's meaning as one sentence, derived from the SAME medians
    the block reports — no new number, no model. TikTok gets the specific
    algorithmic-reach reading; anything else names its top source and stops."""
    if not shares:
        return None
    by = {s["source"]: s["median_share"] for s in shares}
    if platform == "tiktok" and "for_you" in by:
        return (f"{by['for_you'] * 100:.0f}% of a typical TikTok post's impressions "
                f"come from the For You feed — algorithmic distribution, not "
                f"follower-driven. The hook is everything; follower count barely "
                f"matters here.")
    top = shares[0]
    phrase = _SOURCE_PHRASES.get(top["source"], top["source"])
    unit = "views" if platform == "youtube" else "reach"
    return (f"{top['median_share'] * 100:.0f}% of a typical post's {unit} here comes "
            f"from {phrase} — the platform's delivery choice, not a property of "
            f"the creative.")
def distribution_context(conn, start: date, end: date,
                         platform: Optional[str] = None) -> tuple[list[dict], list[dict]]:
    """Median per-post share of each delivery source. Returns (shown, suppressed).

    Coverage is measured against the metric-bearing post population for that
    platform. A series covering less than DISTRIBUTION_COVERAGE_FLOOR of it is
    SUPPRESSED rather than shown with a footnote — a median over 11% of YouTube
    posts reads as a fact about YouTube, and no caption reliably undoes that."""
    def _median(xs: list[float]) -> float:
        s = sorted(xs)
        n = len(s)
        if not n:
            return 0.0
        mid = n // 2
        return s[mid] if n % 2 else (s[mid - 1] + s[mid]) / 2.0

    def _shares(table: str, value_col: str, plat: str) -> tuple[dict[str, float], int]:
        """Returns (median share per label, SHARE-BEARING post count).

        The count is posts that actually contribute a share, not posts that merely
        have a row. A post whose source rows all sum to zero is skipped when
        building the medians, so counting it as 'covered' would inflate the
        coverage that DISTRIBUTION_COVERAGE_FLOOR gates on — letting a series be
        published as a whole-platform fact on the strength of rows that
        contributed nothing to it."""
        rows = conn.execute(f"""
            SELECT s.post_id, s.source_label, SUM(s.{value_col}) AS v
            FROM {table} s JOIN posts p ON p.post_id = s.post_id
            WHERE p.platform = ? AND p.source = 'sprout'
              AND substr(p.published_at, 1, 10)
                  BETWEEN date(?, '-1 day') AND date(?, '+1 day')
              AND week_day(p.published_at) BETWEEN ? AND ?
              -- keeps the numerator a strict subset of _population's denominator,
              -- so coverage can never exceed 100%. EXISTS, not JOIN: post_metrics
              -- holds many snapshots per post and a join would fan the SUM out.
              AND EXISTS (SELECT 1 FROM post_metrics pm WHERE pm.post_id = p.post_id)
            GROUP BY s.post_id, s.source_label
        """, (plat, start.isoformat(), end.isoformat(),
              start.isoformat(), end.isoformat())).fetchall()
        per_post: dict[str, dict[str, float]] = defaultdict(dict)
        for r in rows:
            per_post[r["post_id"]][r["source_label"]] = float(r["v"] or 0.0)
        labels = {lbl for d in per_post.values() for lbl in d}
        shares: dict[str, list[float]] = {lbl: [] for lbl in labels}
        bearing = 0
        for d in per_post.values():
            tot = sum(d.values())
            if tot <= 0:
                continue
            bearing += 1
            for lbl in labels:
                shares[lbl].append(d.get(lbl, 0.0) / tot)
        return ({lbl: _median(v) for lbl, v in shares.items() if v}, bearing)

    def _population(plat: str) -> int:
        return conn.execute("""
            SELECT COUNT(DISTINCT p.post_id) FROM posts p
            JOIN post_metrics m ON m.post_id = p.post_id
            WHERE p.platform = ? AND p.source = 'sprout'
              AND substr(p.published_at, 1, 10)
                  BETWEEN date(?, '-1 day') AND date(?, '+1 day')
              AND week_day(p.published_at) BETWEEN ? AND ?
        """, (plat, start.isoformat(), end.isoformat(),
              start.isoformat(), end.isoformat())).fetchone()[0]

    specs = [
        ("tiktok", "post_impression_sources", "impressions",
         "Where TikTok served the impressions", "impression mix"),
        ("youtube", "post_traffic_sources", "views",
         "Where YouTube sent the views", "traffic mix"),
    ]
    out: list[dict] = []
    suppressed: list[dict] = []
    for plat, table, col, label, kind in specs:
        if platform and platform != plat:
            continue
        shares, covered = _shares(table, col, plat)
        if not shares:
            continue
        total = _population(plat)
        pct = (covered / total) if total else 0.0
        cov = {"posts_with_feature": covered, "posts_total": total, "pct": round(pct, 4)}
        if pct < DISTRIBUTION_COVERAGE_FLOOR:
            suppressed.append({"platform": plat, "kind": kind, "coverage": cov,
                               "reason": HIDDEN_BELOW_FLOOR})
            continue
        shares_sorted = [{"source": k, "median_share": round(v, 4)}
                         for k, v in sorted(shares.items(), key=lambda kv: -kv[1])]
        out.append({
            "platform": plat,
            "kind": kind,
            "label": label,
            "shares": shares_sorted,
            "insight": _dist_insight(plat, shares_sorted),
            "coverage": cov,
            "note": ("A delivery outcome of the platform's algorithm, not a property "
                     "of the content. Shown for context; never modelled as a driver."),
        })
    return out, suppressed


# ------------------------------------------------------------------ payload --
DISCLAIMER = (
    "Correlational, not causal. These are associations observed in posts already "
    "published — nothing here was tested, and nothing here predicts what a new post "
    "will do. A person decides what, if anything, to make of them."
)

STANDING_CONFOUNDERS = (
    "Every comparison happens inside one platform + format + handle cohort, so "
    "format and audience size are held fixed by construction. Nothing else is.",
    "Topic, campaign pushes, the platform's algorithm, and plain luck are not "
    "controlled and can produce any association shown here.",
    "Posts are not randomly assigned to these properties — the team chose them, "
    "and those choices track what the post was about.",
)

# The "why these can't be handle-size artifacts" argument, in plain language, so a
# teammate can follow it without opening this file. Two moves: cohorting fixes
# handle size WITHIN each comparison; random-effects pooling keeps it fixed when
# those comparisons are COMBINED. The short line is the footer tooltip; the steps
# are the frame's expandable methodology.
METHODOLOGY_SHORT = (
    "Random-effects (DerSimonian–Laird) pooling of within-handle comparisons — so a "
    "big handle can't dominate the platform number, only agree or disagree with the rest."
)
METHODOLOGY = {
    "headline": "How these are computed — and why they can't be handle-size artifacts",
    "steps": [
        "Each post is compared only against posts of the SAME format on the SAME handle. "
        "Inside one comparison the audience is identical, so a difference can never be "
        "“that handle is just bigger” — it's a difference the same audience showed.",
        "Those per-handle comparisons are then combined into one platform figure by "
        "random-effects pooling (DerSimonian–Laird). Raw posts are never pooled across "
        "handles — only the within-handle contrasts are.",
        "Plain precision-weighting (fixed-effects) was tried and rejected: it lets one "
        "high-volume handle dominate the platform number, and can even flip its sign "
        "against the handles that disagree — quietly re-introducing the handle-size effect "
        "the cohorting removed. Random effects carries the spread BETWEEN handles into "
        "every interval, so a finding survives only when handles broadly agree, not "
        "because the biggest one outvoted the rest.",
    ],
    "short": METHODOLOGY_SHORT,
}

# Per-process cache, following the _editors_alltime_cache / _movers_cache pattern
# in web/api.py: a data-version TOKEN, not a wall-clock proxy for one. Keying on
# the anchor date alone would serve a pre-sync payload for the rest of the UTC day
# every time a sync lands after the first request — while every other panel on the
# screen already showed the new data. The whole bucket resets when the token moves,
# so it cannot grow without bound either.
_CACHE: dict = {"token": None, "by_key": {}}
_CACHE_LOCK = threading.Lock()
_KEY_LOCKS: dict = {}


def _data_token(conn) -> tuple:
    from web import syncjob   # noqa: PLC0415 — cheap checkpoint-mtime token (a stat)
    return (syncjob.data_version(), *conn.execute(
        "SELECT (SELECT COUNT(*) FROM posts), (SELECT COUNT(*) FROM post_metrics),"
        "       (SELECT MAX(captured_at) FROM post_metrics)").fetchone())


def _key_lock(key) -> threading.Lock:
    """One lock per cache key so a cold cache computes ONCE. The endpoint is a
    sync `def`, so FastAPI runs it in the threadpool: without this, N concurrent
    first-hits (every deploy, every token change) each pay the full ~1.7s pass."""
    with _CACHE_LOCK:
        return _KEY_LOCKS.setdefault(key, threading.Lock())


def _enabled() -> bool:
    import os
    return (os.environ.get("DRIVER_MODEL_ENABLED") or "").strip().lower() in (
        "1", "true", "yes")


def compute(conn, anchor: date, platform: Optional[str] = None,
            use_cache: bool = True) -> dict:
    """The /api/drivers payload.

    Cached per (platform, anchor day) within a data-version token: the full pass
    costs ~1.7s — too slow for every render of the Insights screen, and it only
    needs redoing when a week completes or the data actually changes."""
    key = (platform, anchor)
    token = _data_token(conn) if use_cache else None

    if use_cache:
        with _CACHE_LOCK:
            if _CACHE["token"] != token:
                _CACHE["token"], _CACHE["by_key"] = token, {}
            elif key in _CACHE["by_key"]:
                return _CACHE["by_key"][key]

    lock = _key_lock(key) if use_cache else None
    if lock:
        lock.acquire()
    try:
        if use_cache:                       # re-check: another thread may have filled it
            with _CACHE_LOCK:
                if _CACHE["token"] == token and key in _CACHE["by_key"]:
                    return _CACHE["by_key"][key]

        weeks = completed_weeks(anchor, ANALYSIS_WEEKS)
        start, end = weeks[0][0], weeks[-1][1]
        rows = load_rows(conn, start, end, platform)
        findings, hidden, tests_run = build_findings(rows, weeks)
        dist, dist_suppressed = distribution_context(conn, start, end, platform)
        payload = _payload(anchor, weeks, start, end, rows, findings, hidden,
                           tests_run, dist, dist_suppressed)
        if use_cache:
            with _CACHE_LOCK:
                if _CACHE["token"] == token:
                    _CACHE["by_key"][key] = payload
        return payload
    finally:
        if lock:
            lock.release()


def _payload(anchor, weeks, start, end, rows, findings, hidden, tests_run,
             dist, dist_suppressed) -> dict:

    reasons: dict[str, int] = defaultdict(int)
    for h in hidden:
        reasons[h["reason"]] += 1

    return {
        "enabled": True,
        "anchor_date": anchor.isoformat(),
        "analysis": {
            "weeks": ANALYSIS_WEEKS,
            "start": start.isoformat(),
            "end": end.isoformat(),
            "stability_weeks": STABILITY_WEEKS,
            "stability_min_agree": STABILITY_MIN_AGREE,
            "posts_considered": len(rows),
        },
        "cohort_grain": ["platform", "post_format", "handle"],
        "metric_rule": ("views on video formats, impressions on static ones — the same "
                        "rule the rankings use"),
        "pooling": ("random effects (DerSimonian-Laird); the spread between handles is "
                    "carried in every interval"),
        "methodology": METHODOLOGY,
        "multiple_comparisons": {
            "tests_run": tests_run,
            "fdr_q": FDR_Q,
            "method": "Benjamini-Hochberg",
        },
        "floors": {
            "cohort": COHORT_FLOOR, "level": LEVEL_FLOOR, "finding": FINDING_FLOOR,
            "min_cohorts": MIN_COHORTS, "min_cohort_agreement": MIN_COHORT_AGREEMENT,
            "week_cohort": WEEK_COHORT_FLOOR, "week_platform": WEEK_PLATFORM_FLOOR,
        },
        "findings": findings,
        "examples_note": EXAMPLES_NOTE,
        "hidden": {"count": len(hidden), "by_reason": dict(sorted(reasons.items()))},
        "distribution": dist,
        "distribution_suppressed": dist_suppressed,
        "confounders": list(STANDING_CONFOUNDERS),
        "disclaimer": DISCLAIMER,
    }


def disabled_payload() -> dict:
    """What /api/drivers returns while DRIVER_MODEL_ENABLED is off. No compute
    runs, and the screen keeps rendering the readiness card exactly as today."""
    return {"enabled": False, "findings": [], "distribution": [],
            "disclaimer": DISCLAIMER}


def _attach_example_thumbs(conn, payload: dict) -> dict:
    """Decorate exemplar posts with cached Review-Queue thumbnails (served by
    /api/review/image). Display plumbing, deliberately OUTSIDE the engine and
    the cache: it reads only (candidate_post_id, candidate_image) — no people
    fields — touches no statistic, and builds NEW dicts so the compute() cache
    is never mutated. Coverage is honest and sparse (~2–3% of posts, FB/IG match
    candidates only); rows without a cached image simply render text-only."""
    ids = {p["post_id"]
           for f in payload.get("findings", [])
           for side in (f.get("examples") or {}).values()
           for p in side}
    if not ids:
        return payload
    marks = ",".join("?" * len(ids))
    thumbs = {r["candidate_post_id"]: f"/api/review/image/{r['candidate_image']}"
              for r in conn.execute(
                  f"SELECT candidate_post_id, candidate_image FROM match_proposals "
                  f"WHERE candidate_image IS NOT NULL "
                  f"  AND candidate_post_id IN ({marks})", tuple(ids))}
    if not thumbs:
        return payload

    def deco(p: dict) -> dict:
        t = thumbs.get(p["post_id"])
        return {**p, "thumbnail": t} if t else p

    return {**payload, "findings": [
        {**f, "examples": {side: [deco(p) for p in posts]
                           for side, posts in (f.get("examples") or {}).items()}}
        for f in payload["findings"]]}


def attach(app, db_conn) -> None:
    """Wire GET /api/drivers. Injection mirrors web/events.py and web/deck.py —
    db_conn is passed in rather than imported, so there is no import cycle."""

    @app.get("/api/drivers")
    def drivers(platform: Optional[str] = None) -> dict:
        """Correlational driver findings, per platform.

        The flag is read PER REQUEST (same discipline as insights_readiness), so
        flipping DRIVER_MODEL_ENABLED on the deployment takes effect without a
        rebuild — and flipping it back instantly returns the screen to the
        scaffolded readiness card."""
        if not _enabled():
            return disabled_payload()
        anchor = datetime.now(timezone.utc).date()
        with db_conn() as conn:
            return _attach_example_thumbs(conn, compute(conn, anchor, platform or None))


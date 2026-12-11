"""Effective views — the single source of truth for static-format view semantics.

Static feed formats have NO video-view metric: Sprout reports impressions and
leaves views NULL (measured 2026-06-11: 937/937 INSTAGRAM_MEDIA posts carry no
views; 928 of them carry impressions). Every surface that reads "views" would
show those posts as blank/zero, so for the formats listed below the dashboard
derives **effective views = impressions** AT READ TIME. Stored post_metrics
rows are never mutated — this is a query-layer derivation only, and affected
rows carry a `views_are_impressions` flag so the UI can mark the substitution
honestly ("Static format: impressions shown as views").

Format detection uses posts.post_format (the Sprout vocabulary). The ClickUp
ticket formats (content.sub_type) map onto it empirically over the Live-Link
bridge — measured 2026-06-11:

    "Instagram- Carousel"  ->  INSTAGRAM_MEDIA   (13 linked posts)
    "Instagram- BSU"       ->  INSTAGRAM_MEDIA   ( 5 linked posts)
    "Instagram- Reel"      ->  INSTAGRAM_REEL    (sanity: video stays video)

so the ONE Sprout format string INSTAGRAM_MEDIA covers both directed ClickUp
formats (Sprout does not distinguish single-image from carousel).

DIRECTIVE 2026-08-22 (Joe Morgan, project lead) — VIEWS IS THE NORTH STAR.
The governing source of truth for FB/IG post performance is what Meta Business
Suite itself reports, and Meta's own paradigm is a single unified **Views** KPI:
for video it is the plays-based count, for non-video it is what the backend once
called impressions. Meta removed the `impressions` metric outright at Graph
v22.0 ("the impressions metric is no longer supported"). So on a non-video FB or
IG post, impressions ARE views, and the dashboard reports them under the views
nomenclature. Which column the number is stored in is a backend detail the
system routes; it is not a semantic distinction the UI should surface.

Acting on that, FACEBOOK_POST joins the list: 3,002 of 3,157 such posts carried
impressions and no views, so every "Facebook- BSU" and "Facebook- Text Post"
ticket has been reading blank/zero on every views surface. THREADS_POST joins it
too (7,244 of 7,543) — Threads is a Meta property under the same Views paradigm,
which is an EXTENSION of the stated FB/IG directive rather than a literal reading
of it; reverting is deleting one string from the tuple below.

Still NOT included — each needs its own decision, and sums change meaning the
moment a format joins this list:

    TWEET / TWITTER_REPLY /
    RETWEET_COMMENT          ~3,500 combined. X is not a Meta property and its
                             governing UI is not Business Suite, so the directive
                             above does not reach it. (Replies are excluded from
                             rankings anyway.)
    INSTAGRAM_STORY          919/920 — ephemeral, and adding it would fold story
                             volume into feed totals that today exclude it.
    LINKEDIN_PERSONAL_POST   641/773 — MIXED: the one format string also covers
                             native videos carrying real views, so a blanket rule
                             would overwrite a genuine view count with
                             impressions. Needs a per-post rule (substitute only
                             where views is NULL/0), not membership in this list.

(Historical note: the removed Build Your Brand board kept an independent
impressions-first proxy — COALESCE(NULLIF(impressions,0), views), judged in
docs/CRUSHING-IT-RECON.md — equivalent to this derivation for the static
formats; the equivalence tripwire retired with the board in 2026-07.)
"""
from __future__ import annotations

from typing import Optional

# The static formats whose effective views = impressions. ONE list — every SQL
# expression and Python helper below derives from it, and adding a string here
# changes what every views total on every surface MEANS. See the directive above.
STATIC_VIEW_FORMATS: tuple[str, ...] = (
    "INSTAGRAM_MEDIA",   # IG carousel + single-image ("Instagram- Carousel"/"- BSU")
    "FACEBOOK_POST",     # FB text/link/photo  ("Facebook- BSU"/"- Text Post")
    "THREADS_POST",      # Threads text/image
)


def effective_views_sql(metrics: str = "lm", posts: str = "p") -> str:
    """The SQL expression for effective views: A.I.R.'S VIEWS, with a fallback.

    ⚠️ REWRITTEN 2026-09-25. This used to be format-conditional — for formats in
    Pulse's own STATIC_VIEW_FORMATS list it took impressions INSTEAD of views —
    which reimplemented, locally and worse, a unification A.I.R. performs upstream.

    A.I.R. HAS ONE REACH METRIC AND IT IS `views`. From A.I.R.'s own CLAUDE.md:
    Threads, X and LinkedIn write impressions straight into the `views` column
    ("if `views` should be impressions (TH/X/LI all do this)"), and Facebook's
    `views` is `fb_reels_total_plays` for reels PLUS `post_media_view` for
    static. Measured 2026-09-25 over 60 days: `views` is non-zero on every post
    type on every platform — FB image 1,837/1,875 (mean 135,091), IG carousel
    121/121 (mean 409,505), FB text, IG image, YT short, TT video, all of it.
    A.I.R.'s `impressions` column is a MIRROR, not a second metric: it equals
    views on LI/X and is 0 elsewhere.

    So there is nothing here to derive. Take `views`; fall back to impressions
    ONLY when views is NULL — never when it is 0. A recorded zero is a
    measurement ("this post got no views"), not an absence, and substituting
    impressions for it would turn zero-honesty into a performance number.
    tests/web/test_sc_weekly.py caught exactly that on the first attempt here.
    A NULL now means one thing: a legacy Sprout-only row, from the shrinking
    population A.I.R. does not hold. No format list, because a Pulse-maintained list of
    "which formats are static" is a second taxonomy and second taxonomies drift.

    `posts` is still accepted so the ~8 call sites need no edit; it is unused.
    """
    return f"COALESCE({metrics}.views, {metrics}.impressions)"


def views_are_impressions_sql(metrics: str = "lm", posts: str = "p") -> str:
    """1 when the row's effective views ARE its impressions — i.e. the format is
    static AND impressions actually carried the value. Drives the UI marker."""
    return (f"(CASE WHEN {metrics}.views IS NULL "
            f"AND {metrics}.impressions IS NOT NULL THEN 1 ELSE 0 END)")


def effective_views_value(views: Optional[int], impressions: Optional[int],
                          post_format: Optional[str] = None) -> Optional[int]:
    """Python twin of effective_views_sql — identical semantics for code paths
    that already hold the values (e.g. the post-detail endpoint). `post_format`
    is accepted and ignored; the rule is no longer format-conditional."""
    return views if views is not None else impressions


def views_are_impressions_value(impressions: Optional[int],
                                post_format: Optional[str] = None,
                                views: Optional[int] = None) -> bool:
    """Python twin of views_are_impressions_sql — true only when the fallback
    actually fired. `post_format` is accepted and ignored."""
    return views is None and impressions is not None

"""Weekly Deck — TEAM-STATED conventions kept as config, not magic numbers.

Every value here is a convention the team stated (or wrote on their own hand-built
slides), not a derived threshold — change them only on the team's word, and expect the
deck's membership (never its arithmetic) to change when you do. The sentinel guard
(web/deck_sentinels.py) deliberately RESTATES the load-bearing values as literals; if
you change a value here, update the sentinel twin in the same commit or generation will
refuse (that's the guard working).
"""
from __future__ import annotations

# Benchmarks for the TOP-performing slides (first team feedback round, 2026-07-14 — and
# written verbatim on their own manual slides: "Top Performing in-feed (1M reach)" /
# "Top Performing REELs (800K reach)"): a post must have REACHED at least this many
# accounts to appear on a Top slide at all. The week's best post below benchmark stays
# off the slide — the deck shows an honest under-benchmark line ("No Reel reached the
# 800K benchmark this week — closest: …") instead of padding with sub-benchmark posts.
# BOTTOM slides are deliberately ungated (weakest-performer context; the believed-in
# views floor still governs Bottom Reels). Platforms without an entry are ungated —
# YouTube reports no reach at all, and the FB/LI calls have not stated benchmarks.
PERFORMER_BENCHMARKS: dict[str, dict[str, int]] = {
    "instagram": {
        "static_min_reach": 1_000_000,   # Top Performing In-Feed: >= 1M accounts reached
        "video_min_reach": 800_000,      # Top Performing Reels:   >= 800K accounts reached
    },
}

# Bottom-performer THRESHOLDS (team decision 2026-08-03, owner-confirmed): on the
# platforms listed here the BOTTOM lists are membership-by-threshold — ANY post whose
# MEASURED accounts-reached sits below the bar is a bottom performer — replacing the
# position-based "weakest of the remainder after the notional top-5" rule (which emptied
# the Bottom slide whenever the weekly cohort was <= PERFORMER_N: the 2026-W31 empty
# BOTTOM-IN-FEED slide, docs/ig-deck-qa-2026-08-03/). Weakest first, display capped at
# PERFORMER_N; a post DISPLAYED as a Top performer never repeats on the Bottom list; a
# reach-gap post (reach NULL/0) is a data gap, not a measured sub-bar reach, and never
# qualifies on the strength of a gap; the Bottom-Reel believed-in views floor
# (web/deck.py BOTTOM_REEL_MIN_VIEWS) still applies on top of the bar.
# The bars deliberately EQUAL the Top benchmarks above, so every measured post is either
# at/above the bar (Top territory) or below it (Bottom territory). Platforms absent here
# keep the position-based rule byte-identically — YouTube and LinkedIn were measured
# unchanged before shipping (docs/ig-bottom-threshold-2026-08-03/).
BOTTOM_REACH_THRESHOLDS: dict[str, dict[str, int]] = {
    "instagram": {
        "static_below_reach": 1_000_000,  # Bottom In-Feed: any post under 1M accounts reached
        "video_below_reach": 800_000,     # Bottom Reels:   any reel under 800K accounts reached
    },
}

# How many bottom performers the SLIDE renders per format on bottom-threshold platforms
# (deck consumer's ask, julia.fenn 2026-08-03, owner-confirmed: "2 instead of one
# post, when there are more than one"). Card 1 = the template's own bot1 slot; card 2 is
# built at generate time by web/deck_bottom_pair.py — only when a second bottom EXISTS
# (an absent second card is absent, never a placeholder). The honest under-bar note in
# web/deck.py states this rendered count, so keep the two in the same commit if it ever
# changes. Position-mode platforms (no entry above) render their single bot1 slot as
# always and never read this.
RENDERED_BOTTOM_CARDS = 2


def benchmark_label(n: int) -> str:
    """The team's spoken form of a benchmark ("1M", "800K") — compact, no trailing .0."""
    if n >= 1_000_000:
        s = f"{n / 1_000_000:.1f}".rstrip("0").rstrip(".")
        return f"{s}M"
    if n >= 1_000:
        return f"{n // 1_000}K"
    return str(n)

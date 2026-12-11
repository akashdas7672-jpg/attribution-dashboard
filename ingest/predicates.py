"""SQL predicates shared across the ingest and web layers. NO imports.

🔴 THIS MODULE HAS NO DEPENDENCIES ON PURPOSE. The definition of "this ticket
has no post yet" existed FOUR times — title_candidates, backfill_content,
crosspost_backfill and funnel — in two alias forms. Collapsing it into
title_candidates failed immediately with a circular import
(title_candidates -> candidates -> backfill_content -> title_candidates), which
is the clearest possible signal that a shared primitive does not belong in a
module that already sits mid-graph.

A leaf module every layer can import is the only place a definition like this
can live without the import graph deciding who gets to share it.
"""
from __future__ import annotations


def unlinked_sql(alias: str = "content") -> str:
    """THE definition of "this ticket has no post yet", for any table alias.

    An audit on 2026-10-03 confirmed the four copies had not yet diverged
    semantically: only clickup-sourced posts attach to clickup/main tickets
    (899 rows, 892 tickets) and ZERO tickets were wrongly excluded. But four
    copies means a future change — adding `AND p.source = 'clickup'`, say —
    lands in three places and is silently missed in the fourth, and the fourth
    is web/funnel, which renders the population the operator SEES. The UI
    disagreeing with the matcher about what "unlinked" means is the drift that
    matters most here.
    """
    return f"NOT EXISTS (SELECT 1 FROM posts p WHERE p.content_id = {alias}.content_id)"


def linked_sql(alias: str = "content") -> str:
    """The exact inverse: the ticket carries a HUMAN-confirmed post.

    `source = 'clickup'` is the discriminator, not mere presence in `posts` —
    that table is the candidate CORPUS (101,292 A.I.R. rows and 36,205 Sprout
    rows beside 895 real links on 2026-10-03), and reading presence as a link
    emptied the entire review queue once already.
    """
    return (f"EXISTS (SELECT 1 FROM posts p WHERE p.content_id = {alias}.content_id "
            f"AND p.source = 'clickup' AND p.permalink IS NOT NULL)")


# The platform labels the matcher can act on. Lives HERE, with the expression
# that reads them, so the allowlist and the precedence rule cannot drift apart.
#
# 🔴 youtube / tiktok / linkedin ADMITTED 2026-10-05, and the reason the old
# comment gave for excluding them was simply no longer true. It read: "real
# platforms and deliberately OUT of scope — the matcher has no corpus side for
# them yet". That was written when the matcher read a LOCAL posts table. It now
# asks A.I.R., which carries all three — measured in the scoped portfolio:
#
#     youtube  10,298 posts      tiktok  11,360 posts      linkedin  2,481 posts
#
# and matcher/air_client.PLATFORM_CODE already had YT / TT / LI, so scoping a
# ticket to its own platform worked the whole time. The exclusion was costing 27
# complete tickets (youtube 17, tiktok 6, linkedin 4) their entire chance at a
# match — they failed matchable_platform_sql and left the population before any
# count, which is also why a platform breakdown taken through
# matchable_orphan_where reported they did not exist.
#
# ⚠️ threads and x are NOT added. A.I.R. has corpora for both (threads 25,143,
# x 6,298 in the portfolio) and PLATFORM_CODE can scope them, but ZERO complete
# tickets carry either label, so admitting them changes nothing today and would
# be a guess about tickets that do not exist. Add them when one does.
#
# ⚠️ 'international fv' is NOT a platform — it is a TEAM, and it sits in
# content.platform on 9 tickets. It stays out BY DESIGN: eff_platform_sql falls
# through to title_platform for those, which is the behaviour
# tests/ingest/test_eff_platform_precedence pins.
MATCHABLE_PLATFORMS = ("instagram", "facebook", "podcast", "article", "substack",
                       "youtube", "tiktok", "linkedin")


def eff_platform_sql(alias: str = "") -> str:
    """The ticket's effective platform: the first VALID label of
    (title_platform, platform), lowercased, else ''.

    🔴 TITLE_PLATFORM COMES FIRST, AND THAT ORDER IS MEASURED. Where the two
    columns disagree and a human had linked a post, `title_platform` is right
    and `platform` is wrong — 2-0, with no case the other way:

        clickup:86e3cnpre   platform=tiktok  title_platform=instagram  -> instagram
        clickup:86e383x1p   platform=tiktok  title_platform=instagram  -> instagram

    The mechanism matches the evidence. `title_platform` is PARSED from what the
    editor wrote on the ticket ("[IG REEL]"), while `content.platform` is a
    ClickUp field that also carries values which are not platforms at all —
    'international fv' sits in it on 9 tickets. A column that holds team names is
    not the one to trust for a platform.

    ⚠️ THIS ORDER ONLY STARTED MATTERING ON 2026-10-05. Before youtube/tiktok/
    linkedin joined MATCHABLE_PLATFORMS, `platform='tiktok'` was not a valid
    label, so those two tickets fell through to `title_platform` by accident and
    got the right answer. Admitting tiktok would have made the wrong column win
    and mis-scoped both — caught by
    tests/ingest/test_eff_platform_precedence, which pinned the instagram
    outcome. The flip affects 6 complete tickets in total: those 2, plus 4 where
    platform=instagram / title_platform=facebook and there is no ground truth
    either way.

    HISTORY, kept because it explains the shape. This was once
    `LOWER(COALESCE(platform, title_platform))`, written twice
    (matchable_orphan_where and TICKET_PROJECTION). A bad value in `platform`
    OVERRODE a correct `title_platform` and the allowlist check then excluded the
    ticket from matching entirely: 9 tickets, 4 of them complete-and-unlinked,
    invisible to the matcher despite saying "[IG Reel]" on the tin. Preferring
    the first VALID label fixed the exclusion; preferring title_platform among
    the valid ones fixes the precedence.

    A ticket with NO valid label in either column returns '' —
    matchable_platform_sql admits that case separately, because unknown is not
    wrong and the matcher can work from title text alone.
    """
    pre = f"{alias}." if alias else ""
    vlist = ", ".join("'" + v + "'" for v in MATCHABLE_PLATFORMS)
    return (f"LOWER(CASE WHEN LOWER(COALESCE({pre}title_platform, '')) IN ({vlist}) "
            f"THEN {pre}title_platform "
            f"WHEN LOWER(COALESCE({pre}platform, '')) IN ({vlist}) "
            f"THEN {pre}platform ELSE '' END)")


def matchable_platform_sql(alias: str = "") -> str:
    """Is this ticket's platform one the matcher can act on?

    🔴 THE EMPTY CASE IS ADMITTED ON PURPOSE. The original allowlist was
    `LOWER(COALESCE(platform, title_platform, '')) IN (destinations + types + '')`
    — note the '' member. A ticket with NO platform at all is still matchable:
    the matcher can work from title text alone, and 'unknown' is not 'wrong'.

    Tightening this to `eff_platform_sql() <> ''` silently dropped those tickets
    from the pool on 2026-10-03. tests/ingest/test_podcast_destinations caught it
    ("no-platform ticket is an orphan"), which is the only reason it did not
    ship as a quiet coverage loss.

    So: matchable when a VALID label is present, OR when neither column says
    anything. Excluded only when a column asserts something the matcher cannot
    act on — 'youtube' (real, out of scope) or 'international fv' (a team).
    """
    pre = f"{alias}." if alias else ""
    return (f"({eff_platform_sql(alias)} <> '' "
            f"OR (COALESCE({pre}platform, '') = '' "
            f"AND COALESCE({pre}title_platform, '') = ''))")


# ---------------------------------------------------------------------------
# SUGGESTION LIFECYCLE. One vocabulary, because five modules were spelling it
# out independently: web/exclusivity kept its own HELD/PENDING/SUPERSEDED/
# MOVABLE, and web/funnel, web/canary, web/suggestions and matcher/suggest_links
# each hand-wrote status = 'pending' / band = 'suggested'.
#
# These are not interchangeable strings; they are a STATE MACHINE:
#
#   pending     the ONE pairing a reviewer is being asked about
#   held        kept behind a better claim — the re-route path, not discarded
#   affirmed    a human linked it. Never moved by any automated pass.
#   rejected    a human said no. Never moved by any automated pass.
#   superseded  retired by the system (ticket resolved, post claimed, re-scored)
#
# `held` was added on 2026-10-03. It is exactly the kind of addition that breaks
# five hand-written copies at once: anything asking "is this visible?" with
# `status = 'pending'` happened to stay correct, while anything asking "is this
# still awaiting a human?" silently stopped counting held rows — which is what
# turned a passing invariant into a false one in test_suggest_links.
# ---------------------------------------------------------------------------
PENDING = "pending"
HELD = "held"
AFFIRMED = "affirmed"
REJECTED = "rejected"
SUPERSEDED = "superseded"

#: Shown to a reviewer right now.
VISIBLE_STATUSES = (PENDING,)
#: Awaiting a human verdict — visible OR queued behind a better claim. Use this
#: whenever the question is "is there work left here?", never VISIBLE_STATUSES.
AWAITING_STATUSES = (PENDING, HELD)
#: A human decided. NOTHING automated may move these.
HUMAN_STATUSES = (AFFIRMED, REJECTED)

#: A.I.R.'s own band names, carried verbatim. `suggested` is at or above its
#: calibrated bar; `review` is below it. These are A.I.R.'s cuts, never ours.
BAND_SUGGESTED = "suggested"
BAND_REVIEW = "review"
# 🔴 THE TIER THAT EXISTS SO THE TRUTH IS NEVER DELETED.
#
# suggested/review are A.I.R.'s OWN cuts of p_approve (tau / is_candidate) and
# that does not change. `considered` is OURS, and it is not a confidence claim:
# it means "A.I.R. scored this post, ranked it, and placed it below its own
# evidence bar — and we KEPT it anyway so a reviewer can still reach it".
#
# WHY. scan_ticket used to DISCARD every candidate whose band was None. Measured
# over 832 confirmed pairs on 2026-10-04, that discard was the single largest
# source of error in the whole matcher:
#
#     the human's post was reachable at all      46.4%  ->  72.7%
#     ...and was the top-ranked candidate        40.9%  ->  43.4%
#
# It cost 219 tickets their correct answer, and removing it does not trade
# accuracy for recall — rank-1 ACCURACY ROSE. There were tickets where the true
# post was A.I.R.'s rank-1 result and we deleted it because p_approve < tau and
# is_candidate was false.
#
# The UI filters on suggested/review, so `considered` rows are reachable per
# ticket without entering either default tab.
BAND_CONSIDERED = "considered"
BANDS = (BAND_SUGGESTED, BAND_REVIEW, BAND_CONSIDERED)
# The two bands a reviewer's default queue is built from.
BANDS_DEFAULT_QUEUE = (BAND_SUGGESTED, BAND_REVIEW)


def _in(col: str, values) -> str:
    return f"{col} IN ({', '.join(chr(39) + v + chr(39) for v in values)})"


def visible_sql(alias: str = "s") -> str:
    """Rows a reviewer is being shown."""
    return _in(f"{alias}.status", VISIBLE_STATUSES)



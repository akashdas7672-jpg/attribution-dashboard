"""The full multi-platform weekly deck — LinkedIn + Threads + X, assembled as one.

The source deck (Google Slides `1rGF1w3Q…4boE`, titled "FounderHQ — linkedin (Plus threads,
X & Substack!)") is ONE weekly deck covering four platforms. `web/deck_linkedin.py` and
`web/deck_threads_x.py` each build their own section; this module is the seam that makes
them one deck: one week resolution, one merged token set, and ONE generated template spec.

WHY A SEAM RATHER THAN A MERGE. The two sections have genuinely different shapes — LinkedIn
has a six-way format split, a fold marker, articles and a timing slide; Threads and X have no
format signal at all and one usable metric between them. Folding them into a single module
would mean a pile of `if platform ==` branches over conventions that are not shared. Keeping
them apart and composing here means each section's honesty rules stay legible where they are
enforced, and this file's only job is to guarantee the two cannot disagree.

WHAT THIS MODULE GUARANTEES

1. ONE WEEK. Both sections resolve their default week with identical logic, but resolving it
   twice invites the day they diverge. The week is resolved ONCE here and passed to both,
   and the result is ASSERTED equal — a deck whose LinkedIn slides describe one week and
   whose X slides describe another would be wrong in a way no reader could see.

2. ONE TOKEN NAMESPACE. The merged token set is exactly the generated spec's token set —
   asserted both ways, so a token the assembler fills but the spec omits (it would never get
   a box in the template, and its number would silently vanish) and a token the spec declares
   but the assembler cannot fill (it would render a literal `{{token}}` on a slide) are both
   build failures rather than render-time surprises.

3. COVERAGE IS STATED, NOT INFERRED. The deck covers three of the source deck's four
   platforms. Substack has ZERO rows in Pulse — one ClickUp-sourced ticket carrying a
   founderhq.substack.com link, no metrics, no ingest, no API. There is nothing to abstain
   *from*, so the deck states its own coverage on the title slide rather than leaving a
   reader to notice the absence. See `docs/deck-threads-x-2026-07-27/recon.md` §2 and
   `docs/linkedin-family-deck-recon-2026-07-26/recon.md` §Substack.

WHAT IS DELIBERATELY NOT HERE. The source deck's SUBSTACK GROWTH slide (followers) — no
source exists. Its TOP ARTICLES slides are NOT missing: recon settled them as LinkedIn
newsletter articles, not Substack, and they are already the LinkedIn section's `articles`
slide, which renders in-feed distribution and states that article PAGE VIEWS are a metric we
do not hold.
"""
from __future__ import annotations

from web.deck import deck_today

from datetime import date
from typing import Any, Optional

from web import deck_back_catalog as bc
from web import deck_linkedin as li
from web import deck_threads_x as tx

# The source deck's own title, minus the platform we cannot source.
DECK_TITLE = "FounderHQ — LinkedIn (plus Threads & X)"
PLATFORM_LINE = "LinkedIn · Threads · X"

# LinkedIn's section carries its own title slide ("LinkedIn Weekly"), which is correct for a
# LinkedIn-only deck and wrong for this one. The full deck supersedes it with its own title
# slide, and these two tokens are dropped from the merged set. Declared as a constant rather
# than filtered by prefix so the exclusion is explicit, auditable and testable — a silently
# dropped token is exactly the failure mode guarantee 2 exists to prevent.
SUPERSEDED_TOKENS = frozenset({"li_deck_title", "li_week_range"})

EM = li.EM

TITLE_SLIDE: dict[str, Any] = {
    "id": "title", "title": "Title",
    "source_module": "web/deck_full.py",
    "tokens": [
        ("deck_title", "DECK_TITLE — constant", "n/a (constant)"),
        ("deck_week_range", "deck.fmt_range(week_start, week_end)", "n/a (always present)"),
        ("deck_platforms", "PLATFORM_LINE — constant", "n/a (constant)"),
        ("deck_coverage", "deck_threads_x.COVERAGE_STATEMENT — REQUIRED; names the platforms "
                          "this deck covers AND the one it does not",
         "never absent; this token is what stops a three-platform deck reading as four"),
    ],
}

# Section order follows the source deck: cross-platform overview, X, Threads, then the
# LinkedIn block. Each entry names the module its slides (and their honesty rules) come from.
#
# `owner` holds the MODULE, not a copy of its SLIDE_SPEC. A snapshot taken at import time
# would keep composing the list that existed then — so a slide added to a section could be
# missing from the generated spec while the assembler still filled its tokens, which is
# precisely the drift guarantee 2 exists to prevent. Read live, every call.
SECTIONS: list[dict[str, Any]] = [
    {"name": "Threads & X", "module": "web/deck_threads_x.py", "owner": tx,
     "skip": frozenset()},
    {"name": "LinkedIn", "module": "web/deck_linkedin.py", "owner": li,
     # LinkedIn slide 1 is its own title slide — superseded by TITLE_SLIDE above.
     "skip": frozenset({"title"})},
    # The back-catalogue figure is CROSS-PLATFORM (one slide, all three), so it is its own
    # section rather than a slide inside one of the others. It closes the deck deliberately:
    # it is the deck's one DERIVED quantity, and a derived floor should be read after the
    # measured numbers it is derived from, not before them.
    {"name": "Back catalogue", "module": "web/deck_back_catalog.py", "owner": bc,
     "skip": frozenset()},
]


def slide_plan() -> list[dict[str, Any]]:
    """The full deck's slides in order, renumbered 1..N across sections."""
    plan: list[dict[str, Any]] = [
        {"n": 1, "section": "Deck", "module": TITLE_SLIDE["source_module"],
         "id": TITLE_SLIDE["id"], "title": TITLE_SLIDE["title"], "owner": None,
         "spec_slide": TITLE_SLIDE, "local_n": None}
    ]
    n = 2
    for sec in SECTIONS:
        for sl in sec["owner"].SLIDE_SPEC:          # read LIVE — see the SECTIONS comment
            if sl["id"] in sec["skip"]:
                continue
            plan.append({"n": n, "section": sec["name"], "module": sec["module"],
                         "id": sl["id"], "title": sl["title"], "owner": sec["owner"],
                         "spec_slide": sl, "local_n": sl["n"]})
            n += 1
    return plan


def _slide_tokens(sl: dict[str, Any], owner) -> list[dict[str, str]]:
    """Concrete tokens for one slide, expanded by that slide's own repeat rules.

    Expansion is delegated to the owning module's `token_spec()` wherever there is one, so
    the repeat semantics (performer slots vs trend rows vs metric columns differ between the
    two sections) are never re-implemented here and cannot drift.
    """
    if owner is None:                                   # the deck's own title slide
        return [{"token": t, "source": s, "absent_form": a} for t, s, a in sl["tokens"]]
    return [{"token": r["token"], "source": r["source"], "absent_form": r["absent_form"]}
            for r in owner.token_spec() if r["slide_id"] == sl["id"]]


def token_spec() -> list[dict[str, Any]]:
    """One row per CONCRETE token in the whole deck, in slide order."""
    out: list[dict[str, Any]] = []
    for p in slide_plan():
        for r in _slide_tokens(p["spec_slide"], p["owner"]):
            if r["token"] in SUPERSEDED_TOKENS:
                continue
            out.append({"slide": p["n"], "section": p["section"], "module": p["module"],
                        "slide_id": p["id"], "slide_title": p["title"], **r})
    return out


def assemble(conn, api, deck, week: Optional[str] = None) -> dict[str, Any]:
    """The whole deck as data: both sections, one week, one merged token set."""
    from web.deck_generate import fmt_range  # noqa: PLC0415 — one number voice, single source

    # ---- guarantee 1: resolve the week ONCE, then pass it to both sections ---- #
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

    li_sec = li.assemble(conn, api, deck, wk)
    tx_sec = tx.assemble(conn, api, deck, wk)
    bc_sec = bc.assemble(conn, api, deck, wk)
    weeks_seen = {"LinkedIn": li_sec["week"], "Threads/X": tx_sec["week"],
                  "Back catalogue": bc_sec["week"]}
    if len(set(weeks_seen.values())) > 1:
        raise AssertionError(
            f"deck sections disagree about the week: {weeks_seen} — a deck whose slides "
            f"describe different weeks would be wrong in a way no reader could see.")

    S, E = deck._week_bounds(li_sec["week"])

    # ---- guarantee 2: one namespace, no silent collisions ---- #
    li_tokens = {k: v for k, v in li_sec["tokens"].items() if k not in SUPERSEDED_TOKENS}
    # Checked PAIRWISE across every section, not just the first two: a three-way merge where
    # only one pair is compared leaves the other two free to collide silently.
    named = [("LinkedIn", li_tokens), ("Threads/X", tx_sec["tokens"]),
             ("Back catalogue", bc_sec["tokens"])]
    for i, (an, a) in enumerate(named):
        for bn, b in named[i + 1:]:
            clash = sorted(set(a) & set(b))
            if clash:
                raise AssertionError(
                    f"token name collision between deck sections {an} and {bn}: {clash} — "
                    f"one section's value would silently overwrite the other's on the slide.")

    tokens: dict[str, str] = {
        "deck_title": DECK_TITLE,
        "deck_week_range": fmt_range(S, E),
        "deck_platforms": PLATFORM_LINE,
        "deck_coverage": tx.COVERAGE_STATEMENT,
        **li_tokens,
        **tx_sec["tokens"],
        **bc_sec["tokens"],
    }

    declared = {r["token"] for r in token_spec()}
    missing = sorted(declared - set(tokens))
    extra = sorted(set(tokens) - declared)
    if missing or extra:
        raise AssertionError(
            f"spec/assembler drift — declared-but-unfilled: {missing[:8]}; "
            f"filled-but-undeclared: {extra[:8]}. The spec is generated from the same "
            f"structure the assembler fills, so this means one of them was edited alone.")

    return {
        "deck": "full",
        "title": DECK_TITLE,
        "platforms": ["linkedin", "threads", "x"],
        "coverage_statement": tx.COVERAGE_STATEMENT,
        "week": li_sec["week"], "week_start": S, "week_end": E,
        "week_range": fmt_range(S, E),
        "default_week": default_week,
        "weeks": selectable,
        "slides": slide_plan(),
        "sections": {"linkedin": li_sec, "threads_x": tx_sec, "back_catalogue": bc_sec},
        "notes": li_sec["notes"] + tx_sec["notes"] + bc_sec["notes"],
        "warnings": li_sec["warnings"] + tx_sec["warnings"] + bc_sec["warnings"],
        "tokens": tokens,
    }


def spec_markdown() -> str:
    """The ONE full-deck template spec, generated from the same structures the assembler
    fills — regenerate with `python -m web.deck_full spec`, never hand-edit."""
    plan = slide_plan()
    rows = token_spec()
    by_section: dict[str, int] = {}
    for p in plan:
        by_section[p["section"]] = by_section.get(p["section"], 0) + 1

    out = [
        "# Weekly deck — full template spec (LinkedIn + Threads + X)",
        "",
        f"**{len(plan)} slides, {len(rows)} tokens.** Generated from "
        "`web/deck_full.py:slide_plan()`, which composes `web/deck_threads_x.py:SLIDE_SPEC`, "
        "`web/deck_linkedin.py:SLIDE_SPEC` and `web/deck_back_catalog.py:SLIDE_SPEC` — the "
        "same structures `deck_full.assemble()` fills. Regenerate with "
        "`python -m web.deck_full spec`; never hand-edit.",
        "",
        "## What this deck covers",
        "",
        tx.COVERAGE_STATEMENT,
        "",
        "The source deck (`FounderHQ — linkedin (Plus threads, X & Substack!)`) carries a "
        "SUBSTACK GROWTH slide. It has no counterpart here and no token: Substack has zero "
        "rows in Pulse — one ClickUp-sourced ticket carrying a `founderhq.substack.com` link, "
        "with no metrics — so there is no source to abstain from. Its **TOP ARTICLES** slides "
        "are NOT missing: recon settled them as **LinkedIn newsletter articles**, not "
        "Substack, and they are slide "
        f"{next(p['n'] for p in plan if p['id'] == 'articles')} below, which renders in-feed "
        "distribution and states that article *page views* are a metric we do not hold.",
        "",
        "## How to read the absent form",
        "",
        "Every token is filled by `assemble()`. `replaceAllText` substitutes all of them, so "
        "a token the data cannot fill renders its ABSENT FORM — never a literal `{{token}}` "
        "and never a fabricated 0. The absent form is a contract with whoever builds the "
        f"template: a box whose absent form is a sentence needs room for a sentence, and `{EM}` "
        "means an em dash, never 0 and never a blank that reads as zero.",
        "",
        "Tokens described as **REQUIRED** always render text. They are the ones carrying a "
        "grain, a scope, an exclusion or a coverage statement — the sentences that stop a "
        "number being read as something it is not. A template that drops one of those boxes "
        "to save space changes what the deck claims.",
        "",
        "## Slides",
        "",
        "| # | section | slide | source module | tokens |",
        "|---|---|---|---|---|",
    ]
    for p in plan:
        k = sum(1 for r in rows if r["slide"] == p["n"])
        out.append(f"| {p['n']} | {p['section']} | {p['title']} | `{p['module']}` | {k} |")
    out.append("")

    section = None
    for p in plan:
        if p["section"] != section:
            section = p["section"]
            out += [f"## Section — {section}", ""]
        out += [f"### Slide {p['n']} — {p['title']}", "",
                f"Source: `{p['module']}`"
                + (f" (section-local slide {p['local_n']})" if p["local_n"] else ""), "",
                "| token | source | absent form |", "|---|---|---|"]
        for r in rows:
            if r["slide"] == p["n"]:
                out.append(f"| `{{{{{r['token']}}}}}` | {r['source']} | {r['absent_form']} |")
        out.append("")
    return "\n".join(out)


if __name__ == "__main__":
    import sys as _sys
    if len(_sys.argv) > 1 and _sys.argv[1] == "spec":
        print(spec_markdown())
    else:
        print("usage: python -m web.deck_full spec")

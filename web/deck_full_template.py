"""The full deck's Google Slides MASTER TEMPLATE — built programmatically from the spec.

WHY THIS FILE EXISTS. `web/deck_full.py` guarantees that the assembler and the generated spec
carry exactly the same 376 tokens. That guarantee stops at the Slides file: a template built by
hand can still omit a box, and an omitted box is the failure the whole deck-honesty design is
built to prevent — a REQUIRED sentence that silently does not ship changes what the deck claims
without changing a number on it. So the template is not drawn by hand. It is GENERATED from
`deck_full.token_spec()`, and `_assert_covers_spec()` refuses to emit a template whose slot set
differs from the spec's token set in either direction.

WHAT IT LOOKS LIKE — and why. The design is read off the deck the team already sees weekly:
the Archive VX source (`1rGF1w3Q…4boE`, "Linkedin Meeting", 981 slides, newest week first),
measured 2026-07-27 via presentations.get. Everything in PALETTE and GEOMETRY below is that
deck's own value, not a choice made here:

    page              720 x 405 pt   (9144000 x 5143500 EMU — Slides' own default 16:9)
    slide background  #EEEEEE        (its master's LIGHT2)
    body text         #595959        (its master's DARK2)
    slide title       Bebas Neue 36 bold #EE3433, box at (49, -5, 524, 58)
    title-slide red   #EE413E        (its slide-1 wordmark is a different red from its headers)
    rule              0.75pt black, from x=26 at y=41.4, 666pt wide, under every title

Its weekly block runs title / overview / TOP tweets / TOP Threads / SUBSTACK GROWTH / TOP
ARTICLES / Linkedin weekly overview / Top BSU / Top TEXT / Top videos / bottom / 10 week average
/ Weekly numbers. Our 15 slides are that order minus SUBSTACK GROWTH (no source — see
`deck_full`'s docstring), so SLIDE_TITLES below reuses its exact words wherever it has them.

WHERE IT HAS NO EQUIVALENT, WE EXTEND RATHER THAN IMPORT. The source deck carries its numbers
as pasted SCREENSHOTS — it contains zero tables in its most recent 60 slides. Our trend grids,
disclosure lines and honest-state forms therefore have no counterpart to copy, so they are built
from the same three primitives the source does use (Bebas Neue red for a figure, Arial #595959
for a sentence, a hairline rule to separate) rather than borrowing another deck's look.

THE FIT GUARANTEE. The Slides API cannot enable shrink-on-overflow (autofit is settable to NONE
only — the same wall `deck_generate` documents), and text that overruns a box in Slides SPILLS
rather than clipping. So fit is guaranteed here, at build time, by measurement: `fit_violations()`
sizes every slot against the longest string that slot can actually render — the longest LIVE
value over every selectable week, and the declared ABSENT form, whichever is longer. A slot whose
absent form is a sentence gets room for a sentence, which is precisely the contract the spec's
"how to read the absent form" section states.
"""
from __future__ import annotations

import math
import os
from typing import Any, Optional

from web import deck_full

# --------------------------------------------------------------------------- #
# Palette + geometry — every value measured off the Archive VX source deck
# --------------------------------------------------------------------------- #
BG = (0.93333334, 0.93333334, 0.93333334)        # #EEEEEE — its LIGHT2 slide background
BODY = (0.34901962, 0.34901962, 0.34901962)      # #595959 — its DARK2 body text
INK = (0.0, 0.0, 0.0)                            # #000000 — its DARK1 (the rule, the date line)
TITLE_RED = (0.93333334, 0.20392157, 0.2)        # #EE3433 — its 36pt slide headers
WORDMARK_RED = (0.93333334, 0.25490198, 0.24313726)  # #EE413E — its slide-1 wordmark only
DIM = (0.65, 0.65, 0.65)                         # the fold marker; see slide 9
GRID = (0.8, 0.8, 0.8)                           # the trend grids' row rules

DISPLAY_FONT = "Bebas Neue"                      # its headers, wordmark and figures
BODY_FONT = "Arial"                              # its sentences

CANVAS_W, CANVAS_H = 720.0, 405.0
MARGIN_X = 26.0
CONTENT_W = 668.0                                # 26 -> 694, the source's own text column
TITLE_BOX = (49.0, -5.0, 524.0, 58.0)            # its title box, exactly
TITLE_PT = 36
RULE_Y, RULE_X, RULE_W, RULE_PT = 41.4, 26.0, 666.0, 0.75
CONTENT_TOP = 52.0

# The fit model. Shared with deck_generate's _FIT_CHAR_RATIO so the two surfaces that must
# guarantee text fits a Slides box do it with ONE glyph model rather than two that can drift.
# Conservative on purpose: over-estimating width can only ever reserve too much room.
FIT_CHAR_RATIO = 0.58
FIT_LEADING = 1.2

TOP_N = 3
TREND_ROWS = 11                                  # 10 trailing weeks + the selected week

# Ranked posts run in THREE COLUMNS, not three stacked rows. Measured 2026-07-27 over all 12
# selectable weeks, the longest caption this deck renders is 1,191 characters (a slide-9
# beyond-the-fold tail; the longest plain caption is 1,061). A stacked row gives a caption
# ~566x32pt — about 220 characters at 9pt — so the real values would have overrun the box by
# 5x, and Slides SPILLS rather than clipping. Three columns give each caption ~215x176pt,
# which is 2.3x the area, and lands the worst measured case at a readable 7pt instead of the
# ~5pt a stacked row would have needed. See fit_violations() and shrink_plan().
COL_GAP = 11.0
COL_W = (CONTENT_W - 2 * COL_GAP) / 3
COL_X = (MARGIN_X, MARGIN_X + COL_W + COL_GAP, MARGIN_X + 2 * (COL_W + COL_GAP))

# Generate-time shrink, the same pattern deck_generate._fit_pt uses on the IG deck: the API
# cannot autofit, so the size that fits is COMPUTED and applied as an explicit override.
# FIT_MIN_PT is a readability floor, not a rendering one — below it text is present but not
# legible, so a value that still does not fit is TRUNCATED with a visible mark instead. A
# truncation is a claim about the deck ("there was more"), which is why it is never silent.
FIT_MIN_PT = 6.5
FIT_STEP = 0.5

# A permalink is 54-67 characters (measured), which is two lines in a 215pt column at 7pt.
# Sized for two so the URL is never the thing that triggers a shrink — a link that renders
# smaller than the one beside it reads as a different KIND of link.
LINK_H = 18.0


# --------------------------------------------------------------------------- #
# The layout DSL — a slot is one token's box, and its box is its fit contract
# --------------------------------------------------------------------------- #
def _box(text: str, x: float, y: float, w: float, h: float, pt: float, *,
         font: str = BODY_FONT, color: tuple = BODY, bold: bool = False,
         italic: bool = False, align: str = "START", token: Optional[str] = None) -> dict:
    """One text box. `token` set => the box IS that token's slot (and its fit contract)."""
    return {"kind": "box", "text": text, "token": token, "x": x, "y": y, "w": w, "h": h,
            "pt": pt, "font": font, "color": color, "bold": bold, "italic": italic,
            "align": align}


def _slot(token: str, x: float, y: float, w: float, h: float, pt: float, **kw) -> dict:
    """A box holding exactly one token — the shape every value lands in."""
    return _box("{{" + token + "}}", x, y, w, h, pt, token=token, **kw)


def _label(text: str, x: float, y: float, w: float, h: float = 12.0,
           pt: float = 8.0, **kw) -> dict:
    """Static furniture — a column name, a stat caption. Carries no token."""
    kw.setdefault("bold", True)
    return _box(text, x, y, w, h, pt, **kw)


def _figure(token: str, x: float, y: float, w: float, h: float, pt: float = 22.0) -> dict:
    """A headline number, in the source deck's own figure voice (Bebas Neue, red)."""
    return _slot(token, x, y, w, h, pt, font=DISPLAY_FONT, color=TITLE_RED)


def _sentence(token: str, x: float, y: float, w: float, h: float, pt: float = 9.0,
              **kw) -> dict:
    """A disclosure line — a grain, a scope, an exclusion, a coverage statement."""
    return _slot(token, x, y, w, h, pt, **kw)


def _trend_table(prefix: str, metrics: tuple[str, ...], *, y: float, label_w: float,
                 pt: float = 8.0, header_pt: float = 7.5) -> dict:
    """The post-level trend grid as a REAL table: 1 header + 11 week rows + avg + diff.

    A table rather than a grid of free boxes because the columns must stay aligned as values
    change width, and because presentations.get reads a table back CELL BY CELL — which is what
    makes all 11 rows digit-verifiable at first render rather than eyeballed.
    """
    cols = 1 + len(metrics)
    metric_w = (CONTENT_W - label_w) / len(metrics)
    cells: list[dict] = []

    # Header row: a static corner, then one token per metric (the token carries the GRAIN,
    # which is the whole reason these headers are tokens and not literals).
    cells.append({"r": 0, "c": 0, "text": "Week", "bold": True, "pt": header_pt})
    for ci, m in enumerate(metrics, start=1):
        cells.append({"r": 0, "c": ci, "text": "{{" + f"{prefix}_h_{m}" + "}}",
                      "token": f"{prefix}_h_{m}", "bold": True, "pt": header_pt,
                      "align": "END"})

    for i in range(1, TREND_ROWS + 1):
        cells.append({"r": i, "c": 0, "text": "{{" + f"{prefix}_w{i}_label" + "}}",
                      "token": f"{prefix}_w{i}_label", "pt": pt})
        for ci, m in enumerate(metrics, start=1):
            tok = f"{prefix}_w{i}_{m}"
            cells.append({"r": i, "c": ci, "text": "{{" + tok + "}}", "token": tok,
                          "pt": pt, "align": "END"})

    for ri, (kind, lab) in enumerate((("avg", "10-wk avg"), ("diff", "vs. avg")),
                                     start=TREND_ROWS + 1):
        cells.append({"r": ri, "c": 0, "text": lab, "bold": True, "pt": pt})
        for ci, m in enumerate(metrics, start=1):
            tok = f"{prefix}_{kind}_{m}"
            cells.append({"r": ri, "c": ci, "text": "{{" + tok + "}}", "token": tok,
                          "pt": pt, "bold": True, "align": "END"})

    return {"kind": "table", "x": MARGIN_X, "y": y, "rows": TREND_ROWS + 3, "cols": cols,
            "col_w": [label_w] + [metric_w] * len(metrics), "cells": cells,
            "header_pt": header_pt, "pt": pt}


# --------------------------------------------------------------------------- #
# The 15 slides
# --------------------------------------------------------------------------- #
def _top_posts_slide(pre: str) -> list[dict]:
    """TOP tweets / TOP Threads — identical shape, different prefix.

    Order on the slide is the order the spec's REQUIRED rows demand: what ranked (rank_basis),
    over what population (scope), minus what (exclusion) — THEN the ranking. A reader who stops
    after the first figure has already been told what the figure is.

    The empty state sits ABOVE the three columns rather than over them: on a week with nothing
    rankable the columns still render their absent forms ("—", "(no caption)"), and an overlay
    would hide exactly the forms that say why the columns are bare.
    """
    els = [
        # 21pt = two lines: X's rank_basis runs to 186 characters, because it has to name
        # BOTH what ranked and the three metrics that do not exist to rank by.
        _sentence(f"{pre}_rank_basis", MARGIN_X, CONTENT_TOP, CONTENT_W, 21, 8),
        _sentence(f"{pre}_scope", MARGIN_X, 73, CONTENT_W, 19, 8),
        _sentence(f"{pre}_exclusion", MARGIN_X, 92, CONTENT_W, 19, 8),
        # The two slide-level notices ride WITH the disclosures rather than at the foot, so
        # the columns below get every point of height the captions need.
        #
        # STACKED full-width, not side by side in two 330pt columns. `absent_note` is built by
        # CONCATENATING up to two clauses ("N awaiting their first metrics snapshot" and "M
        # reported 0 impressions"), and on 2026-07-28 the Threads note first rendered both at
        # once — 146 characters, which overflows a 330pt line at 7.5pt and would SPILL, since
        # Slides cannot autofit. Measured on 2026-07-27 only one clause had ever appeared, so
        # the old fixture sized the box for 69 characters. At the full 668pt both clauses fit
        # on one line with room to spare, and no vertical budget is taken from the columns.
        _sentence(f"{pre}_variant_note", MARGIN_X, 111, CONTENT_W, 13, 7.5),
        _sentence(f"{pre}_absent_note", MARGIN_X, 124, CONTENT_W, 13, 7.5),
        _slot(f"{pre}_top_empty", MARGIN_X, 138, CONTENT_W, 13, 11),
    ]
    for i in range(1, TOP_N + 1):
        x = COL_X[i - 1]
        els += [
            _figure(f"{pre}_top_{i}_impressions", x, 152, COL_W, 24, 20),
            _slot(f"{pre}_top_{i}_caption", x, 178, COL_W, 188, 8),
            _slot(f"{pre}_top_{i}_link", x, 367, COL_W, LINK_H, 7),
            _slot(f"{pre}_top_{i}_variant", x, 386, COL_W, 11, 7.5, italic=True),
        ]
    return els


def _performer_slide(pre: str, context_tok: str, empty_tok: str) -> list[dict]:
    """Top BSU / Top videos — the shared three-column performer shape."""
    els = [
        _slot(context_tok, MARGIN_X, CONTENT_TOP, CONTENT_W, 19, 9),
        _slot(empty_tok, MARGIN_X, 73, CONTENT_W, 24, 11),
    ]
    for i in range(1, TOP_N + 1):
        x = COL_X[i - 1]
        els += [
            _figure(f"{pre}_{i}_reach", x, 100, COL_W, 24, 20),
            _slot(f"{pre}_{i}_caption", x, 126, COL_W, 240, 8),
            _slot(f"{pre}_{i}_link", x, 368, COL_W, LINK_H, 7),
        ]
    return els


def layout() -> list[dict]:
    """The 15 slides as data. Titles reuse the source deck's own words where it has them."""
    slides: list[dict] = []

    # -- 1. Title ---------------------------------------------------------- #
    # The wordmark gets TWO lines at the source's own 41pt rather than one line shrunk to fit:
    # the title is the deck's identity, and a title that changes size week to week (as the
    # week range grows a character) reads as a different deck.
    slides.append({"n": 1, "title": None, "rule": False, "elements": [
        _slot("deck_title", 60, 96, 600, 108, 41, font=DISPLAY_FONT, color=WORDMARK_RED),
        _slot("deck_platforms", 60, 208, 600, 24, 16, font=DISPLAY_FONT, color=WORDMARK_RED),
        _slot("deck_week_range", 60, 234, 600, 22, 14, font=DISPLAY_FONT, color=INK),
        _sentence("deck_coverage", 60, 300, 600, 44, 10),
    ]})

    # -- 2. overview ------------------------------------------------------- #
    ov: list[dict] = []
    for pre, name, cx in (("tx_x", "X", MARGIN_X), ("tx_threads", "Threads", 368.0)):
        ov += [
            _box(name, cx, CONTENT_TOP, 120, 24, 22, font=DISPLAY_FONT, color=TITLE_RED,
                 bold=True),
            _slot(f"{pre}_line", cx, CONTENT_TOP + 24, 326, 26, 10),
        ]
        stats = (("Posts", "posts"), ("Impressions", "impressions"),
                 ("Engagements", "engagements"), ("WoW impr.", "wow_impressions"))
        # 17pt, not 20: a WoW figure runs to "+95.72%" (8 chars), which at 20pt is 93pt wide
        # in an 80pt cell. Sized so the widest measured value fits WITHOUT a shrink override —
        # four stats that render at four different sizes would read as four different weights.
        for si, (lab, key) in enumerate(stats):
            sx = cx + si * 81.5
            ov += [_label(lab, sx, 106, 80),
                   _figure(f"{pre}_{key}", sx, 118, 80, 26, 17)]
        ov += [
            _sentence(f"{pre}_absent_metrics", cx, 148, 326, 34, 8),
            _sentence(f"{pre}_coverage_note", cx, 184, 326, 32, 8),
        ]
    ov += [
        _sentence("tx_window_basis", MARGIN_X, 224, CONTENT_W, 24),
        _sentence("tx_views_caveat", MARGIN_X, 250, CONTENT_W, 40),
        _sentence("tx_coverage", MARGIN_X, 292, CONTENT_W, 30),
    ]
    slides.append({"n": 2, "title": "overview", "rule": True, "elements": ov})

    # -- 3/4. TOP tweets / TOP Threads ------------------------------------- #
    slides.append({"n": 3, "title": "TOP tweets", "rule": True,
                   "elements": _top_posts_slide("x")})
    slides.append({"n": 4, "title": "TOP Threads", "rule": True,
                   "elements": _top_posts_slide("th")})

    # -- 5/6. X / Threads 10-week trend ------------------------------------ #
    tx_metrics = ("followers", "posts", "impressions", "engagements")
    for n, pre, title in ((5, "x_trend", "X — 10 week average"),
                          (6, "th_trend", "Threads — 10 week average")):
        slides.append({"n": n, "title": title, "rule": True, "elements": [
            _sentence(f"{pre}_basis", MARGIN_X, CONTENT_TOP, CONTENT_W, 20),
            _trend_table(pre, tx_metrics, y=74, label_w=128),
            _sentence(f"{pre}_note", MARGIN_X, 372, CONTENT_W, 26, 8),
        ]})

    # -- 7. Linkedin weekly overview --------------------------------------- #
    li_ov: list[dict] = []
    cells = (("Posts", "li_posts", None), ("Impressions", "li_impressions", "li_wow_impressions"),
             ("Reach", "li_reach", "li_wow_reach"),
             ("Engagements", "li_engagements", "li_wow_engagements"),
             ("Followers", "li_followers", "li_wow_followers"))
    for ci, (lab, val, wow) in enumerate(cells):
        cx = MARGIN_X + ci * 133.6
        li_ov += [_label(lab, cx, CONTENT_TOP + 6, 130, 12, 9),
                  _figure(val, cx, CONTENT_TOP + 20, 130, 36, 30)]
        if wow:
            li_ov.append(_slot(wow, cx, CONTENT_TOP + 58, 130, 16, 9))
    li_ov += [
        _slot("li_format_split", MARGIN_X, 142, 400, 118, 10),
        _sentence("li_unclassified_note", MARGIN_X, 264, 400, 34, 8.5),
        _sentence("li_coverage_note", 440, 142, 254, 60, 8.5),
    ]
    slides.append({"n": 7, "title": "Linkedin weekly overview", "rule": True,
                   "elements": li_ov})

    # -- 8. Top BSU -------------------------------------------------------- #
    slides.append({"n": 8, "title": "Top BSU", "rule": True,
                   "elements": _performer_slide("li_bsu", "li_bsu_context", "li_bsu_empty")})

    # -- 9. Top TEXT ------------------------------------------------------- #
    # The one slide whose shape is NOT shared: the fold marker needs two adjacent runs, the
    # visible head and the DIMMED tail, so a reader sees where LinkedIn truncates the post.
    tx_els = [
        _slot("li_text_context", MARGIN_X, CONTENT_TOP, CONTENT_W, 19, 9),
        _slot("li_text_empty", MARGIN_X, 73, CONTENT_W, 24, 11),
    ]
    for i in range(1, TOP_N + 1):
        x = COL_X[i - 1]
        tx_els += [
            _figure(f"li_text_{i}_reach", x, 100, COL_W, 24, 20),
            # The fold: the first 140 characters at reading size, then the tail DIMMED. The
            # two are adjacent boxes rather than two runs of one box because replaceAllText
            # applies the matched run's style to the whole replacement — one box would render
            # the tail at the head's colour and the marker would be invisible.
            _slot(f"li_text_{i}_visible", x, 126, COL_W, 58, 9),
            _slot(f"li_text_{i}_beyond", x, 186, COL_W, 180, 8, color=DIM),
            _slot(f"li_text_{i}_fold_note", x, 368, COL_W, 11, 7.5, italic=True),
            _slot(f"li_text_{i}_link", x, 381, COL_W, LINK_H, 7),
        ]
    slides.append({"n": 9, "title": "Top TEXT", "rule": True, "elements": tx_els})

    # -- 10. Top videos ---------------------------------------------------- #
    slides.append({"n": 10, "title": "Top videos", "rule": True,
                   "elements": _performer_slide("li_video", "li_video_context",
                                                "li_video_empty")})

    # -- 11. TOP ARTICLES -------------------------------------------------- #
    art = [
        _slot("li_article_context", MARGIN_X, CONTENT_TOP, 334, 20, 9),
        _label("In-feed reach", 368, CONTENT_TOP, 160, 12),
        _figure("li_article_in_feed_reach", 368, CONTENT_TOP + 12, 160, 24, 20),
        _label("Share of week's reach", 536, CONTENT_TOP, 158, 12),
        _figure("li_article_share", 536, CONTENT_TOP + 12, 158, 24, 20),
        _slot("li_article_empty", MARGIN_X, 88, CONTENT_W, 24, 11),
    ]
    for i in range(1, TOP_N + 1):
        x = COL_X[i - 1]
        art += [
            _figure(f"li_article_{i}_reach", x, 114, COL_W, 24, 20),
            _slot(f"li_article_{i}_caption", x, 140, COL_W, 200, 8),
            _slot(f"li_article_{i}_link", x, 342, COL_W, LINK_H, 7),
        ]
    art.append(_sentence("li_article_absence", MARGIN_X, 362, CONTENT_W, 37))
    slides.append({"n": 11, "title": "TOP ARTICLES", "rule": True, "elements": art})

    # -- 12. bottom -------------------------------------------------------- #
    bot = [_slot("li_bottom_empty", MARGIN_X, CONTENT_TOP + 2, CONTENT_W, 26, 11)]
    for i in range(1, TOP_N + 1):
        x = COL_X[i - 1]
        bot += [
            _figure(f"li_bottom_{i}_reach", x, 86, COL_W, 24, 20),
            _slot(f"li_bottom_{i}_format", x, 112, COL_W, 14, 8),
            _slot(f"li_bottom_{i}_caption", x, 128, COL_W, 218, 8),
            _slot(f"li_bottom_{i}_link", x, 348, COL_W, LINK_H, 7),
        ]
    slides.append({"n": 12, "title": "bottom", "rule": True, "elements": bot})

    # -- 13. 10 week average (LinkedIn) ------------------------------------ #
    li_metrics = ("followers", "posts", "impressions", "reach", "engagements")
    slides.append({"n": 13, "title": "10 week average", "rule": True, "elements": [
        _sentence("li_trend_basis", MARGIN_X, CONTENT_TOP, CONTENT_W, 20),
        _trend_table("li_trend", li_metrics, y=74, label_w=118),
        _sentence("li_trend_note", MARGIN_X, 372, CONTENT_W, 26, 8),
    ]})

    # -- 14. Timing -------------------------------------------------------- #
    slides.append({"n": 14, "title": "Timing", "rule": True, "elements": [
        _slot("li_timing_headline", MARGIN_X, 62, CONTENT_W, 70, 26,
              font=DISPLAY_FONT, color=TITLE_RED),
        _slot("li_timing_windows", MARGIN_X, 136, CONTENT_W, 34, 12),
        _sentence("li_timing_label", MARGIN_X, 174, CONTENT_W, 24, 10),
        _sentence("li_timing_note", MARGIN_X, 202, CONTENT_W, 44),
        _sentence("li_timing_rejected", MARGIN_X, 250, CONTENT_W, 52),
    ]})

    # -- 15. Impressions from previous posts ------------------------------- #
    # The source deck's "Weekly numbers" slide, which sets two native-analytics screenshots
    # against each other with a "VS" and captions the derived figure underneath. Rebuilt as
    # three platform columns, each carrying BOTH flows so the comparison the "VS" draws is
    # explicit rather than left to the reader.
    #
    # The two disclosure sentences lead, above the numbers, on purpose: this is the deck's
    # ONLY derived quantity, and a reader who meets the figure first has already read it as a
    # reported metric. `bc_*_detail` is sized for the LONGEST absence reason (~222 chars),
    # not for the pairing line — the absence path is the one that needs the room, and Slides
    # cannot autofit, so an under-sized box spills rather than shrinks.
    bcx: list[dict] = [
        _sentence("bc_derivation", MARGIN_X, CONTENT_TOP, CONTENT_W, 46, 9),
        _sentence("bc_comparison", MARGIN_X, CONTENT_TOP + 48, CONTENT_W, 36, 8.5),
    ]
    for i, p in enumerate(("linkedin", "threads", "x")):
        x = COL_X[i]
        bcx += [
            _slot(f"bc_{p}_name", x, 142, COL_W, 24, 18,
                  font=DISPLAY_FONT, color=TITLE_RED),
            _label("FROM POSTS PUBLISHED EARLIER", x, 168, COL_W, 11, 7.0),
            _figure(f"bc_{p}_value", x, 180, COL_W, 30, 22),
            _label("FROM THIS WEEK'S OWN POSTS", x, 212, COL_W, 11, 7.0),
            _slot(f"bc_{p}_thisweek", x, 224, COL_W, 24, 15,
                  font=DISPLAY_FONT, color=BODY),
            _sentence(f"bc_{p}_detail", x, 252, COL_W, 96, 7.5),
        ]
    bcx.append(_sentence("bc_weeks", MARGIN_X, 352, CONTENT_W, 46, 8))
    slides.append({"n": 15, "title": "Impressions from previous posts", "rule": True,
                   "elements": bcx})
    return slides


# --------------------------------------------------------------------------- #
# The slot registry, and the drift guarantee
# --------------------------------------------------------------------------- #
def slots() -> dict[str, dict]:
    """token -> its box: slide, object id, cell (tables only), and the w/h/pt fit contract.

    One slot per token; a duplicate is a build failure. A duplicated slot would not be
    cosmetic: `replaceAllText` fills BOTH, so one week's number would appear twice with
    nothing saying which slide it belongs to.

    The object id and cell are carried because they are the READ-BACK ADDRESS: they let
    `deck_full_generate.verify()` check a rendered value at the exact shape or table cell it
    was meant to land in, rather than searching the deck for the string and accepting a match
    anywhere. Ids are deterministic, so the address is stable across rebuilds.
    """
    out: dict[str, dict] = {}
    for sl in layout():
        for ei, el in enumerate(sl["elements"]):
            if el["kind"] == "box" and el["token"]:
                _claim(out, el["token"], sl["n"], _oid("s", sl["n"], "b", ei), None,
                       el["w"], el["h"], el["pt"])
            elif el["kind"] == "table":
                tid = _oid("s", sl["n"], "t", ei)
                for c in el["cells"]:
                    if c.get("token"):
                        _claim(out, c["token"], sl["n"], tid, (c["r"], c["c"]),
                               el["col_w"][c["c"]] - 2 * _CELL_PAD,
                               _row_h(el, c["r"]), c.get("pt", el["pt"]))
    return out


def _claim(out: dict, token: str, slide: int, oid: str, cell: Optional[tuple],
           w: float, h: float, pt: float) -> None:
    if token in out:
        raise AssertionError(
            f"token {token!r} has two slots (slides {out[token]['slide']} and {slide}) — "
            f"replaceAllText fills both, so the value would print twice.")
    out[token] = {"slide": slide, "object_id": oid, "cell": cell,
                  "w": w, "h": h, "pt": pt}


_CELL_PAD = 2.0          # table cell inset, left+right and top+bottom (Slides default is 3.6)


def _row_h(table: dict, r: int) -> float:
    """The usable text height of one table row at the row heights we set."""
    return (_HEADER_ROW_H if r == 0 else _DATA_ROW_H) - 2 * _CELL_PAD


_HEADER_ROW_H = 26.0
_DATA_ROW_H = 15.5


def _assert_covers_spec() -> dict[str, dict]:
    """The template's slot set must equal the spec's token set — both directions.

    Missing here means a value with nowhere to land: `generate` would report 0 occurrences and
    the number would silently vanish. Extra here means a box no assembler fills, which ships a
    literal `{{token}}` to a slide. Both are build failures, exactly as they are in
    `deck_full.assemble()` — this is that same guarantee, carried one step further to the file
    the reader actually sees.
    """
    have = slots()
    declared = {r["token"] for r in deck_full.token_spec()}
    missing = sorted(declared - set(have))
    extra = sorted(set(have) - declared)
    if missing or extra:
        raise AssertionError(
            f"template/spec drift — spec tokens with no box: {missing[:8]} "
            f"({len(missing)} total); boxes with no spec token: {extra[:8]} "
            f"({len(extra)} total).")
    return have


# --------------------------------------------------------------------------- #
# Fit — measured, not assumed
# --------------------------------------------------------------------------- #
def fits(text: str, w: float, h: float, pt: float) -> bool:
    """Does `text` fit a w x h box at `pt`, under the shared conservative glyph model?"""
    if not text:
        return True
    per_line = max(1, int(w / (FIT_CHAR_RATIO * pt)))
    lines = 0
    for para in str(text).split("\n"):
        lines += max(1, math.ceil(len(para) / per_line))
    return lines * pt * FIT_LEADING <= h


def capacity(w: float, h: float, pt: float) -> int:
    """How many characters of a single paragraph fit a w x h box at `pt`."""
    return max(1, int(w / (FIT_CHAR_RATIO * pt))) * max(1, int(h / (pt * FIT_LEADING)))


def shrink_plan(tokens: dict[str, str]) -> dict[str, dict]:
    """Per token, the size (and if unavoidable the truncation) that makes its value FIT.

    The Slides API has no autofit, so this is computed rather than delegated — the same move
    `deck_generate._fit_pt` makes for the IG deck's four Shoutout boxes, at deck scale.

    Returned entry per token that needs one:
      {"pt": float, "text": str, "truncated": bool}
    A token already fitting at its template size is ABSENT from the plan: it keeps the
    template's own styling and its value is byte-identical to the assembler's.
    """
    have = slots()
    plan: dict[str, dict] = {}
    for token, raw in tokens.items():
        slot = have.get(token)
        text = "" if raw is None else str(raw)
        if not slot or not text or fits(text, slot["w"], slot["h"], slot["pt"]):
            continue
        pt = slot["pt"]
        while pt - FIT_STEP >= FIT_MIN_PT:
            pt -= FIT_STEP
            if fits(text, slot["w"], slot["h"], pt):
                plan[token] = {"pt": pt, "text": text, "truncated": False}
                break
        else:
            # Even the readability floor cannot hold it. Truncate, and SAY SO on the slide —
            # a silently shortened caption is a quotation the deck did not actually verify.
            #
            # The cut point is SEARCHED, not computed from a character budget: these values
            # are multi-paragraph, and every paragraph break costs a whole line, so a budget
            # derived from area over-estimates every time (measured: the worst caption is
            # 1,061 characters but needs 36 lines, not the 23 its length implies).
            lo, hi = 0, len(text)
            while lo < hi:
                mid = (lo + hi + 1) // 2
                cand = text[:mid].rstrip() + TRUNCATION_MARK
                if fits(cand, slot["w"], slot["h"], FIT_MIN_PT):
                    lo = mid
                else:
                    hi = mid - 1
            plan[token] = {"pt": FIT_MIN_PT,
                           "text": text[:lo].rstrip() + TRUNCATION_MARK, "truncated": True}
    return plan


TRUNCATION_MARK = " […truncated]"


def fit_violations(lengths: dict[str, str]) -> list[dict]:
    """Every slot whose longest real string overruns its box. `lengths` maps token -> the
    longest string that token can render (longest live value, or its declared absent form)."""
    have = _assert_covers_spec()
    bad = []
    for token, s in lengths.items():
        slot = have.get(token)
        if slot and not fits(s, slot["w"], slot["h"], slot["pt"]):
            per_line = max(1, int(slot["w"] / (FIT_CHAR_RATIO * slot["pt"])))
            need = sum(max(1, math.ceil(len(p) / per_line)) for p in str(s).split("\n"))
            bad.append({"token": token, "slide": slot["slide"], "chars": len(s),
                        "box": f"{slot['w']:.0f}x{slot['h']:.0f}pt @{slot['pt']}pt",
                        "lines_needed": need,
                        "lines_fit": int(slot["h"] / (slot["pt"] * FIT_LEADING)),
                        "sample": str(s)[:120]})
    return sorted(bad, key=lambda b: (b["slide"], b["token"]))


# --------------------------------------------------------------------------- #
# batchUpdate emission
# --------------------------------------------------------------------------- #
SLIDES_CREATE = "https://slides.googleapis.com/v1/presentations"
SLIDES_BATCH = "https://slides.googleapis.com/v1/presentations/{pid}:batchUpdate"
SLIDES_GET = "https://slides.googleapis.com/v1/presentations/{pid}"
PRESENTATION_URL = "https://docs.google.com/presentation/d/{pid}/edit"

TEMPLATE_NAME = "Pulse Weekly Deck — MASTER TEMPLATE v1 [LinkedIn+Threads+X]"


def _rgb(c: tuple) -> dict:
    return {"rgbColor": {"red": c[0], "green": c[1], "blue": c[2]}}


def _el_props(slide_id: str, x: float, y: float, w: float, h: float) -> dict:
    return {"pageObjectId": slide_id,
            "size": {"width": {"magnitude": w, "unit": "PT"},
                     "height": {"magnitude": h, "unit": "PT"}},
            "transform": {"scaleX": 1, "scaleY": 1, "translateX": x, "translateY": y,
                          "unit": "PT"}}


def _oid(*parts: Any) -> str:
    """A deterministic object id, so the built template is auditable and re-runnable."""
    return "vd_" + "_".join(str(p) for p in parts)[:44]


def _text_ops(oid: str, el: dict) -> list[dict]:
    ops: list[dict] = [{"insertText": {"objectId": oid, "insertionIndex": 0,
                                       "text": el["text"]}}]
    style: dict[str, Any] = {
        "fontFamily": el["font"],
        "fontSize": {"magnitude": el["pt"], "unit": "PT"},
        "foregroundColor": {"opaqueColor": _rgb(el["color"])},
        "bold": el["bold"], "italic": el["italic"],
    }
    ops.append({"updateTextStyle": {
        "objectId": oid, "textRange": {"type": "ALL"}, "style": style,
        "fields": "fontFamily,fontSize,foregroundColor,bold,italic"}})
    if el["align"] != "START":
        ops.append({"updateParagraphStyle": {
            "objectId": oid, "textRange": {"type": "ALL"},
            "style": {"alignment": el["align"]}, "fields": "alignment"}})
    return ops


def build_requests(slide_ids: dict[int, str],
                   only: Optional[set] = None) -> list[dict]:
    """Every batchUpdate request that turns blank slides into the template.

    `only` restricts emission to those slide numbers, which is what lets `update_template()`
    add a slide to an existing master without re-emitting (and thus duplicating) the shapes
    already on the other fourteen. The spec coverage assertion still runs over the WHOLE
    layout either way — a partial build must never be a way to skip the drift guarantee.
    """
    _assert_covers_spec()
    reqs: list[dict] = []
    for sl in layout():
        if only is not None and sl["n"] not in only:
            continue
        sid = slide_ids[sl["n"]]
        reqs.append({"updatePageProperties": {
            "objectId": sid,
            "pageProperties": {"pageBackgroundFill": {
                "solidFill": {"color": _rgb(BG), "alpha": 1}}},
            "fields": "pageBackgroundFill"}})

        if sl["title"]:
            tx, ty, tw, th = TITLE_BOX
            oid = _oid("s", sl["n"], "title")
            reqs.append({"createShape": {"objectId": oid, "shapeType": "TEXT_BOX",
                                         "elementProperties": _el_props(sid, tx, ty, tw, th)}})
            reqs += _text_ops(oid, _box(sl["title"], tx, ty, tw, th, TITLE_PT,
                                        font=DISPLAY_FONT, color=TITLE_RED, bold=True))
        if sl["rule"]:
            lid = _oid("s", sl["n"], "rule")
            reqs.append({"createLine": {
                "objectId": lid, "lineCategory": "STRAIGHT",
                "elementProperties": _el_props(sid, RULE_X, RULE_Y, RULE_W, 0.0)}})
            reqs.append({"updateLineProperties": {
                "objectId": lid,
                "lineProperties": {
                    "lineFill": {"solidFill": {"color": _rgb(INK), "alpha": 1}},
                    "weight": {"magnitude": RULE_PT, "unit": "PT"},
                    "dashStyle": "SOLID"},
                "fields": "lineFill,weight,dashStyle"}})

        for ei, el in enumerate(sl["elements"]):
            if el["kind"] == "box":
                oid = _oid("s", sl["n"], "b", ei)
                reqs.append({"createShape": {
                    "objectId": oid, "shapeType": "TEXT_BOX",
                    "elementProperties": _el_props(sid, el["x"], el["y"], el["w"], el["h"])}})
                reqs += _text_ops(oid, el)
            else:
                reqs += _table_requests(sid, sl["n"], ei, el)
    return reqs


def _table_requests(sid: str, slide_n: int, ei: int, t: dict) -> list[dict]:
    tid = _oid("s", slide_n, "t", ei)
    total_h = _HEADER_ROW_H + (t["rows"] - 1) * _DATA_ROW_H
    reqs: list[dict] = [{"createTable": {
        "objectId": tid, "rows": t["rows"], "columns": t["cols"],
        "elementProperties": _el_props(sid, t["x"], t["y"], CONTENT_W, total_h)}}]

    for ci, w in enumerate(t["col_w"]):
        reqs.append({"updateTableColumnProperties": {
            "objectId": tid, "columnIndices": [ci],
            "tableColumnProperties": {"columnWidth": {"magnitude": w, "unit": "PT"}},
            "fields": "columnWidth"}})
    for ri in range(t["rows"]):
        reqs.append({"updateTableRowProperties": {
            "objectId": tid, "rowIndices": [ri],
            "tableRowProperties": {"minRowHeight": {
                "magnitude": _HEADER_ROW_H if ri == 0 else _DATA_ROW_H, "unit": "PT"}},
            "fields": "minRowHeight"}})

    # Cell padding is set small and explicitly: Slides' 3.6pt default would push a 14-row
    # grid past the slide edge, and a table that overruns the page is the one layout failure
    # a reader cannot recover from.
    full_range = {"location": {"rowIndex": 0, "columnIndex": 0},
                  "rowSpan": t["rows"], "columnSpan": t["cols"]}
    reqs.append({"updateTableCellProperties": {
        "objectId": tid, "tableRange": full_range,
        "tableCellProperties": {
            "contentAlignment": "MIDDLE",
            "tableCellBackgroundFill": {"solidFill": {"color": _rgb(BG), "alpha": 1}}},
        "fields": "contentAlignment,tableCellBackgroundFill"}})

    # Borders: a new Slides table ships with heavy dark rules that would shout next to the
    # source deck's single 0.75pt hairline. Horizontal only, in the same hairline weight —
    # the grid reads as 14 ruled rows, which is what a 10-week comparison is for, and the
    # vertical rules come out so the columns read as the source's open layout does.
    reqs.append({"updateTableBorderProperties": {
        "objectId": tid, "tableRange": full_range, "borderPosition": "INNER_HORIZONTAL",
        "tableBorderProperties": {
            "tableBorderFill": {"solidFill": {"color": _rgb(GRID), "alpha": 1}},
            "weight": {"magnitude": RULE_PT, "unit": "PT"}, "dashStyle": "SOLID"},
        "fields": "tableBorderFill,weight,dashStyle"}})
    for pos in ("INNER_VERTICAL", "OUTER"):
        reqs.append({"updateTableBorderProperties": {
            "objectId": tid, "tableRange": full_range, "borderPosition": pos,
            "tableBorderProperties": {
                "tableBorderFill": {"solidFill": {"color": _rgb(BG), "alpha": 1}},
                "weight": {"magnitude": 0.25, "unit": "PT"}, "dashStyle": "SOLID"},
            "fields": "tableBorderFill,weight,dashStyle"}})

    for c in t["cells"]:
        loc = {"rowIndex": c["r"], "columnIndex": c["c"]}
        reqs.append({"insertText": {"objectId": tid, "cellLocation": loc,
                                    "insertionIndex": 0, "text": c["text"]}})
        reqs.append({"updateTextStyle": {
            "objectId": tid, "cellLocation": loc, "textRange": {"type": "ALL"},
            "style": {"fontFamily": BODY_FONT,
                      "fontSize": {"magnitude": c.get("pt", t["pt"]), "unit": "PT"},
                      "foregroundColor": {"opaqueColor": _rgb(BODY)},
                      "bold": bool(c.get("bold")), "italic": False},
            "fields": "fontFamily,fontSize,foregroundColor,bold,italic"}})
        if c.get("align"):
            reqs.append({"updateParagraphStyle": {
                "objectId": tid, "cellLocation": loc, "textRange": {"type": "ALL"},
                "style": {"alignment": c["align"]}, "fields": "alignment"}})
    return reqs


# --------------------------------------------------------------------------- #
# Create
# --------------------------------------------------------------------------- #
def _post(session, url: str, **kw):
    resp = session.post(url, **kw)
    if resp.status_code != 200:
        raise RuntimeError(f"{url.split('/')[-1]} failed ({resp.status_code}): "
                           f"{(resp.text or '')[:400]}")
    return resp.json()


def _batch(session, pid: str, reqs: list[dict], chunk: int = 300) -> list[dict]:
    """batchUpdate in chunks — one template is ~1,900 requests, past a single call's comfort."""
    replies: list[dict] = []
    for i in range(0, len(reqs), chunk):
        out = _post(session, SLIDES_BATCH.format(pid=pid),
                    json={"requests": reqs[i:i + chunk]})
        replies += out.get("replies", [])
    return replies


def create_template(session, name: str = TEMPLATE_NAME) -> dict:
    """Create a NEW presentation and build the 15-slide, 376-token template into it.

    Touches nothing that already exists: no copy of any deck, no read of any template, and
    the Archive VX source is never opened by this function at all.
    """
    have = _assert_covers_spec()
    pres = _post(session, SLIDES_CREATE, json={"title": name})
    pid = pres["presentationId"]
    born = [s["objectId"] for s in pres.get("slides", [])]

    plan = layout()
    slide_ids: dict[int, str] = {}
    create: list[dict] = []
    for idx, sl in enumerate(plan):
        sid = _oid("slide", sl["n"])
        slide_ids[sl["n"]] = sid
        create.append({"createSlide": {
            "objectId": sid, "insertionIndex": idx,
            "slideLayoutReference": {"predefinedLayout": "BLANK"}}})
    _batch(session, pid, create)

    _batch(session, pid, build_requests(slide_ids))

    # The presentation Google hands back always carries one default slide; it is not ours and
    # would ship as a blank 15th. Delete AFTER ours exist, never before (a presentation with
    # zero slides is rejected).
    if born:
        _batch(session, pid, [{"deleteObject": {"objectId": b}} for b in born])

    return {"id": pid, "url": PRESENTATION_URL.format(pid=pid),
            "slides": len(plan), "tokens": len(have), "name": name}


def update_template(session, pid: str, apply: bool = False) -> dict:
    """Bring an EXISTING master template up to the current spec, IN PLACE.

    In place, rather than building a fresh file, because `DECK_FULL_TEMPLATE_ID` names this
    presentation: a new id means a Railway config change and a window in which the deployed
    service still generates from the old token set — exactly the spec/template drift the
    contract exists to prevent.

    APPEND-ONLY, and deliberately so. It adds slides the spec declares and the file lacks; it
    does NOT reconcile a slide whose layout changed. Rewriting an existing slide in place
    would mean deleting shapes the deck already generates from, and a half-applied delete is
    far worse than a refusal. If a slide's geometry ever changes, rebuild with `create` and
    repoint the variable — a visible, reversible move.

    Refuses outright if the file contains a slide this layout does not know about: that means
    someone edited the master by hand, and appending to it would silently entrench a template
    the spec cannot describe.
    """
    have = _assert_covers_spec()
    r = session.get(SLIDES_GET.format(pid=pid))
    if r.status_code != 200:
        raise RuntimeError(f"presentations.get failed ({r.status_code}): {(r.text or '')[:300]}")
    pres = r.json()
    existing = [s["objectId"] for s in pres.get("slides", [])]

    plan = layout()
    wanted = {sl["n"]: _oid("slide", sl["n"]) for sl in plan}
    known = set(wanted.values())
    unknown = [o for o in existing if o not in known]
    if unknown:
        raise AssertionError(
            f"master {pid} carries {len(unknown)} slide(s) this layout does not describe "
            f"({unknown[:4]}) — it has been edited by hand. Refusing to append: rebuild with "
            f"`create` and repoint DECK_FULL_TEMPLATE_ID instead.")

    missing = [sl for sl in plan if wanted[sl["n"]] not in set(existing)]
    out = {"id": pid, "url": PRESENTATION_URL.format(pid=pid),
           "slides_before": len(existing), "slides_after": len(existing),
           "adding": [sl["n"] for sl in missing], "tokens": len(have), "applied": False}
    if not missing or not apply:
        return out

    create = [{"createSlide": {
        "objectId": wanted[sl["n"]],
        # Position by the slide's own index in the plan, so an appended slide lands where the
        # spec says it belongs rather than merely at the end.
        "insertionIndex": next(i for i, p in enumerate(plan) if p["n"] == sl["n"]),
        "slideLayoutReference": {"predefinedLayout": "BLANK"}}} for sl in missing]
    _batch(session, pid, create)
    _batch(session, pid, build_requests(wanted, only={sl["n"] for sl in missing}))

    out["slides_after"] = len(existing) + len(missing)
    out["applied"] = True
    return out


def configured_full_template_id() -> Optional[str]:
    """The full deck's tokenized template id (DECK_FULL_TEMPLATE_ID).

    A DIFFERENT variable from DECK_TEMPLATE_ID on purpose: that one is the IG/FB/YT deck's
    template-of-record, a different file with a different token set. Sharing the name would
    let one deck's template silently generate the other's slides.
    """
    return (os.environ.get("DECK_FULL_TEMPLATE_ID") or "").strip() or None


def _main(argv: list[str]) -> int:
    if not argv or argv[0] not in ("create", "check", "update"):
        print("usage: python -m web.deck_full_template create|check|update [--apply]")
        return 2
    have = _assert_covers_spec()
    if argv[0] == "check":
        print(f"template covers the spec: {len(have)} tokens over {len(layout())} slides")
        return 0
    if argv[0] == "update":
        from ingest import drive  # noqa: PLC0415 — only the write paths need credentials
        pid = configured_full_template_id()
        if not pid:
            print("DECK_FULL_TEMPLATE_ID is not set — nothing to update")
            return 2
        apply = "--apply" in argv
        out = update_template(drive._authorized_session(write=True), pid, apply=apply)
        print(f"{'APPLIED' if out['applied'] else 'DRY RUN'}: {out['id']}\n"
              f"  slides {out['slides_before']} -> {out['slides_after']}\n"
              f"  adding slides {out['adding'] or 'none'}\n"
              f"  spec tokens {out['tokens']}\n  {out['url']}")
        return 0

    from ingest import drive  # noqa: PLC0415
    if not drive.drive_available():
        print("Drive/Slides auth unavailable.")
        return 1
    out = create_template(drive._authorized_session(write=True),
                          argv[1] if len(argv) > 1 else TEMPLATE_NAME)
    print("Template created (nothing existing was touched).")
    print("  id    :", out["id"])
    print("  url   :", out["url"])
    print("  slides:", out["slides"], " tokens:", out["tokens"])
    print("\nSet this on Railway:\n  DECK_FULL_TEMPLATE_ID=" + out["id"])
    return 0


if __name__ == "__main__":
    import sys

    raise SystemExit(_main(sys.argv[1:]))

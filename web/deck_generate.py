"""Weekly Platform Call Decks — Google Slides generation (slice 2a, TEXT-ONLY).

Clone-populate over the master template, never mutating the master:
  1. tokenize_master(master_id)  -> ONE-TIME setup: drive.files.copy the master, then turn
     each variable value into a unique {{token}} on the COPY. Unique sample literals are
     swapped via replaceAllText (preserves their styling); literals that REPEAT (the two
     "Shoutout Bram" on the Reels slide) or whole-shape blocks (the manual Posts bodies)
     are set POSITIONALLY by objectId. The copy is the reusable "template-of-record"; store
     its id in DECK_TEMPLATE_ID.
  2. generate_deck(template_id, values) -> per deck: drive.files.copy the tokenized template,
     replaceAllText EVERY known token (supplied value or "" — so a missing manual field never
     leaves a literal {{token}} visible), return the new presentation URL.

Raw REST over the existing OAuth AuthorizedSession (ingest/drive.py) — no new SDK dep. The
master id is read-only here (only ever the source of a copy). Image injection is slice 2b;
this slice fills text only.
"""
from __future__ import annotations

import os
from datetime import date
from typing import Optional

MASTER_TEMPLATE_ID = "1kyCOhFT0jQI49vKXAXBH_eJtUnN8L0-2p3tuBA0a9lj"
DRIVE_COPY = "https://www.googleapis.com/drive/v3/files/{fid}/copy"
SLIDES_BATCH = "https://slides.googleapis.com/v1/presentations/{pid}:batchUpdate"
PRESENTATION_URL = "https://docs.google.com/presentation/d/{pid}/edit"
HEART = "\U0001faf6"  # 🫶 — kept on the editor-shoutout lines

# Every token the generator knows. generate_deck clears ALL of these (value or "") so a
# literal {{token}} can never survive into the output. Keep in sync with build_token_values.
TOKENS: tuple[str, ...] = (
    "platform", "week_range", "followers",
    "tw_range", "pw_range", "tw_posts_block", "pw_posts_block",
    "static_top1_reach", "static_top2_reach", "static_bot1_reach",
    "video_top1_reach", "video_top2_reach", "video_bot1_reach",
    # refinement (3): the second typed metric per performer (statics -> impressions, reels ->
    # views; both come off the performer payload's `views` field = effective views).
    "static_top1_views", "static_top2_views", "static_bot1_views",
    "video_top1_views", "video_top2_views", "video_bot1_views",
    "static_top1_editor", "static_top2_editor", "video_top1_editor", "video_top2_editor",
    "wow_period", "wow_followers", "wow_reach", "wow_views", "wow_interactions",
)

# Tokenization step 1 — UNIQUE sample literals swapped via replaceAllText (style-preserving).
# Each (exact_literal, tokenized_replacement). Verified at runtime via occurrencesChanged.
TOKENIZE_REPLACE: tuple[tuple[str, str], ...] = (
    ("INSTAGRAM", "{{platform}}"),                                   # s1 title
    ("June 14TH - 20th", "{{week_range}}"),                          # s1
    ("11.7M", "{{followers}}"),                                      # s1
    ("6/14-6/20", "{{tw_range}}"),                                   # s2 header (this week)
    ("6/7-6/13", "{{pw_range}}"),                                    # s2 header (prior week)
    # Each reach literal gains a second typed metric INLINE (parenthetical, single line — a \n in
    # replaceAllText is unreliable). replaceAllText applies the matched run's style to the whole
    # replacement, so the added "(... )" inherits the reach line's styling. Statics show
    # impressions (their only "views" signal); reels show video views.
    ("Accounts reached: 1.1m viewers",
     "Accounts reached: {{static_top1_reach}} viewers ({{static_top1_views}} impressions)"),
    ("Accounts reached: 890K viewers",
     "Accounts reached: {{static_top2_reach}} viewers ({{static_top2_views}} impressions)"),
    (f"Shoutout corey {HEART}", f"Shoutout {{{{static_top1_editor}}}} {HEART}"),
    (f"Shoutout NELL {HEART}", f"Shoutout {{{{static_top2_editor}}}} {HEART}"),
    ("Accounts reached: 338K viewers",
     "Accounts reached: {{static_bot1_reach}} viewers ({{static_bot1_views}} impressions)"),
    ("Accounts reached: 1.1M VIEWERS",
     "Accounts reached: {{video_top1_reach}} VIEWERS ({{video_top1_views}} views)"),
    ("Accounts reached: 493K viewers",
     "Accounts reached: {{video_top2_reach}} viewers ({{video_top2_views}} views)"),
    ("Accounts reached: 200K viewers",
     "Accounts reached: {{video_bot1_reach}} viewers ({{video_bot1_views}} views)"),
    ("apr. 5th-11th", "{{wow_period}}"),                             # s8
    ("+0%", "{{wow_followers}}"),                                    # s8 Followers
    ("+1.7%", "{{wow_reach}}"),                                      # s8 Accounts Reached
    ("-0.7%", "{{wow_views}}"),                                      # s8 Views (Impressions)
    ("-8.2%", "{{wow_interactions}}"),                               # s8 Content Interactions
)

# Tokenization step 2 — POSITIONAL by objectId (delete+insert), for sample text that REPEATS
# (replaceAllText can't disambiguate) or whole-shape manual blocks.
TOKENIZE_POSITIONAL: tuple[tuple[str, str], ...] = (
    ("g4098ae9ce22_0_184", f"Shoutout {{{{video_top1_editor}}}} {HEART}"),  # s5 Reel #1 (dup literal)
    ("g4098ae9ce22_0_185", f"Shoutout {{{{video_top2_editor}}}} {HEART}"),  # s5 Reel #2 (dup literal)
    ("g4098ae9ce22_0_138", "{{tw_posts_block}}"),                           # s2 this-week body (manual)
    ("g4098ae9ce22_0_140", "{{pw_posts_block}}"),                           # s2 prior-week body (manual)
)

# The four Shoutout text boxes (slides 3 + 5), slot name -> objectId (from the master dump;
# object ids survive drive.files.copy, like the slide-8/9 slots). These boxes carry the
# "Shoutout {{*_editor}} 🫶" furniture; shoutout_requests() overrides them POSITIONALLY on the
# copy — with the user's verbatim per-week text when provided, or clearing the furniture when
# there is no editor to credit (an empty name must never ship as "Shoutout  🫶").
SHOUTOUT_SLOTS: tuple[tuple[str, str, str], ...] = (
    ("static_top1", "static_top1_editor", "g4098ae9ce22_0_156"),   # s3 in-feed #1
    ("static_top2", "static_top2_editor", "g4098ae9ce22_0_157"),   # s3 in-feed #2
    ("video_top1",  "video_top1_editor",  "g4098ae9ce22_0_184"),   # s5 Reel #1
    ("video_top2",  "video_top2_editor",  "g4098ae9ce22_0_185"),   # s5 Reel #2
)

# The six "Accounts reached: …" headline boxes (slides 3-6), (reach_token, views_token,
# second-metric label, objectId). The master's long phrasing overflowed its boxes once the
# second typed metric rode along ("ACCOUNTS REACHED: 785K VIEWERS (1.0M" truncating
# mid-parenthesis; "(4.0M IMPRESSIONS)" wrapping behind the post image), so at generate time
# the whole line is REWRITTEN positionally into the compact form
#     "Reached 785K · 1.0M views"
# — same numbers, ~40% shorter than the master's sample text (so it fits every box at the
# template's own font size), and cased consistently where the master mixed
# "viewers"/"VIEWERS". A slot with no performer clears its line entirely (the tokens-only
# path used to leave "Accounts reached:  viewers ( views)" furniture around blanks).
REACH_LINE_SLOTS: tuple[tuple[str, str, str, str], ...] = (
    ("static_top1_reach", "static_top1_views", "impressions", "g4098ae9ce22_0_148"),  # s3 #1
    ("static_top2_reach", "static_top2_views", "impressions", "g4098ae9ce22_0_149"),  # s3 #2
    ("static_bot1_reach", "static_bot1_views", "impressions", "g4098ae9ce22_0_164"),  # s4
    ("video_top1_reach",  "video_top1_views",  "views",       "g4098ae9ce22_0_175"),  # s5 #1
    ("video_top2_reach",  "video_top2_views",  "views",       "g4098ae9ce22_0_177"),  # s5 #2
    ("video_bot1_reach",  "video_bot1_views",  "views",       "g4098ae9ce22_0_192"),  # s6
)

# USABLE on-slide width (POINTS) of each overridden text box, read from the tokenized
# template-of-record (2026-07-13; object ids + geometry survive drive.files.copy;
# min(box width, slide edge - x) — slide 5's second Shoutout box hangs past the right
# edge, so its usable width is smaller than the box). Base font is 18pt in every box.
# The Slides API cannot enable shrink-on-overflow (autofit is settable to NONE only), so
# the fit GUARANTEE is computed here: _fit_pt sizes any override line that exceeds its
# box, and text at/below the master's own sample lengths keeps the template's 18pt.
# RECALIBRATE this table (same read) if the template is ever retokenized/resized.
BOX_USABLE_PT: dict[str, int] = {
    "g4098ae9ce22_0_148": 221, "g4098ae9ce22_0_149": 221,   # s3 reach lines
    "g4098ae9ce22_0_164": 223,                              # s4 reach line
    "g4098ae9ce22_0_175": 255, "g4098ae9ce22_0_177": 234,   # s5 reach lines
    "g4098ae9ce22_0_192": 228,                              # s6 reach line
    "g4098ae9ce22_0_156": 221, "g4098ae9ce22_0_157": 173,   # s3 shoutouts
    "g4098ae9ce22_0_184": 221, "g4098ae9ce22_0_185": 170,   # s5 shoutouts
    # s4/s6 SECOND-bottom reach lines — ids minted at generate time by
    # web/deck_bottom_pair. Each is a DUPLICATE of its s4/s6 source line moved
    # position-only, so it keeps the SOURCE box's width — list the source widths (not
    # the top slides' reach-2 widths), or the two lines fit-size differently and render
    # side by side at different font sizes (measured: 15pt vs 16pt on the first build).
    "vd2_bot2_static_line": 223, "vd2_bot2_video_line": 228,
}
# Box HEIGHTS (points), read from the same template-of-record as the widths above
# (presentations.get, 2026-07-27). Only the four Shoutout boxes are listed: they are the
# only overridden boxes that can carry more than one line (the D2 provenance line), so
# they are the only ones where vertical fit is load-bearing. All four measure 221.4 x 32.1
# — note the 170/173 "usable widths" above are NOT the box width; those two boxes hang past
# the right slide edge, so their usable width is clipped by the slide, not by the shape.
BOX_HEIGHT_PT: dict[str, float] = {
    "g4098ae9ce22_0_156": 32.1, "g4098ae9ce22_0_157": 32.1,   # s3 shoutouts
    "g4098ae9ce22_0_184": 32.1, "g4098ae9ce22_0_185": 32.1,   # s5 shoutouts
}
BOX_BASE_PT = 18       # the template's own text size in every overridden box
_FIT_CHAR_RATIO = 0.58  # conservative avg glyph width / font size for the template face
_FIT_MIN_PT = 11        # never shrink below footnote size — shorten the text instead
_FIT_LEADING = 1.2      # line height multiple used for the vertical fit


def _fit_pt(text: str, object_id: str) -> int:
    """The font size at which `text` provably fits its box on one line: the template's own
    18pt when the text is short enough, else the measured-width fit (conservative glyph
    model — over-estimating width only ever makes text slightly smaller, never clipped)."""
    usable = BOX_USABLE_PT.get(object_id)
    if not usable or not text:
        return BOX_BASE_PT
    return max(_FIT_MIN_PT, min(BOX_BASE_PT, int(usable / (_FIT_CHAR_RATIO * len(text)))))


def _fit_pt_block(lines: list[str], object_id: str) -> Optional[int]:
    """The font size at which EVERY line fits its box's width AND all lines fit its height,
    or None when even _FIT_MIN_PT overflows (caller must then shorten, never clip).

    Single-line callers keep _fit_pt: this adds the vertical constraint, which only the
    Shoutout boxes need (they are the only overridden boxes that can carry two lines).
    """
    usable_w = BOX_USABLE_PT.get(object_id)
    usable_h = BOX_HEIGHT_PT.get(object_id)
    lines = [ln for ln in lines if ln]
    if not lines or not usable_w:
        return BOX_BASE_PT
    by_width = min(usable_w / (_FIT_CHAR_RATIO * len(ln)) for ln in lines)
    by_height = (usable_h / (_FIT_LEADING * len(lines))) if usable_h else by_width
    pt = int(min(BOX_BASE_PT, by_width, by_height))
    return pt if pt >= _FIT_MIN_PT else None


def _sized_text_ops(object_id: str, text: str) -> list[dict]:
    """deleteText + insertText + (when needed) a fontSize override that guarantees the line
    fits its box — the Slides-API-side twin of the PIL renderers' _fit_size."""
    ops: list[dict] = [{"deleteText": {"objectId": object_id, "textRange": {"type": "ALL"}}}]
    if text:   # insertText rejects ""; a cleared box needs no insert (and no style op)
        ops.append({"insertText": {"objectId": object_id, "insertionIndex": 0, "text": text}})
        pt = _fit_pt(text, object_id)
        if pt < BOX_BASE_PT:
            ops.append({"updateTextStyle": {
                "objectId": object_id, "textRange": {"type": "ALL"},
                "style": {"fontSize": {"magnitude": pt, "unit": "PT"}},
                "fields": "fontSize"}})
    return ops

# Literals the TOKENIZE/token path must NEVER target — the per-slide header + the slide-10
# ("Thank you!") + slide-9 ("10-Week average") sample text. The tripwire below proves no tokenize
# entry rewrites them and no token search-string matches them. (Slide 9 is now auto-FILLED at
# GENERATE time by web/deck_trends.py — it replaceImages the two table screenshots and sets the
# week range via objectId ops, NOT replaceAllText — so these literals stay correctly out of the
# token path. "May 31st - june 6th" stays listed because the token path must still never touch it.)
STATIC_SLIDE_LITERALS: tuple[str, ...] = (
    "TEAM FOUNDERHQ", "Thank you!", "10-Week average", "May 31st - june 6th",
    "vs.", "previous weeks",
)


# --------------------------------------------------------------------------- #
# Formatting (match the master's voice: "1.1M", "868K", "+7.5%", "June 15th - 21st")
# --------------------------------------------------------------------------- #
def fmt_k(n: Optional[int]) -> str:
    """Compact count, TRUNCATED (never rounded up) — the convention the platforms and the
    team's hand-built decks use: IG shows 11,765,497 as "11.7M" (the W28 manual deck says
    11.7M / "1.8m" where rounding would say 11.8M / 1.9M). Rounding up would show a number
    the team can't see on any surface they check against; truncation never overstates.

    PRECISION IS PER SURFACE, deliberately: HEADLINE surfaces (this fmt — the reach lines,
    followers, posts blocks; also deck_summary/deck_trends) show integer K ("785K") + one-
    decimal M ("1.0M"), matching the manual deck's headline voice; the STAT-CARD surfaces
    (deck_cards/deck_trials _fmt) keep one-decimal K ("826.1K"), matching the Sprout
    analytics cards they reconstruct. Every surface truncates; no surface ever prints a
    bare "1M"."""
    if n is None:
        return ""
    n = int(n)
    if n >= 1_000_000:
        return f"{n // 100_000 / 10:.1f}M"
    if n >= 1_000:
        return f"{n // 1_000}K"
    return str(n)


def fmt_followers(n: Optional[int]) -> str:
    return fmt_k(n)


def fmt_pct(pct: Optional[float]) -> str:
    if pct is None:
        return ""
    return f"+{pct}%" if pct > 0 else f"{pct}%"


def _ord(d: int) -> str:
    if 11 <= (d % 100) <= 13:
        return f"{d}th"
    return f"{d}{ {1: 'st', 2: 'nd', 3: 'rd'}.get(d % 10, 'th') }"


def fmt_range(start: Optional[str], end: Optional[str]) -> str:
    """'2026-06-15','2026-06-21' -> 'June 15th - 21st' (same month) / 'June 29th - July 5th'."""
    if not start or not end:
        return ""
    s, e = date.fromisoformat(start), date.fromisoformat(end)
    lhs = f"{s.strftime('%B')} {_ord(s.day)}"
    rhs = _ord(e.day) if s.month == e.month else f"{e.strftime('%B')} {_ord(e.day)}"
    return f"{lhs} - {rhs}"


def fmt_short_range(start: Optional[str], end: Optional[str]) -> str:
    """'2026-06-15','2026-06-21' -> '6/15-6/21' (matches the master's Posts-slide headers)."""
    if not start or not end:
        return ""
    s, e = date.fromisoformat(start), date.fromisoformat(end)
    return f"{s.month}/{s.day}-{e.month}/{e.day}"


# --------------------------------------------------------------------------- #
# Data -> token values
# --------------------------------------------------------------------------- #
def _perf(deck: dict, kind: str, bucket: str, idx: int) -> dict:
    try:
        return deck["performers"][kind][bucket][idx]
    except (KeyError, IndexError, TypeError):
        return {}


def _production(deck: dict, which: str) -> dict:
    """The ticket-side production cadence for one window ('this_week'|'prior_week'), or {}."""
    try:
        return deck["post_counts"]["production"][which] or {}
    except (KeyError, TypeError):
        return {}


def _reach(deck: dict, kind: str, bucket: str, idx: int) -> str:
    """The performer's accounts-reached figure — or "" when there is none to report.

    A reach of 0 is NEVER a measurement on this surface, so it must never render as "0".
    It arrives here two ways, both absence (measured on the live corpus, 2026-07-27):
      * the platform reports no reach at all — YouTube 4,592/4,592 video posts NULL,
        LinkedIn the same — and _performers coerces that NULL to 0 (`r["reach"] or 0`);
      * the feed has a reach gap — Facebook 720 reach-0 video posts, 321 of them with
        views. One carries 1,464,036 impressions against "reach 0", which is
        arithmetically impossible: reach <= impressions, so impressions > 0 implies
        reach >= 1. There is no post shape on which a rendered 0 would be true.
    Returning "" lets reach_line_requests show just the other half ("549K views"),
    exactly as its own docstring already promises for a one-metric performer.

    This mirrors the rule every OTHER reach surface already applies —
    deck_cards._overview_rows (`> 0`), deck_summary.summary_metrics (`if cur`),
    deck.compute_trends (`if v else None`, which also keeps 0 out of the 10-week
    average). The slide reach line was the one renderer that missed it, because the
    line (fdece3b, 2026-07-14) landed 15 days AFTER the reach guard (111288f,
    2026-06-29) that had deliberately left reels unvalidated — reels rank by views, so
    at the time nothing displayed a reel's reach.

    Deliberately NOT fixed in fmt_k: `fmt_k(0) -> "0"` is CORRECT wherever zero is a
    real value (a 0-post week). The defect is metric-specific, so the guard is too.
    """
    reach = _perf(deck, kind, bucket, idx).get("reach")
    # `or 0` alone would raise TypeError on a non-numeric reach — impossible from SQLite (INTEGER
    # or NULL) but this runs inside build_token_values, which is SYNCHRONOUS in /api/deck/generate,
    # so a raise there costs the whole deck a 503 rather than one wrong line. Fail to the honest
    # blank instead: strictly better than the "0" this function exists to stop.
    try:
        positive = float(reach) > 0
    except (TypeError, ValueError):
        return ""
    return fmt_k(reach) if positive else ""


def _views(deck: dict, kind: str, bucket: str, idx: int) -> str:
    """The performer's second typed metric, matching the template's label exactly: statics show
    IMPRESSIONS (the "(... impressions)" label, correct on every platform — not effective-views,
    which is only impressions for IG), reels show video VIEWS (the "(... views)" label)."""
    p = _perf(deck, kind, bucket, idx)
    return fmt_k(p.get("impressions") if kind == "static" else p.get("views"))


def _editor(deck: dict, kind: str, bucket: str, idx: int) -> str:
    """The auto Shoutout credit — FIRST NAME only, the team's own voice (their hand-built
    decks wrote "corey", "NELL", "Bram") and the length the template's Shoutout boxes
    were designed around (full names clipped on the edge-hanging slide-5 box). The payload
    keeps full display names everywhere else; user-typed shoutout text is never touched."""
    ed = _perf(deck, kind, bucket, idx).get("editor")
    full = ((ed or {}).get("display_name") or "") if ed else ""
    return full.split()[0] if full.split() else ""


def _editor_provenance(deck: dict, kind: str, bucket: str, idx: int) -> str:
    """The house provenance label for a WEAKER-evidence credit ("via asset drop"), or "".

    D2 (gate audit 2026-07-23). A fallback credit is a weaker evidence class than a
    confirmed ticket assignment — measured 2026-07-27, 6 of the 25 named shoutout slots
    across 10 weeks x 4 platforms were `asset_provider_fallback` and rendered identically
    to a confirmed one. The name alone reads as confirmed, so the tier rides with it.

    The copy is NOT authored here: it comes from web/credit.py's tier table, the same
    words the post-detail panel and the Review Queue already show. One evidence class,
    one label, everywhere — the deck does not get its own vocabulary for a state the
    product already names. A confirmed credit returns "" and renders exactly as before.
    """
    ed = _perf(deck, kind, bucket, idx).get("editor") or {}
    return (ed.get("credit_label") or "") if ed.get("credit_is_weaker") else ""


def posts_block(production: Optional[dict]) -> str:
    """Format one window's ticket-side production cadence into the master's Posts-slide voice:
        6/16 - Reel + Reel
        6/17 - Carousel + Carousel

        Total: 14
        0 BSU
        7 Carousels
        7 Reels

        ( 34 Trial Reels )
    Returns "" when there's no typed cadence (has_data False) — the caller then keeps the manual
    block, so a thin/untyped week never renders a fabricated or half-empty auto block."""
    if not production or not production.get("has_data"):
        return ""
    lines: list[str] = []
    for day in production.get("per_day", []):
        try:
            d = date.fromisoformat(day["date"])
            stamp = f"{d.month}/{d.day}"
        except (ValueError, KeyError, TypeError):
            stamp = str(day.get("date", "?"))
        lines.append(f"{stamp} - " + " + ".join(day.get("types", [])))
    t = production.get("totals", {})
    lines += ["", f"Total: {t.get('total', 0)}",
              f"{t.get('bsu', 0)} BSU", f"{t.get('carousel', 0)} Carousels", f"{t.get('reel', 0)} Reels",
              "", _trial_line(production)]
    return "\n".join(lines)


# Honesty marker that ships ON the post-side slide: the broad Reel-vs-in-feed labels already make
# it visibly different from the curated ticket-side block; this names why.
POSTSIDE_NOTE = "Published posts — production typing unavailable this week."


def _plural(n: int, word: str) -> str:
    return f"{n} {word}" if n == 1 else f"{n} {word}s"


def _trial_line(production: dict) -> str:
    """The Posts-slide Trial-Reels line, now carrying the curated-slot bridging receipt
    ("7/8 curated slots live-linked") whenever the window had burst days — the at-a-glance
    signal for the live-link coverage debt behind all three classification-flag rounds.
    Quiet windows (no burst days) keep the bare count line."""
    n = production.get("trial_reels", 0)
    slots = production.get("curated_slots") or 0
    ticketed = production.get("ticketed_slots") or 0
    if not slots:
        return f"( {n} Trial Reels )"
    return f"( {n} Trial Reels — {ticketed}/{slots} curated slots live-linked )"


def posts_block_postside(production: Optional[dict]) -> str:
    """Format the POST-SIDE (Sprout) fallback block: per-day PUBLISHED counts split by BROAD format
    only (Reels vs In-feed — never BSU/Carousel, which Sprout can't distinguish), the same Trial
    Reels proxy, and a published-counts note. Returns "" when there's nothing published (degrade to
    blank). Deliberately distinct in shape + labels from the curated posts_block so the two are not
    confused on the slide."""
    if not production or not production.get("has_data"):
        return ""
    lines: list[str] = []
    for day in production.get("per_day", []):
        try:
            d = date.fromisoformat(day["date"])
            stamp = f"{d.month}/{d.day}"
        except (ValueError, KeyError, TypeError):
            stamp = str(day.get("date", "?"))
        parts: list[str] = []
        if day.get("reel"):
            parts.append(_plural(day["reel"], "Reel"))
        if day.get("static"):
            parts.append(f"{day['static']} In-feed")
        lines.append(f"{stamp} - " + " + ".join(parts))
    t = production.get("totals", {})
    lines += ["", f"Total: {t.get('total', 0)}",
              f"{t.get('reel', 0)} Reels", f"{t.get('static', 0)} In-feed",
              "", _trial_line(production),
              "", POSTSIDE_NOTE]
    return "\n".join(lines)


def posts_block_for(deck: dict, which: str) -> str:
    """The degrade ladder for one window's Posts body: curated ticket-side block when typed coverage
    exists, else the post-side published-volume fallback, else "". (The manual override is applied
    by the caller, ABOVE this.)"""
    return (posts_block(_production(deck, which))
            or posts_block_postside(_production(deck, which + "_postside")))


def build_token_values(deck: dict, manual: Optional[dict] = None) -> dict[str, str]:
    """Map an /api/deck payload (+ optional manual fields) to a value for EVERY token. Missing
    values become "" so generate_deck never leaves a visible {{token}}. Always returns exactly
    the TOKENS set."""
    manual = manual or {}
    wow = deck.get("wow", {})

    def pct(metric: str) -> str:
        return fmt_pct((wow.get(metric) or {}).get("pct"))

    def reach_pct() -> str:
        # FB reach is sparse: a week summing to 0 reach where the platform DOES report reach is a
        # DATA GAP, not a -100% collapse -> blank the % so the slide omits it (honest, never false).
        r = wow.get("reach") or {}
        if (r.get("current") or 0) == 0 and (deck.get("available_metrics") or {}).get("reach"):
            return ""
        return pct("reach")

    plat = deck.get("platform_label") or "All platforms"
    values = {
        "platform": plat.upper(),
        "week_range": fmt_range(deck.get("week_start"), deck.get("week_end")),
        # followers: manual (already plumbed through /api/deck's ?followers=), formatted.
        "followers": fmt_followers((deck.get("title") or {}).get("followers")),
        "tw_range": fmt_short_range(deck.get("week_start"), deck.get("week_end")),
        "pw_range": fmt_short_range(deck.get("prev_week_start"), deck.get("prev_week_end")),
        # Posts bodies — degrade ladder: manual ?posts_tw=/?posts_pw= override (team-curated) wins;
        # else ticket-side curated cadence (typed weeks); else post-side published-volume fallback;
        # else "". posts_block_for handles the ticket->post-side fall-through.
        "tw_posts_block": str(manual.get("posts_tw") or posts_block_for(deck, "this_week")),
        "pw_posts_block": str(manual.get("posts_pw") or posts_block_for(deck, "prior_week")),
        "static_top1_reach": _reach(deck, "static", "top", 0),
        "static_top2_reach": _reach(deck, "static", "top", 1),
        "static_bot1_reach": _reach(deck, "static", "bottom", 0),
        "video_top1_reach": _reach(deck, "video", "top", 0),
        "video_top2_reach": _reach(deck, "video", "top", 1),
        "video_bot1_reach": _reach(deck, "video", "bottom", 0),
        # Second typed metric per performer (impressions for statics, video views for reels).
        "static_top1_views": _views(deck, "static", "top", 0),
        "static_top2_views": _views(deck, "static", "top", 1),
        "static_bot1_views": _views(deck, "static", "bottom", 0),
        "video_top1_views": _views(deck, "video", "top", 0),
        "video_top2_views": _views(deck, "video", "top", 1),
        "video_bot1_views": _views(deck, "video", "bottom", 0),
        "static_top1_editor": _editor(deck, "static", "top", 0),
        "static_top2_editor": _editor(deck, "static", "top", 1),
        "video_top1_editor": _editor(deck, "video", "top", 0),
        "video_top2_editor": _editor(deck, "video", "top", 1),
        "wow_period": fmt_range(deck.get("week_start"), deck.get("week_end")),
        # Follower growth: auto from profile_metrics (deck.wow.followers.pct via the Sprout
        # daily snapshot diff); the manual ?wow_followers= override still wins. Blank if neither.
        "wow_followers": str(manual.get("wow_followers") or pct("followers")),
        "wow_reach": reach_pct(),                 # gap-aware: blank on a sparse-FB 0-reach week
        "wow_views": pct("impressions"),          # template's "Views (Impressions)" = impressions
        "wow_interactions": pct("interactions"),
    }
    # A missing WoW figure ships as an em dash, not an empty token: the slide-8 headline carries
    # fixed furniture ("Accounts Reached: {{wow_reach}}"), and an empty value renders as a
    # trailing-colon orphan that reads as broken. "—" is the deck's standard no-data blank
    # (same as the reconstructed panels) — honest, and visibly deliberate. (W28 audit: the
    # Facebook deck has no Graph weekly snapshot, so its reach line shipped as "Accounts
    # Reached: ".)
    for t in ("wow_followers", "wow_reach", "wow_views", "wow_interactions"):
        if not values[t]:
            values[t] = "—"
    # Guarantee completeness: every TOKEN present (defensive against future drift).
    for t in TOKENS:
        values.setdefault(t, "")
    return values


# --------------------------------------------------------------------------- #
# Shoutout lines (slides 3 + 5) — user-verbatim override / empty-credit cleanup
# --------------------------------------------------------------------------- #
def shoutout_requests(values: dict[str, str],
                      user_shoutouts: Optional[dict] = None,
                      provenance: Optional[dict] = None) -> list[dict]:
    """Positional batchUpdate ops for the four Shoutout boxes, applied AFTER the token fill.

    Per slot, in precedence order:
      * user text (non-empty)  -> the box becomes EXACTLY that text (verbatim — the user's
        words, never generated; whatever furniture they keep or drop is their call);
      * user text == ""        -> the box is CLEARED (an explicit "no shoutout here");
      * no user entry          -> the token fill stands when there IS an editor to credit;
        when there is none (values[token] empty — e.g. Facebook/YouTube posts whose ticket
        bridge found no credit) the box is CLEARED so the "Shoutout  🫶" furniture never
        ships around an empty name.
    deleteText is safe here: the tokenized boxes always carry at least the furniture text at
    this point (ops in one batch run sequentially, tokens first)."""
    user_shoutouts = user_shoutouts or {}
    reqs: list[dict] = []
    for slot, token, oid in SHOUTOUT_SLOTS:
        user = user_shoutouts.get(slot)
        if user is not None:
            # User text lands verbatim, sized to provably fit its box (slide 5's second
            # Shoutout box hangs past the slide edge — a long line would otherwise clip).
            reqs.extend(_sized_text_ops(oid, str(user)))
        elif not (values.get(token) or ""):
            reqs.append({"deleteText": {"objectId": oid, "textRange": {"type": "ALL"}}})
        else:
            # Token-filled auto credit ("Shoutout {first name} 🫶") — first names keep the
            # line inside the master's own proven envelope, but guard anyway: a long first
            # name gets the same fit-size treatment instead of ever clipping.
            line = f"Shoutout {values[token]} {HEART}"
            # D2: a WEAKER-evidence credit names the provenance on a second line, in the
            # house wording (web/credit.py). Appending it inline would need ~8.5pt in the
            # two edge-hanging boxes — below the 11pt floor, i.e. it would clip. Two lines
            # keep every line above the floor and the wording untouched.
            note = (provenance or {}).get(slot) or ""
            if note:
                lines = [line, f"({note})"]
                pt = _fit_pt_block(lines, oid)
                if pt is None:      # cannot fit honestly -> keep the confirmed-looking line
                    continue        # off the slide entirely rather than clip or mislabel
                reqs.extend([
                    {"deleteText": {"objectId": oid, "textRange": {"type": "ALL"}}},
                    {"insertText": {"objectId": oid, "insertionIndex": 0,
                                    "text": "\n".join(lines)}},
                    {"updateTextStyle": {
                        "objectId": oid, "textRange": {"type": "ALL"},
                        "style": {"fontSize": {"magnitude": pt, "unit": "PT"}},
                        "fields": "fontSize"}}])
                continue
            pt = _fit_pt(line, oid)
            if pt < BOX_BASE_PT:
                reqs.append({"updateTextStyle": {
                    "objectId": oid, "textRange": {"type": "ALL"},
                    "style": {"fontSize": {"magnitude": pt, "unit": "PT"}},
                    "fields": "fontSize"}})
    return reqs


def reach_line_requests(values: dict[str, str],
                        benchmark_msgs: Optional[dict] = None,
                        absence_msgs: Optional[dict] = None) -> list[dict]:
    """Positional ops rewriting the six 'Accounts reached' headline boxes into the compact
    one-liner (see REACH_LINE_SLOTS). Runs AFTER the token fill in the same batch chain, so
    the tokens inside those boxes are already resolved and simply get overwritten. Per box:
      both metrics -> "Reached 785K · 1.0M views"
      one metric   -> just that half ("Reached 785K")
      neither      -> the line is CLEARED (an absent performer must never leave
                      "Accounts reached:  viewers ( views)" furniture)
    UNDER-BENCHMARK STATE: when a TOP slide has no benchmark-qualified post at all, its #1
    line carries the cohort's honest message instead of going blank ("No Reel reached the
    800K benchmark this week — closest: 785K reached (1.0M views)") — benchmark_msgs =
    {"static": msg|None, "video": msg|None}, built by the caller from the deck payload.
    BOTTOM ABSENCE STATE: the *_bot1_reach twin of the same idea — an empty BOTTOM slide
    must state WHICH emptiness is true ("All 4 in-feed posts cleared the 1M accounts-reached
    bar…"), never render title-over-nothing (the 2026-W31 silent vanish,
    docs/ig-deck-qa-2026-08-03/). absence_msgs = {"static": msg|None, "video": msg|None},
    built by the caller from performers.<kind>.bottom_absence.message — present only on
    bottom-threshold platforms (web/deck_config.py BOTTOM_REACH_THRESHOLDS), so every other
    platform's render is byte-identical to before this parameter existed."""
    benchmark_msgs = benchmark_msgs or {}
    absence_msgs = absence_msgs or {}
    reqs: list[dict] = []
    for reach_tok, views_tok, second_label, oid in REACH_LINE_SLOTS:
        reach, second = values.get(reach_tok) or "", values.get(views_tok) or ""
        parts = ([f"Reached {reach}"] if reach else []) + \
                ([f"{second} {second_label}"] if second else [])
        text = " · ".join(parts)
        if not text and reach_tok.endswith("_top1_reach"):
            cohort = "static" if reach_tok.startswith("static") else "video"
            text = benchmark_msgs.get(cohort) or ""
        if not text and reach_tok.endswith("_bot1_reach"):
            cohort = "static" if reach_tok.startswith("static") else "video"
            text = absence_msgs.get(cohort) or ""
        reqs.extend(_sized_text_ops(oid, text))
    return reqs


def provenance_for_slots(deck: dict) -> dict[str, str]:
    """{slot: house provenance label} for every shoutout slot whose credit is WEAKER than a
    confirmed assignment (D2). A confirmed credit is absent from the map and renders
    byte-identically to before."""
    out: dict[str, str] = {}
    for slot, kind, bucket, idx in (("static_top1", "static", "top", 0),
                                    ("static_top2", "static", "top", 1),
                                    ("video_top1", "video", "top", 0),
                                    ("video_top2", "video", "top", 1)):
        note = _editor_provenance(deck, kind, bucket, idx)
        if note:
            out[slot] = note
    return out


def apply_text_overrides(session, presentation_id: str, values: dict[str, str],
                         user_shoutouts: Optional[dict] = None,
                         benchmark_msgs: Optional[dict] = None,
                         provenance: Optional[dict] = None,
                         absence_msgs: Optional[dict] = None) -> dict:
    """Apply the positional text overrides — the shoutout boxes (user-verbatim / clear /
    provenance-marked) and the compact reach headlines (incl. the honest under-benchmark
    message on empty TOP #1 lines and the bottom-absence message on empty BOTTOM lines) —
    to the generated COPY (master untouched), in ONE batchUpdate. Returns
    {"ops": N}. Callers guard this like the other injectors: a failure degrades these text
    boxes only, never the deck."""
    reqs = (shoutout_requests(values, user_shoutouts, provenance)
            + reach_line_requests(values, benchmark_msgs, absence_msgs))
    if reqs:
        _batch_update(session, presentation_id, reqs)
    return {"ops": len(reqs)}


# --------------------------------------------------------------------------- #
# REST helpers
# --------------------------------------------------------------------------- #
def _copy_file(session, file_id: str, name: str, parent: Optional[str] = None) -> str:
    body: dict = {"name": name}
    if parent:
        body["parents"] = [parent]
    resp = session.post(DRIVE_COPY.format(fid=file_id),
                        params={"fields": "id", "supportsAllDrives": "true"},
                        json=body)
    if resp.status_code != 200:
        raise RuntimeError(f"drive.files.copy failed ({resp.status_code}): {(resp.text or '')[:300]}")
    return resp.json()["id"]


def _batch_update(session, pid: str, requests: list[dict]) -> dict:
    resp = session.post(SLIDES_BATCH.format(pid=pid), json={"requests": requests})
    if resp.status_code != 200:
        raise RuntimeError(f"presentations.batchUpdate failed ({resp.status_code}): {(resp.text or '')[:300]}")
    return resp.json()


def replace_requests(values: dict[str, str]) -> list[dict]:
    """One replaceAllText per known token (value or "") — the per-generate payload. Only ever
    searches for "{{token}}" strings, so slides without tokens (the static 9 & 10) are untouched."""
    reqs = []
    for tok in TOKENS:
        reqs.append({"replaceAllText": {
            "containsText": {"text": "{{" + tok + "}}", "matchCase": True},
            "replaceText": values.get(tok, "")}})
    return reqs


# --------------------------------------------------------------------------- #
# Tokenize (one-time) + generate (per deck)
# --------------------------------------------------------------------------- #
def tokenize_master(session, master_id: str = MASTER_TEMPLATE_ID,
                    name: str = "Pulse Deck Template — TOKENIZED (generated; do not edit)") -> dict:
    """Copy the master (NEVER mutate it) and turn its sample values into unique {{tokens}}.
    Returns {id, url, replaced, missing}. `missing` lists any sample literal that matched 0
    occurrences (a token-map drift to fix) — the copy is still returned for inspection."""
    new_id = _copy_file(session, master_id, name)
    requests = [
        {"replaceAllText": {"containsText": {"text": lit, "matchCase": True}, "replaceText": tok}}
        for lit, tok in TOKENIZE_REPLACE
    ]
    for oid, text in TOKENIZE_POSITIONAL:
        requests.append({"deleteText": {"objectId": oid, "textRange": {"type": "ALL"}}})
        requests.append({"insertText": {"objectId": oid, "insertionIndex": 0, "text": text}})
    result = _batch_update(session, new_id, requests)

    replaced, missing = {}, []
    for (lit, _tok), reply in zip(TOKENIZE_REPLACE, result.get("replies", [])):
        n = (reply.get("replaceAllText") or {}).get("occurrencesChanged", 0)
        replaced[lit] = n
        if not n:
            missing.append(lit)
    return {"id": new_id, "url": PRESENTATION_URL.format(pid=new_id),
            "replaced": replaced, "missing": missing}


def generate_deck(session, template_id: str, values: dict[str, str], name: str) -> dict:
    """Clone the tokenized template INTO the shared team folder and fill every token.
    Returns {id, url, occurrences}. An unset/unusable shared folder refuses generation
    (DeckParentError) — never a silent fallback to My Drive root."""
    from web.deck_parent import require_deck_parent  # noqa: PLC0415

    parent = require_deck_parent(session)
    new_id = _copy_file(session, template_id, name, parent=parent)
    result = _batch_update(session, new_id, replace_requests(values))
    occ = sum((r.get("replaceAllText") or {}).get("occurrencesChanged", 0)
              for r in result.get("replies", []))
    return {"id": new_id, "url": PRESENTATION_URL.format(pid=new_id), "occurrences": occ}


def configured_template_id() -> Optional[str]:
    """The tokenized template-of-record's Drive id (DECK_TEMPLATE_ID). None until tokenized."""
    return (os.environ.get("DECK_TEMPLATE_ID") or "").strip() or None


# --------------------------------------------------------------------------- #
# CLI: one-time tokenize.  ./.venv/bin/python -m web.deck_generate tokenize
# --------------------------------------------------------------------------- #
def _main(argv: list[str]) -> int:

    from ingest import drive  # noqa: PLC0415

    if not argv or argv[0] != "tokenize":
        print("usage: python -m web.deck_generate tokenize")
        return 2
    if not drive.drive_write_available():
        print("Drive/Slides WRITE auth unavailable — run `python ingest/drive.py authorize` "
              "first. A service account can read Drive but cannot carry the Slides scopes.")
        return 1
    session = drive._authorized_session(write=True)
    out = tokenize_master(session)
    print("Tokenized template created (master untouched).")
    print("  id :", out["id"])
    print("  url:", out["url"])
    if out["missing"]:
        print("  WARNING — these sample literals matched 0 occurrences (fix the token map):")
        for lit in out["missing"]:
            print("     -", repr(lit))
    else:
        print("  all", len(out["replaced"]), "replaceAllText literals matched.")
    print("\nSet this for the generate endpoint:\n  export DECK_TEMPLATE_ID=" + out["id"])
    return 0


if __name__ == "__main__":

    raise SystemExit(_main(sys.argv[1:]))

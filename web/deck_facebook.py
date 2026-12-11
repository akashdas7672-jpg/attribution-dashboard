"""Weekly Deck — the FACEBOOK per-post card (video still + reconstructed stat panel).

Standalone by design: one module per platform deck. This module OWNS every Facebook-specific
decision and shares nothing but `deck_cards.render_card()`, which it calls unchanged — that
function is pure and generic over its tuple list, so reusing it costs nothing. Deliberately NOT
imported here: `deck_cards.resolve_stat_cards` (it reads the IG slot map) and
`deck_images.PERFORMER_PANELS` (ours is below, a copy on purpose — see FB_PERFORMER_PANELS).

The human keeps pasting the native Meta screenshot beside this card, exactly as on Instagram.
We generate the left half; Meta's panel stays a human paste.

WHY THIS IS NOT THE IG CARD (recon: docs/fb-post-card-2026-07-31/report.md, M2/M3/M6)
------------------------------------------------------------------------------------
Three IG expressions print wrong or fabricated numbers on Facebook, so three fields differ:

* **Views reads `impressions`, never EFFECTIVE_VIEWS_SQL.** `effective.STATIC_VIEW_FORMATS` is
  ("INSTAGRAM_MEDIA",) — FACEBOOK_POST is deliberately excluded — so on FB that expression
  returns raw `lm.views`, which IS Meta's *3-second* views. Measured on the deck's own slides:
  it renders 1.6M beside a pasted 3.0M, and 404.4K beside a pasted 1.2M. On BSU/Text `lm.views`
  is NULL for 100%, so the headline metric vanishes beside a pasted 13.2M. `impressions`
  digit-matched Meta's "Views" twice per-post (3,020,388 -> 3.0M; 1,235,948 -> 1.2M).

* **Interactions is not emitted.** `lm.engagements` runs +11%..+496% against Meta. Meta's
  per-post Interactions is likes+comments+shares+SAVES (verified on three fixtures: 68.9~69.0K,
  6.808~6.8K, 170.2~170.3K) and we cannot serve saves, so the honest expression reads ~17% low.
  A knowingly-low number beside Meta's own is worse than no number.

* **Comments is not emitted.** It does not reproduce: +11%, +36%, +416%, -10.5% across the four
  fixtures. Sprout appears to count replies (METRICS-SOURCE-DECISION.md:70 already logs FB
  comments as Sprout-higher).

D3 — THE FABRICATED ZERO, AND WHY THE RULE HERE IS `truthy` NOT `is not None`
-----------------------------------------------------------------------------
`render_card` degrades a line on `m[1] is None`. That is correct for Instagram, where an
uncaptured metric arrives as NULL. On Facebook it is not enough, because absence arrives as a
literal **0** from two independent directions — and each gets its OWN defence here. They are not
interchangeable, so both are stated with the defence that actually handles it:

  1. **The feed writes real zeros — defended by the SPEC, not by `_present`.** Measured on the
     hosted corpus 2026-07-31, all handles all time: 11,507 FB posts, `saves` non-NULL on 9,959
     (86.5%) — and **every one of those 9,959 is a literal 0. Zero Facebook posts in the entire
     database have saves > 0.** (The recon's 77% is the same finding on its narrower W27–W30
     n=375 cohort.) An `is not None` filter passes that 0 straight through and renders a
     confident "Saves 0" beside a pasted Meta panel reading 12.2K. The fix is that `saves` is
     not a row: it is absent from `_ENGAGEMENT_SPEC` and named in `FB_NEVER_READ`, which is
     asserted at import.
  2. **Our own payload coerces — defended by `_present`.** `deck.py:_performers.shape()` stores
     `impressions` and `reach` as `r[...] or 0` (`web/deck.py:1213`), turning NULL into 0 before
     the card ever sees it. This is the same coercion that produced the deck's "Reached 0"
     defect (docs/deck-d1-reach-zero-2026-07-27). `_present` converts that 0 back to None
     *before* `render_card` is called, so the shared behaviour is untouched and saves stays real
     for Instagram (5,537 non-NULL there, only 2,081 of them zero).

Both defences must be reverted to resurrect the bug; the regression test kills each separately.

TRADE ACCEPTED, NAMED: `_present` drops a literal 0 on Likes and Shares too, where 0 *could* be a
real measurement (a post nobody engaged with) — `deck_trials` deliberately scopes its equivalent
guard to reach only for that reason. On this surface the pool is top/bottom flagship performers,
where a 0-like post does not occur, and the uniform rule is the one that cannot be got wrong by
a later editor. Revisit if this module is ever pointed at a whole-corpus cohort.
"""
from __future__ import annotations

from typing import Optional

from web.deck_cards import render_card

# Our own slot map — a deliberate COPY of deck_images.PERFORMER_PANELS, not an import.
# The two decks render into the same master template today, so the ids coincide; keeping our own
# tuple means an edit to the IG deck's slots can never silently retarget Facebook's. The injector
# is not called from here (slide assembly is a separate slice) — this is the map a caller reads.
FB_PERFORMER_PANELS: tuple[tuple[str, str, int, str, str, str], ...] = (
    ("static", "top", 0, "g4098ae9ce22_0_150", "g4098ae9ce22_0_151", "g4098ae9ce22_0_152"),
    ("static", "top", 1, "g4098ae9ce22_0_153", "g4098ae9ce22_0_154", "g4098ae9ce22_0_155"),
    ("static", "bottom", 0, "g4098ae9ce22_0_166", "g4098ae9ce22_0_167", "g4098ae9ce22_0_168"),
    ("video", "top", 0, "g4098ae9ce22_0_178", "g4098ae9ce22_0_180", "g4098ae9ce22_0_181"),
    ("video", "top", 1, "g4098ae9ce22_0_179", "g4098ae9ce22_0_182", "g4098ae9ce22_0_183"),
    ("video", "bottom", 0, "g4098ae9ce22_0_194", "g4098ae9ce22_0_195", "g4098ae9ce22_0_196"),
)

# The card, as data: (glyph_key, performer_dict_key, label). The row builders below are generated
# from these, so a metric cannot be added by editing one place and forgotten in another — and
# FB_CARD_METRICS / FB_NEVER_EMITTED are DERIVED from them, never hand-maintained beside them.
# Note the second column on the Views row: `impressions`, not `views`. That one word is D1.
_ENGAGEMENT_SPEC: tuple[tuple[str, str, str], ...] = (
    ("likes", "likes", "Likes"),
    ("shares", "shares", "Shares"),
)
_OVERVIEW_SPEC: tuple[tuple[str, str, str], ...] = (
    ("views", "impressions", "Views"),
    ("reach", "reach", "Viewers"),
)

# Every metric this module renders, derived from the specs above.
FB_CARD_METRICS: tuple[str, ...] = tuple(g for g, _k, _l in _ENGAGEMENT_SPEC + _OVERVIEW_SPEC)

# Performer-dict keys this module must NEVER read: saves (structurally 0 — D3), comments (does
# not reproduce), interactions/engagements (cannot agree with Meta without saves).
FB_NEVER_READ: tuple[str, ...] = ("saves", "comments", "interactions", "engagements")

# Enforced at import: a spec that reads a banned key fails the module, not a review.
assert not ({k for _g, k, _l in _ENGAGEMENT_SPEC + _OVERVIEW_SPEC} & set(FB_NEVER_READ)), \
    "a Facebook card row reads a metric that cannot be served honestly — see D2/D3"

# Kept for callers/tests that want the glyph-level view of the same rule.
FB_NEVER_EMITTED: tuple[str, ...] = ("saves", "comments", "interactions")

# Largest value that can have come from a `post_metrics` metric column (SQLite INTEGER).
_SQLITE_MAX_INT = 2 ** 63 - 1


def _present(value: object) -> Optional[int]:
    """Absence -> None, so `render_card`'s existing `is not None` filter drops the line.

    Emit-on-TRUTHY, the single behavioural difference from the IG card. A metric is carried only
    when it is a positive number; NULL, a literal 0, a coerced 0, a negative, and anything
    non-numeric all read as absence and the line is simply not drawn — no zero, no dash, no
    placeholder, no greyed box.

    Never raises — `except Exception` is deliberate and load-bearing, not lazy. `int(value)` has
    more failure modes than TypeError/ValueError: `int(float("inf"))` and `Decimal("Infinity")`
    raise OverflowError, and an object with a throwing `__int__` propagates whatever it likes.
    `deck_generate._reach` shipped a `(reach or 0) > 0` version whose raise on a non-numeric value
    would have cost the whole deck a 503 on the synchronous generate path, where the old code
    merely rendered one wrong line (docs/deck-d1-reach-zero-2026-07-27 §7). Failing to the honest
    blank is always the cheaper wrong answer.
    """
    if isinstance(value, bool):      # bool is an int subclass; True is not a metric
        return None
    try:
        n = int(value)               # type: ignore[call-overload]
    except Exception:                # noqa: BLE001 — see the docstring; absence beats a 503
        return None
    # Upper bound = the storage limit of the column this value comes from. `post_metrics` metric
    # columns are SQLite INTEGER (max 2**63-1), so anything larger did not come from the spine and
    # is not a measurement. It also cannot be handed on: `deck_cards._fmt` computes
    # `a // 100_000 / 10`, which raises OverflowError once the integer exceeds float range — and
    # that formatter is shared with Instagram, so the guard belongs here, not there.
    return n if 0 < n <= _SQLITE_MAX_INT else None


def _rows(spec: tuple, perf: dict) -> list[tuple[str, Optional[int], str]]:
    """Build a render_card row list from a spec, running every value through the D3 guard."""
    return [(glyph, _present(perf.get(key)), label) for glyph, key, label in spec]


def _fb_engagement_rows(perf: dict) -> list[tuple[str, Optional[int], str]]:
    """Likes · Shares. Comments is omitted (does not reproduce) and Saves is omitted (D3) —
    neither is in the spec, so neither can be resurrected by a value that happens to be non-NULL."""
    return _rows(_ENGAGEMENT_SPEC, perf)


def _fb_overview_rows(perf: dict) -> list[tuple[str, Optional[int], str]]:
    """Views · Viewers. Views reads `impressions` — NOT the performer dict's `views`, which on
    Facebook is Meta's 3-second-views column. Interactions is omitted (cannot agree with Meta
    without saves). "Viewers" is Sprout's label for reach, kept so the labels match the IG card."""
    return _rows(_OVERVIEW_SPEC, perf)


def fb_engagement_card(perf: dict) -> Optional[bytes]:
    """Likes · Shares as PNG bytes, or None when the performer carries neither (caller deletes
    the slot). Calls the shared renderer unchanged."""
    return render_card("Engagement", _fb_engagement_rows(perf))


def _receipt_text(perf: dict) -> Optional[str]:
    """The one-line cadence receipt, or None. `render_card` calls `.strip()` on whatever it is
    given, so a non-string receipt would raise on the render path — guarded here rather than in
    the shared renderer, which Instagram also uses."""
    receipt = perf.get("receipt")
    if not isinstance(receipt, str):
        return None
    return receipt.strip() or None


def fb_overview_card(perf: dict) -> Optional[bytes]:
    """Views · Viewers as PNG bytes, or None when the performer carries neither.

    `receipt` is the same one-line cadence receipt the IG Overview card draws (Reels only, absent
    on statics) — the provenance line under the title."""
    return render_card("Overview", _fb_overview_rows(perf), receipt=_receipt_text(perf))


def fb_editor_credit(perf: dict) -> Optional[str]:
    """The credited editor's display name, or None — and None means the line is ABSENT, never a
    placeholder.

    `_performers` writes `perf["editor"]` as the credit DICT built at `web/deck.py:1468`
    (`person_id` / `display_name` / `credit_via` / `credit_method` / `credit_label` /
    `credit_is_weaker`), or None — `web/deck.py:1500` reads it back as `(x["editor"] or {}).get(...)`.
    A plain string is accepted too, so a caller holding an already-flattened name still works.

    Facebook credit coverage is 0/32 on top posts: not a keying failure (all 32 permalinks
    resolve) but a real attribution gap — only 40 of 375 posts bridge to a ClickUp row. So blank
    is the NORMAL case on this platform, not an error state, and it must not render "Shoutout",
    "Unattributed", an em-dash, or a greyed box. `web/deck.py:1487` already emits an honest note
    naming why credit is unavailable; that note is the correct surface for the explanation, and
    the slot itself is simply deleted."""
    editor = perf.get("editor")
    if isinstance(editor, dict):
        editor = editor.get("display_name")
    if not isinstance(editor, str):
        return None
    return editor.strip() or None


def fb_resolve_stat_cards(deck: dict) -> dict[str, bytes]:
    """{engagement_slot|overview_slot: png_bytes} for every FB performer that yields a card.

    Our own resolver over our own slot map — `deck_cards.resolve_stat_cards` is not called (it
    reads the IG map). Pure: PIL only, no network, no DB. Slots absent from the returned dict are
    deleted by the injector, which is how a performer with nothing to show renders nothing."""
    out: dict[str, bytes] = {}
    for kind, bucket, idx, _post, eng_slot, over_slot in FB_PERFORMER_PANELS:
        try:
            perf = deck["performers"][kind][bucket][idx]
        except (KeyError, IndexError, TypeError):
            continue
        try:
            eng, over = fb_engagement_card(perf), fb_overview_card(perf)
        except Exception:  # noqa: BLE001 — one performer's glitch deletes its slots, never aborts
            continue
        if eng:
            out[eng_slot] = eng
        if over:
            out[over_slot] = over
    return out


# ====================== ASSEMBLY — pure data -> token values (build 2026-08-02) ======================
# NO Drive, NO network, NO clock: everything below is a function of (connection, week label).
# The as-of stamp is the DATA\'s recency (MAX(captured_at)), never datetime.now() — a payload
# built twice from the same snapshot is byte-identical, and the label can never claim more
# freshness than the spine holds. Verified against docs/fb-deck-spec-2026-08-02 measurements.

from datetime import date, timedelta  # noqa: E402

FB_NORTH_STARS: dict[str, int] = {"REELS": 1_000_000, "BSU": 800_000, "TEXT": 250_000}
_NS_LABELS: dict[str, str] = {"REELS": "1M", "BSU": "800K", "TEXT": "250K"}
_NS_HUMAN: dict[str, str] = {"REELS": "Reels", "BSU": "BSU (photo)", "TEXT": "Text-shaped"}

# Copy ON PURPOSE of web/api.py:FOUNDER_MAIN_HANDLES (importing web.api here would be a cycle —
# api attaches the deck modules). tests/web/test_deck_facebook_assembly.py pins set-equality
# so drift is a test failure, not a silent scope change.
FB_MAIN_HANDLES: tuple[str, ...] = (
    "founder prime", "founder pr-i-me", "founderhq", "founderprime")

_FMT_CASE = ("CASE WHEN p.content_category='VIDEO' THEN 'REELS' "
             "WHEN p.content_category='PHOTO' THEN 'BSU' "
             "WHEN p.content_category='TEXT' THEN 'TEXT' ELSE 'UNCLASSIFIED' END")

# The long-tail caveat is FIXED COPY (spec S3). The blind sentence renders ONLY when
# blind > 0 — "0 older posts could not be assessed" is odd copy asserting nothing.
FB_LT_CAVEAT = ("Detected from daily snapshots on total impressions. A post crossing near "
                "the week boundary can land in the adjacent week.")
FB_LT_BLIND_SENTENCE = (" {blind} older post(s) first tracked after publication could not "
                        "be assessed.")


def fb_lt_caveat(blind: int) -> str:
    return FB_LT_CAVEAT + (FB_LT_BLIND_SENTENCE.format(blind=blind) if blind > 0 else "")


def fb_week_bounds(week: str) -> tuple[date, date]:
    """'2026-W30' -> (Sun 2026-07-19, Sat 2026-07-25). Team convention: Sun-Sat ET weeks,
    labelled by the ISO week of the Monday they contain (checked: 2026-W27 = Jun 28-Jul 4,
    2026-W30 = Jul 19-25, both matching the recon\'s _week_bounds-derived table)."""
    y_s, w_s = week.upper().split("-W")
    monday = date.fromisocalendar(int(y_s), int(w_s), 1)
    start = monday - timedelta(days=1)
    return start, start + timedelta(days=6)


def fb_week_label(week: str) -> str:
    a, b = fb_week_bounds(week)
    if a.month == b.month:
        return f"{a.strftime('%B')} {a.day} – {b.day}, {a.year}"
    if a.year != b.year:   # 2026-W53 spans Dec 27, 2026 – Jan 2, 2027 (review 2026-08-02)
        return f"{a.strftime('%B')} {a.day}, {a.year} – {b.strftime('%B')} {b.day}, {b.year}"
    return f"{a.strftime('%B')} {a.day} – {b.strftime('%B')} {b.day}, {b.year}"


def fb_default_week(today_et: date) -> str:
    """The most recent COMPLETE Sun-Sat week strictly before today (ET date in, label out)."""
    last_sat = today_et - timedelta(days=(today_et.weekday() + 2) % 7 or 7)
    iso = (last_sat - timedelta(days=5)).isocalendar()   # the Monday inside that week
    return f"{iso[0]}-W{iso[1]:02d}"


def _fb_cohort_rows(conn, start: str, end: str) -> list[dict]:
    hp = ",".join("?" * len(FB_MAIN_HANDLES))
    # Two value families per post, ON PURPOSE (review 2026-08-02):
    # - card columns (impressions/views/reach/likes/shares) = the LATEST non-NULL capture
    #   per column — the declared "lifetime-to-generation" grain the as-of label names.
    #   All-time MAX would ship a stale peak wearing a fresh date (likes/shares are not
    #   monotone; Meta restates impressions downward).
    # - *_max = cumulative maxima, used ONLY for North-Star scoring, where the semantics
    #   really are "has this post EVER crossed" — a later restatement cannot un-cross it.
    #   This is the spec-pinned J3/S2 expression the digit-match grid verifies.
    latest = ("(SELECT pm.{col} FROM post_metrics pm WHERE pm.post_id = c.pid "
              "AND pm.{col} IS NOT NULL ORDER BY pm.captured_at DESC LIMIT 1) {col}")
    sql = f"""
        WITH cohort AS (
          SELECT p.post_id pid, {_FMT_CASE} fmt, p.permalink permalink,
                 p.native_post_id native_post_id,
                 p.published_at published_at, week_day(p.published_at) pub
          FROM posts p
          WHERE p.platform='facebook' AND LOWER(p.handle) IN ({hp})
            AND week_day(p.published_at) BETWEEN ? AND ?)
        SELECT c.pid, c.fmt, c.permalink, c.native_post_id, c.published_at, c.pub,
               (SELECT MAX(pm.impressions) FROM post_metrics pm
                 WHERE pm.post_id = c.pid) impressions_max,
               (SELECT MAX(pm.views) FROM post_metrics pm
                 WHERE pm.post_id = c.pid) views_max,
               {", ".join(latest.format(col=c) for c in
                          ("impressions", "views", "reach", "likes", "shares"))}
        FROM cohort c"""
    cols = ("pid", "fmt", "permalink", "native_post_id", "published_at", "pub",
            "impressions_max", "views_max",
            "impressions", "views", "reach", "likes", "shares")
    return [dict(zip(cols, r)) for r in conn.execute(sql, (*FB_MAIN_HANDLES, start, end))]


def _date_label(pub: Optional[str]) -> Optional[str]:
    if not pub:
        return None
    try:
        d = date.fromisoformat(pub)
    except ValueError:
        return None
    return f"Posted {d.strftime('%b')} {d.day} (ET)"


def _perf(row: dict) -> dict:
    """The performer dict the PR #52 card builders read. Editor credit is None BY DESIGN
    (permanently blank on FB — deleted slot, never a placeholder); receipt is None because
    Facebook has no trial/curated cadence system to receipt (that machinery is IG\'s)."""
    return {"post_id": row["pid"], "permalink": row["permalink"],
            "platform": "facebook", "native_post_id": row["native_post_id"],
            "published_at": row["published_at"], "date_label": _date_label(row["pub"]),
            "likes": row["likes"], "shares": row["shares"],
            "impressions": row["impressions"], "reach": row["reach"],
            "views": row["views"], "editor": None, "receipt": None}


def _rank_key(row: dict) -> tuple:
    return (-(row["impressions"] or 0), str(row["pid"]))


def _select_performers(rows: list[dict]) -> dict:
    """Spec S4, deterministic. video = REELS; static = BSU + TEXT with per-format top slots
    (top0 = #1 BSU, top1 = #1 TEXT — the TEXT pick is by Sprout\'s format class, Text-SHAPED
    not Text-CLASSIFIED). Bottoms take the lowest-impressions post not already picked; a pool
    with no unpicked post leaves the slot ABSENT (shorter list, never a padded dict)."""
    ranked = lambda pool: sorted(pool, key=_rank_key)  # noqa: E731
    video = ranked([r for r in rows if r["fmt"] == "REELS" and r["impressions"] is not None])
    bsu = ranked([r for r in rows if r["fmt"] == "BSU" and r["impressions"] is not None])
    text = ranked([r for r in rows if r["fmt"] == "TEXT" and r["impressions"] is not None])

    v_top = video[:2]
    s_top = ([bsu[0]] if bsu else []) + ([text[0]] if text else [])
    picked = {r["pid"] for r in v_top + s_top}
    v_rest = [r for r in video if r["pid"] not in picked]
    s_rest = [r for r in bsu + text if r["pid"] not in picked]
    v_bot = [min(v_rest, key=lambda r: ((r["impressions"] or 0), str(r["pid"])))] if v_rest else []
    s_bot = [min(s_rest, key=lambda r: ((r["impressions"] or 0), str(r["pid"])))] if s_rest else []
    return {"video": {"top": [_perf(r) for r in v_top], "bottom": [_perf(r) for r in v_bot]},
            "static": {"top": [_perf(r) for r in s_top], "bottom": [_perf(r) for r in s_bot]}}


def _hit_variants(rows: list[dict]) -> dict:
    """All three basis options AS DATA. No side is picked here or anywhere: the deck renders
    only the static DEMO slides until the owner decides (spec S2 open question)."""
    def _cnt(pool, col):
        return sum(1 for r in pool if (r[col] or 0) >= FB_NORTH_STARS[r["fmt"]])
    by = {f: [r for r in rows if r["fmt"] == f] for f in ("REELS", "BSU", "TEXT")}
    n = {f: len(p) for f, p in by.items()}
    total = len(rows)
    a_hits = sum(_cnt(p, "impressions_max") for p in by.values())
    b_hits = _cnt(by["REELS"], "views_max")
    c_hits = (_cnt(by["REELS"], "views_max") + _cnt(by["BSU"], "impressions_max")
              + _cnt(by["TEXT"], "impressions_max"))
    return {"basis_pending": True,
            "per_format_impressions": {f: _cnt(p, "impressions_max") for f, p in by.items()},
            "reels_views_hits": b_hits, "n": n, "total": total,
            "A_all_impressions": {"hits": a_hits, "of": total},
            "B_reels_views_only": {"hits": b_hits, "of": n["REELS"]},
            "C_per_format_labelled": {"hits": c_hits, "of": total}}


def _crossings(conn, start: str, end: str) -> dict:
    """Spec S3 / Addendum B J3, verbatim definition: published in the 4 weeks BEFORE the
    reporting week, max(before) < North Star <= max(during), impressions grain. Blind pool
    (no pre-window capture) is counted and DISCLOSED, never silently dropped."""
    hp = ",".join("?" * len(FB_MAIN_HANDLES))
    sql = f"""
        WITH pool AS (
          SELECT p.post_id pid, {_FMT_CASE} fmt, week_day(p.published_at) pub
          FROM posts p
          WHERE p.platform='facebook' AND LOWER(p.handle) IN ({hp})
            AND week_day(p.published_at) BETWEEN date(?, '-28 days') AND date(?, '-1 day'))
        SELECT pool.pid, pool.fmt, pool.pub,
          MAX(CASE WHEN date(pm.captured_at) < ? THEN pm.impressions END) before_i,
          MAX(CASE WHEN date(pm.captured_at) BETWEEN ? AND ? THEN pm.impressions END) during_i
        FROM pool LEFT JOIN post_metrics pm ON pm.post_id = pool.pid
        GROUP BY pool.pid"""
    rows = conn.execute(sql, (*FB_MAIN_HANDLES, start, start, start, start, end)).fetchall()
    cards, blind, unscoreable = [], 0, 0
    for pid, fmt, pub, before_i, during_i in rows:
        ns = FB_NORTH_STARS.get(fmt)
        if ns is None:
            unscoreable += 1     # no threshold exists — not "blind", a different absence
            continue
        if before_i is None:
            blind += 1
            continue
        if during_i is not None and before_i < ns <= during_i:
            cards.append({"fmt": fmt, "pub": pub, "ns": ns,
                          "line": f"{_NS_HUMAN[fmt]} · {_date_label(pub) or 'publish date unknown'}"
                                  f" · crossed {_NS_LABELS[fmt]} during this week"})
    cards.sort(key=lambda c: (c["pub"] or "", c["fmt"]))
    return {"cards": cards, "blind": blind, "unscoreable": unscoreable, "pool": len(rows)}


def build_fb_week(conn, week: str) -> dict:
    """The whole deck, as data. Keys:
    - performers: the shape fb_resolve_stat_cards() reads
    - tokens: {name: str | None} for every declared template token (None = ABSENT)
    - absent: structural absences the renderer enacts (slide/slot deletions)
    - hit_rate: three variants as data, basis_pending — never rendered as a live number
    """
    start_d, end_d = fb_week_bounds(week)
    start, end = start_d.isoformat(), end_d.isoformat()
    rows = _fb_cohort_rows(conn, start, end)
    unclassified = [r for r in rows if r["fmt"] == "UNCLASSIFIED"]
    counts = {"total": len(rows),
              **{f: sum(1 for r in rows if r["fmt"] == f) for f in ("REELS", "BSU", "TEXT")}}
    if unclassified:
        raise ValueError(
            f"{len(unclassified)} unclassified facebook post(s) in {week} "
            f"(content_category outside VIDEO/PHOTO/TEXT) — refusing to render a format "
            f"split that silently under-accounts (review 2026-08-02); classify upstream "
            f"or extend the format map first")
    performers = _select_performers(rows)
    crossings = _crossings(conn, start, end)
    # As-of = the FB MAIN PAGE's own data recency — never the global table's (review
    # 2026-08-02: a dead FB capture with a live IG one would otherwise stamp week-old
    # numbers "as of today").
    hp = ",".join("?" * len(FB_MAIN_HANDLES))
    asof = conn.execute(
        f"""SELECT DATE(MAX(pm.captured_at)) FROM post_metrics pm
            JOIN posts p ON p.post_id = pm.post_id
            WHERE p.platform='facebook' AND LOWER(p.handle) IN ({hp})""",
        FB_MAIN_HANDLES).fetchone()[0]

    def _slot_date(kind: str, bucket: str, idx: int) -> Optional[str]:
        lst = performers[kind][bucket]
        return lst[idx]["date_label"] if idx < len(lst) else None

    lt_absent = not crossings["cards"]

    # Token registry v2 (template = a COPY of the real deck, docs/fb-deck-template-
    # rebuild-2026-08-03): the real deck's GENERATED text footprint is exactly these four
    # values — everything else on its slides is the owner's paste or her own words. The
    # cover/vs formats are the SOURCE'S own ("July 19-25", "Vs. JULY 12-18"), not
    # fb_week_label's. Counts/crossings/asof stay computed below as payload DATA (digit-
    # match + API consumers) — they no longer have a text home on the deck.
    def _cover_range(a: date, b: date) -> str:
        if a.month == b.month:
            return f"{a.strftime('%B')} {a.day}-{b.day}"
        return f"{a.strftime('%B')} {a.day}-{b.strftime('%B')} {b.day}"

    prev_end_d = start_d - timedelta(days=1)
    prev_start_d = prev_end_d - timedelta(days=6)
    # Tier 1a (docs/fb-deck-slot-coverage-2026-08-04): the 10 computable-identity slots'
    # data rides the payload; the render side composes and places the cards. Import is
    # function-local to break the cycle (deck_fb_tier1a imports this module).
    from web import deck_fb_tier1a as t1a  # noqa: PLC0415
    tier1a = t1a.build_tier1a_payload(conn, week)
    tokens: dict[str, Optional[str]] = {
        "fb_week_range": _cover_range(start_d, end_d),
        "fb_vs_week": f"Vs. {_cover_range(prev_start_d, prev_end_d).upper()}",
        "fb_post_a_line": _slot_date("video", "top", 0),
        # S06 is the LONG-TAIL slide (the owner's own shape, and this payload's
        # long_tail_slide flag below). Its date line follows the long-tail post — the
        # same post whose images fill the S06 slots — not video top1, whose date under
        # another post's screenshots would misattribute both. None when nothing crossed:
        # empty box, never furniture.
        "fb_post_b_line": tier1a["long_tail_date_label"],
    }
    return {"week": week, "week_start": start, "week_end": end, "tier1a": tier1a,
            "platform": "facebook", "asof": asof,
            "counts": counts, "unclassified": len(unclassified),
            "performers": performers, "hit_rate": _hit_variants(rows),
            "crossings": crossings, "tokens": tokens,
            "absent": {"long_tail_slide": lt_absent,
                       "editor_credit": "structural — 0/32 confirmed on FB; slot does not exist"}}

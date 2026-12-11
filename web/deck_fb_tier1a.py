"""Facebook weekly deck — Tier 1a: the 10 data slots with COMPUTABLE post identity.

Scope is exactly the Tier-1a set from docs/fb-deck-slot-coverage-2026-08-04 (the 38-slot
inventory): the four TOP POSTS slides and both UNDERPERFOMING slides. Slots whose post is
the owner's editorial pick (S09–S12, Tier 1b) are NOT here and get no heuristic; the 15
permanently-human slots are untouched; absent means the template's grey placeholder STAYS.

The composition is the owner-approved fidelity-v2 card family
(docs/fb-card-fidelity-v2-2026-08-04): `render_card` called BYTE-UNCHANGED for the
Overview and Interactions panels, plus this module's own trend panel and wide strip drawn
in the renderer's palette. Carried forward unchanged from the approved card:

* SAVES IS NEVER RENDERED — structurally zero on FB (9,959/9,959) — the slot closes up.
* NO Interactions total — stored `engagements` is clicks-inclusive
  (78,094 = 68,237+8,651+623+583 measured exactly) and cannot equal the components shown.
* COMMENTS SHIPS HERE, diverging from the PR-#52 card layer's FB_NEVER_READ ban, because
  the owner approved the fidelity-v2 breakdown carrying it. Our figure is Meta's INSIGHTS
  counter (Sprout); Business Suite shows the post-surface counter — same post, both Meta,
  different numbers (623 vs 425 on the $57K post). The deck names this once, on the
  source-declaration line (SRC_NOTE), never silently.
* Trend: LINEAR day axis (never Meta's log 15m→7d — daily data must not dress as
  sub-hourly); grain labelled ON the chart, size-fitted so it cannot clip; minimum
  MIN_CHART_POINTS valid daily captures or NO chart panel; a NULL value reaching the
  chart RAISES (skipping happens in SQL, visibly — a NULL that gets this far is a bug);
  never Meta's period=day series (it stamps today's counter onto historical dates).
* DISPLAY CONVENTION: house TRUNCATION everywhere — figures via `render_card`'s own
  formatter, chart axis labels via the same `_fmt` (1,257,495 renders 1.2M, never 1.3M).
* WATCH TIME never appears: the whole Sprout video-view-time family is pruned for FB
  (measured, docs/fb-deck-slot-coverage-2026-08-04/probes/).

Selection is deterministic and pinned by tests (tests/web/test_deck_fb_tier1a.py); the
exact rules are in `select_tier1a`'s docstring. Series reads collapse duplicate
same-instant capture rows (3-col PK admits a second source_system) with GROUP BY
captured_at + MAX(impressions), NULLs excluded in SQL — the measured Aug-3 NULL-duplicate
never becomes a point.
"""
from __future__ import annotations

from datetime import datetime, timezone
from io import BytesIO
from typing import Any, Optional

from web import deck_facebook as fb
from web.deck_cards import (BG, BORDER, CARD_H, CARD_W, INK, MUTED, _fit_size, _fmt,
                            _font, render_card)

MIN_CHART_POINTS = 2      # one dot cannot depict accrual; below this the chart is ABSENT

_S = "g3f5e9052cd7_1_"    # the template's element ids (a Drive copy preserves source ids)


def _sel(n: int) -> str:
    return f"{_S}{n}"


# slot oid -> (slide oid, composition kind, role). Kinds:
#   portrait_full  = overview + interactions + trend stacked (the approved v2 card shape)
#   landscape_ot   = overview + wide trend (interactions live in the sibling strip slot)
#   landscape_full = overview + interactions + wide trend
#   strip3         = the likes/comments/shares strip (saves slot closed up)
TIER1A_SLOTS: dict[str, tuple[str, str, str]] = {
    _sel(39): (_sel(35), "landscape_ot", "video_top0"),        # S05 overview collage
    _sel(40): (_sel(35), "strip3", "video_top0"),              # S05 strip
    _sel(51): (_sel(47), "landscape_ot", "long_tail"),         # S06 overview (long-tail)
    _sel(52): (_sel(47), "strip3", "long_tail"),               # S06 strip
    _sel(64): (_sel(59), "portrait_full", "text_top0"),        # S07 tall overview
    _sel(73): (_sel(68), "landscape_full", "text_top1"),       # S08 left
    _sel(74): (_sel(68), "landscape_full", "text_top2"),       # S08 right
    _sel(131): (_sel(125), "landscape_full", "static_bottom0"),  # S13 left (static)
    _sel(130): (_sel(125), "landscape_full", "video_bottom0"),   # S13 right (reel)
    _sel(140): (_sel(135), "portrait_full", "static_bottom1"),   # S14 tall overview
}

# Designed same-post slot pairs (overview + its strip). Any OTHER sharing is a defect.
SHARED_POST_PAIRS: tuple[tuple[str, str], ...] = (
    (_sel(39), _sel(40)), (_sel(51), _sel(52)),
)

# The SOURCE deck's slot geometry, PT (Phase-A digest, docs/fb-deck-template-rebuild-
# 2026-08-03/probes/src_digest.json). NEEDED because the template's own creation step
# (replaceImage of the grey placeholder) RE-NORMALIZED each element's box to the
# placeholder's fitted bounds — the PR-#58 finding — so the template copy's slot boxes
# are NOT the owner's geometry. After placing a card, `apply_tier1a` reads the element's
# LIVE decomposition and sets an ABSOLUTE transform to the aspect-fit of the actual PNG
# inside THIS box (never copying template transforms — the same PR-#58 rule).
TIER1A_GEOM: dict[str, tuple[float, float, float, float]] = {
    _sel(39): (0.0, 89.8, 421.3, 229.6),
    _sel(40): (0.0, 330.5, 273.7, 36.8),
    _sel(51): (0.0, 89.8, 432.0, 228.7),
    _sel(52): (0.0, 330.5, 273.3, 37.9),
    _sel(64): (12.0, 60.5, 275.8, 333.2),
    _sel(73): (0.0, 68.3, 355.7, 278.8),
    _sel(74): (358.7, 68.3, 357.3, 280.0),
    _sel(131): (3.4, 48.5, 361.6, 205.3),
    _sel(130): (367.0, 48.5, 356.4, 211.9),
    _sel(140): (12.0, 60.5, 273.6, 333.1),
}


def fit_box(img_w: int, img_h: int,
            box: tuple[float, float, float, float]) -> tuple[float, float, float, float]:
    """Aspect-preserving fit of an image into a slot box, centered — the target VISUAL
    rectangle for the placed card. Pure; pinned by test."""
    x, y, w, h = box
    s = min(w / img_w, h / img_h)
    fw, fh = img_w * s, img_h * s
    return (x + (w - fw) / 2, y + (h - fh) / 2, fw, fh)

_METRIC_COLS = ("impressions", "reach", "likes", "comments", "shares")

SRC_NOTE_OID = "fb_src_note"
SRC_NOTE_SLIDE = _sel(9)      # S02 — beside the owner's own Business Suite paste target


def src_note_text(asof: Optional[str]) -> str:
    """The deck's ONE source declaration (C4): which system, what basis, and the counter
    difference where it will actually be noticed (comments diverge most visibly)."""
    stamp = f", as of {asof}" if asof else ""
    return (f"All figures: Sprout Social, reading Meta's insights counters{stamp}. "
            f"Meta Business Suite shows Meta's post-surface counters, which can differ "
            f"for the same post — comments most visibly.")


# --------------------------------------------------------------------------- #
# Selection (C2) — deterministic, pinned
# --------------------------------------------------------------------------- #
def _ranked(rows: list[dict], fmt: Optional[str] = None,
            fmts: Optional[tuple[str, ...]] = None) -> list[dict]:
    pool = [r for r in rows if r["impressions"] is not None
            and (r["fmt"] == fmt if fmt else r["fmt"] in (fmts or ()))]
    return sorted(pool, key=fb._rank_key)      # impressions DESC, tie post_id ASC


def _long_tail_pick(conn: Any, start: str, end: str) -> Optional[dict]:
    """The S06 post: published in the 28 days BEFORE the week, crossed its format's
    North Star DURING it (max(before) < NS <= max(during), impressions grain — the
    spec-S3 definition verbatim). Pick: highest during-impressions, tie post_id ASC.
    None when nothing crossed (her deck's shape varies week to week; so does ours)."""
    hp = ",".join("?" * len(fb.FB_MAIN_HANDLES))
    sql = f"""
        WITH pool AS (
          SELECT p.post_id pid, {fb._FMT_CASE} fmt, p.published_at published_at,
                 week_day(p.published_at) pub
          FROM posts p
          WHERE p.platform='facebook' AND LOWER(p.handle) IN ({hp})
            AND week_day(p.published_at) BETWEEN date(?, '-28 days') AND date(?, '-1 day'))
        SELECT pool.pid, pool.fmt, pool.published_at, pool.pub,
          MAX(CASE WHEN date(pm.captured_at) < ? THEN pm.impressions END) before_i,
          MAX(CASE WHEN date(pm.captured_at) BETWEEN ? AND ? THEN pm.impressions END) during_i
        FROM pool LEFT JOIN post_metrics pm ON pm.post_id = pool.pid
        GROUP BY pool.pid"""
    rows = conn.execute(sql, (*fb.FB_MAIN_HANDLES, start, start, start, start, end))
    crossers = []
    for pid, fmt, published_at, pub, before_i, during_i in rows:
        ns = fb.FB_NORTH_STARS.get(fmt)
        if ns is None or before_i is None or during_i is None:
            continue
        if before_i < ns <= during_i:
            crossers.append({"pid": pid, "fmt": fmt, "published_at": published_at,
                             "pub": pub, "during_i": during_i})
    crossers.sort(key=lambda c: (-c["during_i"], str(c["pid"])))
    return crossers[0] if crossers else None


def select_tier1a(conn: Any, week: str) -> dict[str, Optional[dict]]:
    """role -> cohort row (or the long-tail dict), or None (absent).

    Pinned rules, all deterministic:
    * pools = `fb._fb_cohort_rows` for the week; only rows with non-None latest
      impressions; ranked by `fb._rank_key` (impressions DESC, tie post_id ASC).
    * video_top0 = REELS rank 1 (same post as the deck's S05 token line).
    * text_top0/1/2 = TEXT ranks 1..3 (top0 is the deck's existing static TEXT pick).
    * long_tail = `_long_tail_pick` (S06; matches the payload's long_tail_slide concept).
    * bottoms EXCLUDE every post used above PLUS the selector's own picked set
      (video ranks 1–2, BSU rank 1 — `_select_performers`' picks), so a Tier-1a
      bottom can never also be a top anywhere on the deck. Note: when TEXT ranks
      2–3 are also the lowest statics, this makes our static bottom differ from
      `_select_performers`' s_bot — deliberate, a post shown as a top is never
      also shown as a bottom.
    * static_bottom0/1 = lowest, next-lowest of BSU+TEXT remainder (impressions ASC,
      tie post_id ASC); video_bottom0 = lowest REELS remainder.
    """
    a, b = fb.fb_week_bounds(week)
    rows = fb._fb_cohort_rows(conn, a.isoformat(), b.isoformat())
    video = _ranked(rows, fmt="REELS")
    bsu = _ranked(rows, fmt="BSU")
    text = _ranked(rows, fmt="TEXT")
    statics = _ranked(rows, fmts=("BSU", "TEXT"))

    sel: dict[str, Optional[dict]] = {
        "video_top0": video[0] if video else None,
        "text_top0": text[0] if len(text) > 0 else None,
        "text_top1": text[1] if len(text) > 1 else None,
        "text_top2": text[2] if len(text) > 2 else None,
        "long_tail": _long_tail_pick(conn, a.isoformat(), b.isoformat()),
    }
    used = {r["pid"] for r in video[:2]} | {r["pid"] for r in bsu[:1]} \
        | {r["pid"] for r in text[:3]}
    s_rest = sorted([r for r in statics if r["pid"] not in used],
                    key=lambda r: (r["impressions"], str(r["pid"])))
    v_rest = sorted([r for r in video if r["pid"] not in used],
                    key=lambda r: (r["impressions"], str(r["pid"])))
    sel["static_bottom0"] = s_rest[0] if len(s_rest) > 0 else None
    sel["static_bottom1"] = s_rest[1] if len(s_rest) > 1 else None
    sel["video_bottom0"] = v_rest[0] if v_rest else None
    return sel


_ABSENT_REASON = {
    "video_top0": "no REELS post with captured impressions this week",
    "text_top0": "no TEXT post with captured impressions this week",
    "text_top1": "fewer than 2 TEXT posts this week",
    "text_top2": "fewer than 3 TEXT posts this week",
    "long_tail": "no prior-week post crossed its North Star during this week",
    "static_bottom0": "no unpicked static post left for a bottom",
    "static_bottom1": "fewer than 2 unpicked static posts left",
    "video_bottom0": "no unpicked reel left for a bottom",
}


def _latest(conn: Any, pid: str, col: str) -> Optional[int]:
    r = conn.execute(
        f"""SELECT pm.{col} FROM post_metrics pm
            WHERE pm.post_id=? AND pm.{col} IS NOT NULL
            ORDER BY pm.captured_at DESC LIMIT 1""", (pid,)).fetchone()
    return r[0] if r else None


def _series7d(conn: Any, pid: str, published_at: str) -> list[list]:
    """Daily capture series inside [publish, publish+7d]: NULL impressions rows are
    excluded IN SQL (never points, never interpolated), duplicate same-instant rows
    (3-col PK, second source_system) collapse via GROUP BY captured_at + MAX."""
    rows = conn.execute(
        """SELECT pm.captured_at, MAX(pm.impressions) FROM post_metrics pm
           WHERE pm.post_id=? AND pm.impressions IS NOT NULL
             AND julianday(pm.captured_at) >= julianday(?)
             AND julianday(pm.captured_at) <= julianday(?) + 7
           GROUP BY pm.captured_at ORDER BY pm.captured_at""",
        (pid, published_at, published_at)).fetchall()
    return [[c, v] for c, v in rows]


def build_tier1a_payload(conn: Any, week: str) -> dict:
    """The JSON-safe payload block: per-slot post identity + latest metrics + 7d series,
    or an ABSENT reason. Also carries the long-tail date label (the S06 token's value)."""
    sel = select_tier1a(conn, week)
    slots: dict[str, dict] = {}
    for oid, (slide, kind, role) in TIER1A_SLOTS.items():
        row = sel.get(role)
        if row is None:
            slots[oid] = {"slide": slide, "kind": kind, "role": role,
                          "absent": _ABSENT_REASON[role]}
            continue
        pid = row["pid"]
        published_at = row["published_at"]
        metrics = {c: _latest(conn, pid, c) for c in _METRIC_COLS}
        slots[oid] = {"slide": slide, "kind": kind, "role": role, "post_id": pid,
                      "published_at": published_at, "metrics": metrics,
                      "series": _series7d(conn, pid, published_at)}
    lt = sel.get("long_tail")
    return {"slots": slots,
            "long_tail_date_label": fb._date_label(lt["pub"]) if lt else None}


# --------------------------------------------------------------------------- #
# Pure builders (mutation-provable; tests pin their exact outputs)
# --------------------------------------------------------------------------- #
def _int_or_none(value: object, col: str) -> Optional[int]:
    """None passes through (absence); an int passes; ANYTHING else raises — the
    wrong-type-read defence (`_token_requests` precedent): a str/bool/float reaching a
    card must fail loud, never render as a plausible number or quiet absence."""
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"metric {col} carries {type(value).__name__} {value!r} — metric "
                        f"values are int or None; a wrong type must fail loud")
    return value


def overview_metrics(metrics: dict) -> list[tuple[str, int, str]]:
    """Views (= `impressions`, the digit-matched Meta-'Views' mapping) + Viewers
    (= `reach`). A missing metric is OMITTED — never zero. Watch time / Follows /
    Link clicks / an Interactions total are NEVER rows here."""
    out = []
    for col, glyph, label in (("impressions", "views", "Views"),
                              ("reach", "reach", "Viewers")):
        v = _int_or_none(metrics.get(col), col)
        if v is not None:
            out.append((glyph, v, label))
    return out


def interactions_metrics(metrics: dict) -> list[tuple[str, int, str]]:
    """Likes / Comments / Shares in the owner's ordering. SAVES IS NEVER A ROW (the slot
    closes up); there is NO total row. A missing metric is omitted, never zero."""
    out = []
    for col, glyph, label in (("likes", "likes", "Likes"),
                              ("comments", "comments", "Comments"),
                              ("shares", "shares", "Shares")):
        v = _int_or_none(metrics.get(col), col)
        if v is not None:
            out.append((glyph, v, label))
    return out


def chart_points(series: list, published_at: str) -> list[tuple[float, int]]:
    """[(days_since_publish, value)] from the payload series. A None value RAISES —
    NULL exclusion happens in `_series7d`'s SQL; one reaching here is a bug that must
    fail loud, never plot as 0 or get bridged over."""
    pub = _parse_ts(published_at)
    pts = []
    for cap, val in series:
        if val is None:
            raise ValueError(f"NULL impressions in chart series at {cap} — series rows "
                             f"must be filtered in SQL, never plotted or interpolated")
        pts.append(((_parse_ts(cap) - pub).total_seconds() / 86400.0, int(val)))
    return pts


def _parse_ts(s: str) -> datetime:
    iso = s.replace("Z", "+00:00")
    dt = datetime.fromisoformat(iso)
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


# --------------------------------------------------------------------------- #
# Drawing — trend panel + wide strip, house palette (read-only deck_cards constants)
# --------------------------------------------------------------------------- #
def _grain_label(n: int) -> str:
    return (f"Daily captures — {n} points; first 24h is a single point "
            f"(Meta's own chart is sub-hourly)")


def draw_trend(points: list[tuple[float, int]], w: int, h: int):
    """The views-accrual panel at (w, h): observed daily points only, linear day axis,
    grain label FITTED to the panel width (it can shrink, never clip). Axis labels use
    the house truncating formatter."""
    from PIL import Image, ImageDraw  # noqa: PLC0415 — matches render_card's own idiom

    img = Image.new("RGB", (w, h), BG)
    d = ImageDraw.Draw(img)
    d.rounded_rectangle([5, 5, w - 6, h - 6], radius=30, outline=BORDER, width=3)
    d.text((44, 30), "VIEWS TREND", font=_font(34), fill=MUTED)
    label = _grain_label(len(points))
    lf = _font(_fit_size(d, [label], 22, w - 88, min_size=12))
    d.text((44, 84), label, font=lf, fill=MUTED)

    left, right, top, bottom = 90, w - 44, 128, h - 64
    ymax = max(v for _t, v in points)
    xmax = 7.0

    def xy(t: float, v: float) -> tuple[float, float]:
        return (left + (right - left) * (t / xmax),
                bottom - (bottom - top) * (v / ymax if ymax else 0))

    poly = [xy(t, v) for t, v in points]
    d.polygon([(poly[0][0], bottom)] + poly + [(poly[-1][0], bottom)],
              fill=(232, 235, 240))
    for frac in (0.0, 0.5, 1.0):
        y = bottom - (bottom - top) * frac
        d.line([(left, y), (right, y)], fill=BORDER, width=2)
        d.text((left - 8, y - 11), _fmt(int(ymax * frac)) if frac else "0",
               font=_font(20), fill=MUTED, anchor="ra")
    for day in range(1, 8):
        x, _y = xy(day, 0)
        d.text((x, bottom + 8), f"{day}d", font=_font(20), fill=MUTED, anchor="ma")
    d.text(((left + right) / 2, h - 22), "days since publish",
           font=_font(18), fill=MUTED, anchor="mm")
    d.line(poly, fill=INK, width=4, joint="curve")
    for x, y in poly:
        d.ellipse([x - 6, y - 6, x + 6, y + 6], fill=INK, outline=BG, width=2)
    return img


def draw_strip(mets: list[tuple[str, int, str]], w: int, h: int):
    """The wide interactions strip (her deck's bottom strip, minus the saves column —
    absent metrics close up, columns re-flow). Numbers + labels only, house style."""
    from PIL import Image, ImageDraw  # noqa: PLC0415

    img = Image.new("RGB", (w, h), BG)
    d = ImageDraw.Draw(img)
    d.rounded_rectangle([3, 3, w - 4, h - 4], radius=18, outline=BORDER, width=2)
    n = len(mets)
    col = (w - 60) / n
    max_w = col - 40
    num_size = _fit_size(d, [_fmt(v) for _g, v, _l in mets], 64, max_w)
    lab_size = _fit_size(d, [label for _g, _v, label in mets], 26, max_w, min_size=16)
    for i, (_g, val, label) in enumerate(mets):
        cx = 30 + col * i + col / 2
        d.text((cx, h * 0.38), _fmt(val), font=_font(num_size), fill=INK, anchor="mm")
        d.text((cx, h * 0.76), label, font=_font(lab_size), fill=MUTED, anchor="mm")
    return img


def _to_png(img) -> bytes:
    buf = BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _open(png: bytes):
    from PIL import Image  # noqa: PLC0415
    return Image.open(BytesIO(png))


def compose_slot(kind: str, metrics: dict, series: list,
                 published_at: str) -> Optional[bytes]:
    """One slot's PNG, or None = ABSENT (the placeholder stays). Degradation is
    structural: a missing panel narrows the composition; nothing renders empty boxes,
    zeros, or a chart with fewer than MIN_CHART_POINTS points."""
    from PIL import Image  # noqa: PLC0415

    ov_m = overview_metrics(metrics)
    ov = render_card("Overview", ov_m) if ov_m else None
    ix_m = interactions_metrics(metrics)
    ix = render_card("Interactions", ix_m) if ix_m else None
    pts = chart_points(series, published_at) if series else []
    has_trend = len(pts) >= MIN_CHART_POINTS

    if kind == "strip3":
        return _to_png(draw_strip(ix_m, 1520, 205)) if ix_m else None

    if kind == "portrait_full":
        panels = [p for p in (ov, ix) if p]
        imgs = [_open(p) for p in panels]
        if has_trend:
            imgs.append(draw_trend(pts, CARD_W, CARD_H))
        if not imgs:
            return None
        canvas = Image.new("RGB", (CARD_W, CARD_H * len(imgs)), BG)
        for i, im in enumerate(imgs):
            canvas.paste(im, (0, CARD_H * i))
        return _to_png(canvas)

    if kind in ("landscape_ot", "landscape_full"):
        top: list = []
        if ov:
            top.append(_open(ov))
        if kind == "landscape_full" and ix:
            top.append(_open(ix))
        if not top and not has_trend:
            return None
        if not top:                      # trend alone: one wide panel
            return _to_png(draw_trend(pts, 1520, 480))
        if not has_trend and len(top) == 1:
            return _to_png(top[0])       # a single card, natural size
        height = CARD_H * (2 if has_trend else 1)
        canvas = Image.new("RGB", (1520, height), BG)
        if len(top) == 2:
            canvas.paste(top[0], (0, 0))
            canvas.paste(top[1], (CARD_W, 0))
        else:
            canvas.paste(top[0], ((1520 - CARD_W) // 2, 0))
        if has_trend:
            canvas.paste(draw_trend(pts, 1520, CARD_H), (0, CARD_H))
        return _to_png(canvas)

    raise ValueError(f"unknown composition kind {kind!r}")


# --------------------------------------------------------------------------- #
# Apply on the generated COPY (C5) — placeholders stay on absence, never deleted
# --------------------------------------------------------------------------- #
def apply_tier1a(session: Any, pid: str, payload: dict) -> dict:
    """Compose every present slot, re-host, replaceImage (CENTER_INSIDE — the card fits
    inside the owner's slot box, aspect preserved) in ONE guarded batch, then write the
    source-declaration line. NO deleteObject anywhere: an absent slot keeps the
    template's grey placeholder, and the other 28 slots are never addressed at all."""
    from web import deck_facebook_render as fbr  # noqa: PLC0415 — cycle-safe
    from web import deck_images as di  # noqa: PLC0415

    tier = payload.get("tier1a") or {}
    slots: dict[str, dict] = tier.get("slots") or {}
    pngs: dict[str, bytes] = {}
    absent: dict[str, str] = {}
    for oid, spec in slots.items():
        if oid not in TIER1A_SLOTS:
            raise ValueError(f"tier1a payload addresses non-Tier-1a slot {oid!r}")
        if "absent" in spec:
            absent[oid] = spec["absent"]
            continue
        png = compose_slot(spec["kind"], spec["metrics"], spec.get("series") or [],
                           spec["published_at"])
        if png is None:
            absent[oid] = "no renderable content (all metrics absent)"
        else:
            pngs[oid] = png

    temp_ids: list[str] = []
    filled: list[str] = []
    try:
        slot_url, temp_ids, failed = di._upload_many(
            session, [(oid, png, "image/png") for oid, png in pngs.items()])
        for oid in failed:
            absent[oid] = "re-host upload failed — placeholder kept"
        reqs = [{"replaceImage": {"imageObjectId": oid, "url": url,
                                  "imageReplaceMethod": "CENTER_INSIDE"}}
                for oid, url in slot_url.items()]
        reqs += _src_note_requests(payload)
        if reqs:
            fbr.slides_batch_update(session, pid, reqs)
        filled = sorted(slot_url)
        if filled:
            fbr.slides_batch_update(
                session, pid, _geometry_requests(session, pid, filled, pngs))
    finally:
        di._delete_many(session, temp_ids)

    return {"filled": filled, "absent": absent,
            "src_note": bool(_src_note_requests(payload))}


_EMU_PER_PT = 12700.0


def _geometry_requests(session: Any, pid: str, filled: list[str],
                       pngs: dict[str, bytes]) -> list[dict]:
    """Restore each placed card to the SOURCE slot's geometry. The template's own
    placeholder replace re-normalized every slot box (PR #58), so the card lands in a
    wrong-shaped box; this reads each element's LIVE base size on the copy and sets an
    ABSOLUTE transform to the aspect-fit of the actual PNG inside the source box."""
    r = session.get(f"{fbr_SLIDES()}/{pid}",
                    params={"fields": "slides(pageElements(objectId,size,transform))"})
    r.raise_for_status()
    base: dict[str, tuple[float, float]] = {}
    for sl in r.json().get("slides") or []:
        for el in sl.get("pageElements") or []:
            oid = el.get("objectId") or ""
            if oid in TIER1A_SLOTS:
                sz = el.get("size") or {}
                base[oid] = (_pt(sz.get("width")), _pt(sz.get("height")))
    reqs = []
    for oid in filled:
        bw, bh = base.get(oid, (0.0, 0.0))
        if not bw or not bh:
            raise RuntimeError(f"slot {oid} has no readable size on the copy — refusing "
                               f"to guess geometry")
        img = _open(pngs[oid])
        x, y, fw, fh = fit_box(img.size[0], img.size[1], TIER1A_GEOM[oid])
        reqs.append({"updatePageElementTransform": {
            "objectId": oid, "applyMode": "ABSOLUTE",
            "transform": {"scaleX": fw / bw, "scaleY": fh / bh,
                          "translateX": x, "translateY": y, "unit": "PT"}}})
    return reqs


def _pt(dim: Optional[dict]) -> float:
    if not dim:
        return 0.0
    mag = dim.get("magnitude") or 0.0
    return mag / _EMU_PER_PT if dim.get("unit") == "EMU" else float(mag)


def fbr_SLIDES() -> str:
    from web import deck_facebook_render as fbr  # noqa: PLC0415
    return fbr.SLIDES


def _src_note_requests(payload: dict) -> list[dict]:
    """createShape + insertText for the one source-declaration line (bottom of S02)."""
    text = src_note_text(payload.get("asof"))
    return [
        {"createShape": {
            "objectId": SRC_NOTE_OID, "shapeType": "TEXT_BOX",
            "elementProperties": {
                "pageObjectId": SRC_NOTE_SLIDE,
                "size": {"width": {"magnitude": 692, "unit": "PT"},
                         "height": {"magnitude": 14, "unit": "PT"}},
                "transform": {"scaleX": 1, "scaleY": 1, "translateX": 12,
                              "translateY": 388, "unit": "PT"}}}},
        {"insertText": {"objectId": SRC_NOTE_OID, "insertionIndex": 0, "text": text}},
        {"updateTextStyle": {
            "objectId": SRC_NOTE_OID, "textRange": {"type": "ALL"},
            "style": {"fontFamily": "Helvetica Neue",
                      "fontSize": {"magnitude": 7, "unit": "PT"},
                      "foregroundColor": {"opaqueColor": {"rgbColor": {
                          "red": 0.478, "green": 0.494, "blue": 0.525}}}},
            "fields": "fontFamily,fontSize,foregroundColor"}},
    ]

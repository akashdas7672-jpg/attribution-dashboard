"""Weekly Deck — 10-Week Average slide (slide 9) reconstructed tables.

The slide's two data panels are hand-captured screenshots of a manual spreadsheet — whose
Difference column carries a #VALUE! error. Pulse computes the same numbers (deck.compute_trends),
so we RECONSTRUCT both panels as PNGs (PIL, like the performer stat cards) and replaceImage them
into the master's own slots. The Difference is computed cleanly in Python upstream, so the manual
sheet's #VALUE! cannot recur.

  * _231 (the wider table slot) -> render_trends_table:      the N-previous-weeks rolling table
                                                             + the selected week's own row
  * _232 (the smaller slot)     -> render_trends_comparison:  This Week | Prior 10-Wk Avg | Difference
  * _230 (the week-range text)  -> the selected week's range (positional text update at generate)

HONESTY — these renderers only DRAW what compute_trends provides, which already encodes every
degrade: followers blank before the Sprout history starts (— in the cell, omitted from the
average), a platform's absent metric column omitted (YouTube has no reach), and a data-gap cell
(the sparse Facebook reach) shown as — not 0. Nothing is fabricated here. The rolling table's
per-cell WoW Δ% (green up / red down, like the hand-built table and the comparison block) comes
from compute_trends' wow_pct — a Δ against a data gap is None and stays a NEUTRAL blank, never
coloured. All drawn glyphs are render-verified against the resolved font (_glyph_ok): ASCII
signs, and the — blank degrades to '-' on a font that can't draw it (the hosted tofu bug).
"""
from __future__ import annotations

import io
from pathlib import Path
from typing import Optional

# Slide-9 object ids (survive drive.files.copy, confirmed via presentations.get on the master).
TABLE_SLOT = "g4098ae9ce22_0_231"        # the wider screenshot -> the rolling table
COMPARISON_SLOT = "g4098ae9ce22_0_232"   # the smaller screenshot -> the comparison block
WEEK_RANGE_SLOT = "g4098ae9ce22_0_230"   # "May 31st - june 6th" -> the selected week's range

# ONE name for one value, on both panels: the rolling table's footer and the comparison block's
# column header are the same number (compute_trends' `average`), so they must not carry two
# labels. "Prior" is not decoration — the selected week now has its own row directly above the
# footer, and the average deliberately EXCLUDES it.
AVG_LABEL = "Prior 10-Wk Avg"

# Palette (clean report table: dark header, muted grid, signed green/red difference).
BG = (255, 255, 255)
HEADER_BG = (31, 41, 55)
HEADER_INK = (244, 246, 249)
INK = (26, 28, 32)
MUTED = (120, 125, 135)
GRID = (223, 226, 231)
ROW_ALT = (247, 248, 250)
AVG_BG = (236, 239, 244)
CUR_BG = (231, 240, 255)
POS = (22, 138, 75)
NEG = (196, 52, 56)


def _font(size: int, bold: bool = False):
    from PIL import ImageFont  # noqa: PLC0415
    cands = (("/System/Library/Fonts/Supplemental/Arial Bold.ttf",
              "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
              "/Library/Fonts/Arial Bold.ttf") if bold else
             ("/System/Library/Fonts/Supplemental/Arial.ttf",
              "/System/Library/Fonts/Helvetica.ttc",
              "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
              "/Library/Fonts/Arial.ttf"))
    for path in cands:
        if Path(path).is_file():
            try:
                return ImageFont.truetype(path, size)
            except Exception:  # noqa: BLE001
                continue
    try:
        return ImageFont.load_default(size=size)
    except TypeError:
        return ImageFont.load_default()


def _glyph_ok(font, ch: str) -> bool:
    """True when `font` actually RENDERS `ch` — checked by drawing it and comparing pixels
    against a guaranteed-unmapped private-use char (a missing glyph draws the same .notdef
    tofu). Verified, never assumed: the hosted image may carry no TrueType font at all, and
    PIL's bitmap fallback covers only Latin-1 — no em dash, no ▲/▼ (the '�5.2M (�27.3%)'
    garble came from exactly that). Fails closed (False) on any probe error."""
    from PIL import Image, ImageDraw  # noqa: PLC0415

    def draw(c: str) -> bytes:
        img = Image.new("L", (48, 32), 0)
        ImageDraw.Draw(img).text((4, 4), c, font=font, fill=255)
        return img.tobytes()

    try:
        return draw(ch) != draw("\ue000")   # escaped, not a literal: invisible in editors/diffs
    except Exception:  # noqa: BLE001 — an unprobeable font gets the ASCII-safe fallback
        return False


def _dash(*fonts) -> str:
    """The honest no-data blank: the em dash when EVERY font that will draw it carries it,
    ASCII '-' otherwise — a garbled tofu cell must never ship in a deck. Regular and bold
    resolve from different candidate lists, so both must be probed (a host can have a
    regular face with the glyph while bold falls back to the Latin-1 bitmap default)."""
    return "—" if all(_glyph_ok(f, "—") for f in fonts) else "-"


def _fmt_metric(key: str, v, dash: str = "—") -> str:
    """Compact table formatting. None -> the honest blank. posts is an integer count; the
    others are compact M/K, TRUNCATED toward zero (the platform/manual-deck convention —
    IG shows 11,765,497 as 11.7M; see deck_generate.fmt_k). Truncation never overstates."""
    if v is None:
        return dash
    if isinstance(v, float):
        v = round(v)
    n = int(v)
    if key == "posts":
        return f"{n:,}"
    sign, a = ("-" if n < 0 else ""), abs(n)
    if a >= 1_000_000:
        return f"{sign}{a // 100_000 / 10:.1f}M"
    if a >= 1_000:
        return f"{sign}{a // 1_000}K"
    return str(n)


def _fmt_signed(key: str, delta, pct, dash: str = "—") -> tuple[str, tuple]:
    """The Difference cell text + colour. None -> (blank, MUTED). Else '<+/->X (<+/->Y%)'
    green/red. Signs are plain ASCII — U+2212 '−' is NOT in PIL's fallback bitmap font and
    shipped as tofu on the hosted renderer (verified by rendering; see _glyph_ok)."""
    if delta is None:
        return dash, MUTED
    mag = _fmt_metric(key, abs(delta), dash)
    sign = "+" if delta >= 0 else "-"
    pct_s = "" if pct is None else f" ({'+' if pct >= 0 else '-'}{abs(pct)}%)"
    return f"{sign}{mag}{pct_s}", (POS if delta >= 0 else NEG)


def _fmt_wow(pct) -> tuple[str, tuple]:
    """A rolling-table cell's week-over-week Δ% annotation + colour (the hand-built table's
    green-up/red-down Δ treatment, same POS/NEG as the comparison block). None -> draw nothing
    (a Δ against a data gap stays a neutral blank, never coloured). A zero Δ (including IEEE
    -0.0 — a decline smaller than the rounding step) is flat at this precision: drawn unsigned
    and NEUTRAL, claiming no direction either way. ASCII signs only."""
    if pct is None:
        return "", MUTED
    if pct == 0:   # True for -0.0 too — never a green "+0.0%" on a down week
        return "0.0%", MUTED
    return f"{'+' if pct > 0 else '-'}{abs(pct)}%", (POS if pct > 0 else NEG)


def _fmt_net(v, dash: str) -> tuple[str, tuple]:
    """The Net Followers +/- cell (the manual table's 'followers gained' row): full-precision
    signed count (+22,282 / -11,680 — the magnitudes are small enough that compaction would
    only lose information), coloured like the Δ treatment. None -> the neutral honest blank;
    an exact 0 is drawn unsigned + neutral (no direction claim). ASCII signs only."""
    if v is None:
        return dash, MUTED
    n = int(v)
    if n == 0:
        return "0", MUTED
    return f"{n:+,}", (POS if n > 0 else NEG)


def _fit_font(d, text: str, max_w: float, base: int, bold: bool = False):
    """The largest font <= `base` whose `text` fits `max_w`, measured against the RESOLVED face
    (never assumed from a char-count estimate — the hosted image resolves a different family than
    a Mac, so the same string measures differently). Floors at 18px: below that the cell is
    unreadable anyway, and overflowing a neighbouring column is the worse failure. Used for the
    footer label, which grew from '10-Wk Avg' to 'Prior 10-Wk Avg' — 218px against a 226px Week
    column here, but the hosted face is wider, so the fit is measured rather than assumed."""
    size = base
    while size > 18:
        f = _font(size, bold=bold)
        bb = d.textbbox((0, 0), text, font=f)
        if (bb[2] - bb[0]) <= max_w:
            return f
        size -= 1
    return _font(18, bold=bold)


def _png(img) -> bytes:
    buf = io.BytesIO()
    img.save(buf, "PNG")
    return buf.getvalue()


def _cell(d, x, w, y, h, text, font, fill, align="center",
          suffix="", suffix_font=None, suffix_fill=None):
    """Draw one cell's text, optionally followed by a smaller coloured `suffix` (the rolling
    table's WoW Δ% annotation). The text+suffix pair is measured and centred as a unit."""
    bb = d.textbbox((0, 0), text, font=font)
    tw, th = bb[2] - bb[0], bb[3] - bb[1]
    gap, sw, sbb = 0, 0, None
    if suffix:
        sbb = d.textbbox((0, 0), suffix, font=suffix_font)
        gap, sw = 14, sbb[2] - sbb[0]
    ty = y + (h - th) / 2 - bb[1]
    if align == "left":
        tx = x + 16
    elif align == "right":
        tx = x + w - (tw + gap + sw) - 16
    else:
        tx = x + (w - (tw + gap + sw)) / 2
    d.text((tx, ty), text, font=font, fill=fill)
    if suffix:
        sy = y + (h - (sbb[3] - sbb[1])) / 2 - sbb[1]
        d.text((tx + tw + gap, sy), suffix, font=suffix_font, fill=suffix_fill)


def render_trends_table(trends: dict) -> Optional[bytes]:
    """The rolling table: one row per previous week (oldest->newest) x the available metric columns,
    then the SELECTED week's own tinted row, then a bold Prior 10-Wk Avg footer. The footer's
    population is the ten weeks PRIOR to the selected week and excludes it — hence "Prior", and
    hence the This-Week-vs-average Difference on the sibling panel still means something. The
    selected week's row draws from trends["current"], the same dict + same formatter the
    comparison block's "This Week" column uses, so the two panels cannot disagree. That row's
    NUMBERS are drawn ONLY for a CLOSED week: trends["week_is_partial"] withholds them, so a
    figure present always means final numbers and a part-week can never sit beside settled ones.
    The band itself stays and DISCLOSES the withholding in words — the absence is stated, never
    silent, so it cannot be misread as a week with no activity.
    Each previous-week performance cell carries its week-over-week Δ% coloured
    green/red (the hand-built table's Δ treatment; posts is a plain count, no Δ). When the
    followers column shows, a Net +/- column rides beside it (the manual table's 'followers
    gained' row) — signed, coloured, honest blanks where history is missing. A no-data cell
    stays a NEUTRAL muted blank — never coloured. Returns PNG bytes (or None if nothing to draw)."""
    keys = trends.get("metric_keys") or []
    rows = trends.get("rows") or []
    if not keys or not rows:
        return None
    from PIL import Image, ImageDraw  # noqa: PLC0415

    # Display columns: metric_keys, with the derived Net +/- spliced in after followers.
    # (followers_net is deliberately NOT in metric_keys — the comparison block ignores it.)
    cols: list[str] = []
    for k in keys:
        cols.append(k)
        if k == "followers":
            cols.append("followers_net")
    col_label = {**(trends.get("metric_labels") or {}), "followers_net": "Net +/-"}

    headers = ["Week"] + [col_label.get(k, k) for k in cols]
    # The selected week rides as its own row beneath the trailing baseline (chronological,
    # newest last). It is NOT in `rows` and NOT in `average` — the footer stays the ten weeks
    # PRIOR to it, which is the only reason the This-Week-vs-average Difference means anything.
    #
    # ONLY when that week has CLOSED. Generation is not schedule-locked to post-close (the
    # in-progress week stays selectable and generate never refuses it), and a part-week row
    # beside ten settled weeks reads as a real decline no matter how it is captioned — so an
    # in-flight week gets NO ROW here rather than a marked one. A row present therefore means
    # final numbers, and the week still appears in the comparison panel as "This Week".
    #
    # The withheld row is DISCLOSED, never silently dropped: the band keeps its place in the
    # layout and states what is missing and why, so a reader cannot mistake the absence for a
    # week that had no activity. Keeping the band also holds the geometry identical between the
    # two states — a settled render is byte-for-byte what it would have been.
    current = trends.get("current") or None
    suppressed = bool(current) and bool(trends.get("week_is_partial"))
    band = current                       # the selected week occupies a band either way
    if suppressed:
        current = None                   # ...but its NUMBERS are withheld
    n_rows = len(rows) + (3 if band else 2)  # header + weeks [+ current/disclosure] + avg footer
    # Legibility (DejaVu ships in the hosted image now): taller canvas = real row padding at
    # the same slot width; CENTER_INSIDE letterboxes the slight aspect change harmlessly.
    W, H = 2208, 660        # matching the wider slot (_231)
    img = Image.new("RGB", (W, H), BG)
    d = ImageDraw.Draw(img)

    pad = 10
    week_w = 250
    metric_w = (W - 2 * pad - week_w) / len(cols)
    def colx(i): return pad + (0 if i == 0 else week_w + metric_w * (i - 1))
    def colw(i): return week_w if i == 0 else metric_w
    rowh = (H - 2 * pad) / n_rows
    y0 = pad

    hf, cf, cfb = _font(30, bold=True), _font(28), _font(28, bold=True)
    df = _font(23)                       # the smaller WoW Δ% annotation
    dash = _dash(cf, cfb)                # render-verified against BOTH drawing fonts

    # header (bold, larger)
    d.rectangle([pad, y0, W - pad, y0 + rowh], fill=HEADER_BG)
    for i, htext in enumerate(headers):
        _cell(d, colx(i), colw(i), y0, rowh, htext, hf, HEADER_INK, "left" if i == 0 else "center")

    # week rows (bold week labels — row identity scans like the comparison's Metric column)
    for ri, row in enumerate(rows):
        y = y0 + rowh * (ri + 1)
        if ri % 2:
            d.rectangle([pad, y, W - pad, y + rowh], fill=ROW_ALT)
        wk = row["week"].split("-")[-1]                       # 'W15'
        _cell(d, colx(0), colw(0), y, rowh, f"{wk}  {row['range']}", cfb, INK, "left")
        for i, k in enumerate(cols):
            if k == "followers_net":
                net_text, net_col = _fmt_net(row.get("followers_net"), dash)
                _cell(d, colx(i + 1), colw(i + 1), y, rowh, net_text, cf, net_col)
                continue
            val = row.get(k)
            wow_text, wow_col = _fmt_wow((row.get("wow_pct") or {}).get(k) if k != "posts" else None)
            _cell(d, colx(i + 1), colw(i + 1), y, rowh, _fmt_metric(k, val, dash),
                  cf, INK if val is not None else MUTED,
                  suffix=wow_text, suffix_font=df, suffix_fill=wow_col)

    # The selected week's own row (closed weeks only — see above): same values, same formatter as
    # the comparison block's "This Week" column (both read trends["current"]), so the two panels
    # cannot print different digits for the same figure. Tinted (CUR_BG) so it reads as the
    # subject, not another baseline week. No WoW Δ suffix and no Net +/-: `current` is not a
    # rolling row and carries neither (slide 8 owns This-Week WoW).
    if band:
        y = y0 + rowh * (len(rows) + 1)
        d.rectangle([pad, y, W - pad, y + rowh], fill=CUR_BG)
        bwk = str(band.get("week", "")).split("-")[-1]
        label = f"{bwk}  {band.get('range', '')}"
    if suppressed:
        # THE DISCLOSURE. week_is_partial is true for a week that has not finished OR whose data
        # has not fully synced, so the wording names both — a reader must not have to guess which,
        # and must never read the gap as "this week did nothing". Spans the full table width
        # because there are no per-metric numbers to sit under. Muted + unbold: it is a note about
        # the table, not a row of it, and nothing here can be mistaken for a figure.
        _cell(d, colx(0), W - 2 * pad, y, rowh,
              f"{label}  —  current week omitted: in progress or not fully synced",
              cf, MUTED, "left")
    elif band:
        _cell(d, colx(0), colw(0), y, rowh, label, cfb, INK, "left")
        for i, k in enumerate(cols):
            if k == "followers_net":
                # EMPTY, not "—". The dash is this module's no-DATA glyph, and the data is not
                # missing — this row simply carries no week-over-week derivation, exactly like
                # its (also blank) Δ% cells. Drawing "—" here would claim a gap that isn't there.
                continue
            val = current.get(k)
            _cell(d, colx(i + 1), colw(i + 1), y, rowh, _fmt_metric(k, val, dash),
                  cfb, INK if val is not None else MUTED)

    # avg footer — "Prior" is load-bearing now that the selected week sits directly above it:
    # unqualified "10-Wk Avg" would read as including the row above (every number true, the
    # layout lying). The comparison block's column header carries the SAME label — one value,
    # one name, on both surfaces. Measured + shrunk to fit rather than assumed.
    # Keyed off `band`, NOT `current`: a suppressed week still occupies its band, so keying this
    # off the (nulled) `current` would drop the footer onto the band and paint over the disclosure.
    y = y0 + rowh * (len(rows) + (2 if band else 1))
    d.rectangle([pad, y, W - pad, y + rowh], fill=AVG_BG)
    _cell(d, colx(0), colw(0), y, rowh, AVG_LABEL,
          _fit_font(d, AVG_LABEL, colw(0) - 24, 28, bold=True), INK, "left")
    for i, k in enumerate(cols):
        avg_v = (trends.get("average") or {}).get(k)
        if k == "followers_net":
            # the average net keeps its sign but stays footer-neutral (INK) like its siblings
            text = dash if avg_v is None else f"{int(round(avg_v)):+,}"
            _cell(d, colx(i + 1), colw(i + 1), y, rowh, text,
                  cfb, INK if avg_v is not None else MUTED)
            continue
        _cell(d, colx(i + 1), colw(i + 1), y, rowh, _fmt_metric(k, avg_v, dash),
              cfb, INK if avg_v is not None else MUTED)

    # grid — column separators run the full height EXCEPT through the disclosure band, whose one
    # sentence spans every column (a rule drawn across it would read as empty metric cells, i.e.
    # as zeroes, which is the misreading the disclosure exists to prevent). Horizontal rules are
    # unaffected: they still bound the band as its own row.
    band_top = y0 + rowh * (len(rows) + 1)
    for i in range(len(headers) + 1):
        x = colx(i) if i < len(headers) else W - pad
        if suppressed and 0 < i < len(headers):
            d.line([x, y0, x, band_top], fill=GRID, width=1)
            d.line([x, band_top + rowh, x, y0 + rowh * n_rows], fill=GRID, width=1)
        else:
            d.line([x, y0, x, y0 + rowh * n_rows], fill=GRID, width=1)
    for r in range(n_rows + 1):
        yy = y0 + rowh * r
        d.line([pad, yy, W - pad, yy], fill=GRID, width=1)
    return _png(img)


def render_trends_comparison(trends: dict) -> Optional[bytes]:
    """The comparison block: one row per metric, columns This Week | Prior 10-Wk Avg | Difference. The
    Difference is the clean (current - average) from compute_trends, signed + coloured (the panel
    that fixes the manual sheet's #VALUE!). Returns PNG bytes (or None if no metrics)."""
    keys = trends.get("metric_keys") or []
    if not keys:
        return None
    from PIL import Image, ImageDraw  # noqa: PLC0415
    comp = trends.get("comparison") or {}
    cur = trends.get("current") or {}
    avg = trends.get("average") or {}
    labels = trends.get("metric_labels") or {}

    headers = ["Metric", "This Week", AVG_LABEL, "Difference"]
    n_rows = len(keys) + 1
    W, H = 2208, 650        # ~3.4:1, matching the smaller slot (_232)
    img = Image.new("RGB", (W, H), BG)
    d = ImageDraw.Draw(img)
    pad = 10
    label_w = 430
    diff_w = 720
    mid_w = (W - 2 * pad - label_w - diff_w) / 2
    widths = [label_w, mid_w, mid_w, diff_w]
    xs = [pad]
    for w in widths[:-1]:
        xs.append(xs[-1] + w)
    rowh = (H - 2 * pad) / n_rows
    y0 = pad
    # Legibility pass: DejaVu ships in the hosted image now — larger cells, bold labels.
    hf, cf, cfb = _font(34, bold=True), _font(33), _font(33, bold=True)
    dash = _dash(cf, cfb)                # render-verified against BOTH drawing fonts

    d.rectangle([pad, y0, W - pad, y0 + rowh], fill=HEADER_BG)
    for i, htext in enumerate(headers):
        _cell(d, xs[i], widths[i], y0, rowh, htext, hf, HEADER_INK, "left" if i == 0 else "center")

    for ri, k in enumerate(keys):
        y = y0 + rowh * (ri + 1)
        if ri % 2:
            d.rectangle([pad, y, W - pad, y + rowh], fill=ROW_ALT)
        c = comp.get(k, {})
        _cell(d, xs[0], widths[0], y, rowh, labels.get(k, k), cfb, INK, "left")
        _cell(d, xs[1], widths[1], y, rowh, _fmt_metric(k, cur.get(k), dash),
              cf, INK if cur.get(k) is not None else MUTED)
        _cell(d, xs[2], widths[2], y, rowh, _fmt_metric(k, avg.get(k), dash),
              cf, INK if avg.get(k) is not None else MUTED)
        dtext, dcol = _fmt_signed(k, c.get("delta"), c.get("pct"), dash)
        _cell(d, xs[3], widths[3], y, rowh, dtext, cfb, dcol)

    for i in range(len(headers) + 1):
        x = xs[i] if i < len(xs) else W - pad
        d.line([x, y0, x, y0 + rowh * n_rows], fill=GRID, width=1)
    for r in range(n_rows + 1):
        yy = y0 + rowh * r
        d.line([pad, yy, W - pad, yy], fill=GRID, width=1)
    return _png(img)


def resolve_trend_cards(trends: dict) -> dict[str, bytes]:
    """{slot: png_bytes} for the two slide-9 panels that render. Pure (PIL only). A slot whose
    render returns None (no data) is simply absent — the injector then leaves that slot untouched.
    A render EXCEPTION (a PIL/font glitch) is caught + LOGGED (so a stale sample left in place is
    debuggable) and that slot is skipped — it never aborts the deck."""
    import sys  # noqa: PLC0415
    out: dict[str, bytes] = {}
    for slot, render in ((TABLE_SLOT, render_trends_table), (COMPARISON_SLOT, render_trends_comparison)):
        try:
            png = render(trends)
            if png:
                out[slot] = png
        except Exception as exc:  # noqa: BLE001 — a render glitch must not abort the whole deck
            print(f"[deck_trends] WARNING: {render.__name__} failed ({exc}); slot {slot} left as "
                  "the original sample", file=sys.stderr)
    return out


def inject_trends(session, presentation_id: str, trends: dict,
                  week_range_text: Optional[str] = None) -> dict:
    """Replace the slide-9 table screenshots with the reconstructed PNGs + set the week-range text,
    on the COPY (master untouched). Reuses deck_images' Drive upload/replace/cleanup. UNLIKE the
    per-performer panels, a render/upload MISS here LEAVES the original sample (a rare PIL/Drive
    failure shouldn't blank the whole slide); it is logged. Re-hosted temp Drive files are always
    cleaned in `finally`."""
    import sys  # noqa: PLC0415
    from web import deck_images as di  # noqa: PLC0415 — reuse the upload/replace/cleanup helpers
    cards = resolve_trend_cards(trends)
    items = [(s, cards[s], "image/png") for s in (TABLE_SLOT, COMPARISON_SLOT) if cards.get(s)]

    def _wr_ops() -> list[dict]:
        return [{"deleteText": {"objectId": WEEK_RANGE_SLOT, "textRange": {"type": "ALL"}}},
                {"insertText": {"objectId": WEEK_RANGE_SLOT, "insertionIndex": 0,
                                "text": week_range_text}}]

    temp_ids: list[str] = []
    filled: list[str] = []
    week_range_set = False
    try:
        # Re-host the present table PNGs concurrently, then apply the replaceImages + the week-range
        # text swap in ONE batchUpdate. UNLIKE the delete-on-miss panels, a MISS here LEAVES the
        # original sample (a rare PIL/Drive failure shouldn't blank slide 9) — so the fallback
        # retries per-op and never deletes.
        slot_url, temp_ids, _failed = di._upload_many(session, items)
        reqs = [{"replaceImage": {"imageObjectId": s, "url": url, "imageReplaceMethod": "CENTER_INSIDE"}}
                for s, url in slot_url.items()]
        if week_range_text:
            reqs += _wr_ops()
        if reqs:
            try:
                di._batch_update(session, presentation_id, reqs)   # fast path: one combined write
                filled = list(slot_url)
                week_range_set = bool(week_range_text)
            except Exception as exc:  # noqa: BLE001 — fall back per-op, LEAVING the sample on a miss
                print(f"[deck_trends] WARNING: batched inject failed ({exc}); retrying per-slot",
                      file=sys.stderr)
                for s, url in slot_url.items():
                    try:
                        di._replace_image(session, presentation_id, s, url, "CENTER_INSIDE")
                        filled.append(s)
                    except Exception as e2:  # noqa: BLE001 — leave this slot's sample
                        print(f"[deck_trends] WARNING: slot {s} inject failed ({e2}); left as sample",
                              file=sys.stderr)
                if week_range_text:
                    try:
                        di._batch_update(session, presentation_id, _wr_ops())
                        week_range_set = True
                    except Exception as e3:  # noqa: BLE001 — leave the sample week range
                        print(f"[deck_trends] WARNING: week-range update failed ({e3}); left as sample",
                              file=sys.stderr)
        return {"filled": filled, "week_range_set": week_range_set}
    finally:
        cleaned = di._delete_many(session, temp_ids)
        if cleaned != len(temp_ids):
            import sys  # noqa: PLC0415
            print(f"[deck_trends] WARNING: cleaned {cleaned}/{len(temp_ids)} temp Drive files",
                  file=sys.stderr)

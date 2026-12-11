"""Weekly Deck — reconstructed Sprout-style stats cards (refinement C).

The original deck's right panel is a hand-captured screenshot of Sprout's analytics UI. Pulse
can't fetch that rendered panel, but it HAS the underlying per-post numbers — so we RECONSTRUCT it
as a styled PNG (rendered with PIL, like a card), then replaceImage it into the master's right-hand
panel slots (web/deck_images.py). Two stacked cards per performer:

  * engagement card  -> Likes · Comments · Shares     (the Sprout engagement row)
  * overview card    -> Views · Interactions · Reach   (the Sprout Overview block)

HONESTY: per-LINE degrade — a metric is shown only when Pulse actually carries it. Saves is
ingested from Sprout (lifetime.saves) where the network reports it and rendered per-line like the
rest — omitted (never fabricated) on posts/platforms without it. Profile activity and the
Top-sources-of-views bars are NOT stored, so they are NEVER rendered. YouTube reports no reach, so
its overview card drops the Reach line. A performer with no usable metrics renders no card (its
slot is deleted).
"""
from __future__ import annotations

import io
from pathlib import Path
from typing import Optional

ROOT = Path(__file__).resolve().parent.parent

# Palette (Sprout-ish: light card, dark numerals, muted labels, slate icons).
BG = (247, 248, 250)
BORDER = (224, 226, 231)
INK = (28, 30, 34)
MUTED = (122, 126, 134)
ICON = (74, 92, 110)
HEART = (224, 36, 94)

CARD_W, CARD_H = 760, 480   # ~3:2, matching the master's right-panel slots


def _fmt(n: Optional[float]) -> str:
    # Truncated, never rounded up — the platform/manual-deck convention (deck_generate.fmt_k).
    if n is None:
        return ""
    n = int(n)
    sign, a = ("-" if n < 0 else ""), abs(n)
    if a >= 1_000_000:
        return f"{sign}{a // 100_000 / 10:.1f}M"
    if a >= 1_000:
        return f"{sign}{a // 100 / 10:.1f}K"
    return str(n)


def _font(size: int):
    from PIL import ImageFont  # noqa: PLC0415
    for path in ("/System/Library/Fonts/Supplemental/Arial Bold.ttf",
                 "/System/Library/Fonts/Helvetica.ttc",
                 "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
                 "/Library/Fonts/Arial.ttf"):
        if Path(path).is_file():
            try:
                return ImageFont.truetype(path, size)
            except Exception:  # noqa: BLE001
                continue
    try:
        return ImageFont.load_default(size=size)
    except TypeError:
        return ImageFont.load_default()


# --------------------------------------------------------------------------- #
# Metric glyphs (simple, recognizable, drawn — no external assets)
# --------------------------------------------------------------------------- #
def _heart(d, cx, cy, r):
    d.ellipse([cx - r, cy - r * 0.75, cx, cy + r * 0.25], fill=HEART)
    d.ellipse([cx, cy - r * 0.75, cx + r, cy + r * 0.25], fill=HEART)
    d.polygon([(cx - r * 0.92, cy - r * 0.1), (cx + r * 0.92, cy - r * 0.1), (cx, cy + r)], fill=HEART)


def _bubble(d, cx, cy, r):
    d.rounded_rectangle([cx - r, cy - r * 0.8, cx + r, cy + r * 0.4], radius=r * 0.35, fill=ICON)
    d.polygon([(cx - r * 0.55, cy + r * 0.3), (cx - r * 0.05, cy + r * 0.3), (cx - r * 0.6, cy + r)], fill=ICON)


def _share(d, cx, cy, r):
    w = max(4, int(r / 6))
    d.line([(cx - r * 0.6, cy + r * 0.7), (cx + r * 0.5, cy - r * 0.6)], fill=ICON, width=w)
    d.polygon([(cx + r * 0.65, cy - r * 0.75), (cx + r * 0.7, cy + r * 0.05), (cx - r * 0.05, cy - r * 0.55)], fill=ICON)


def _eye(d, cx, cy, r):
    d.ellipse([cx - r, cy - r * 0.62, cx + r, cy + r * 0.62], outline=ICON, width=max(4, int(r / 7)))
    d.ellipse([cx - r * 0.34, cy - r * 0.34, cx + r * 0.34, cy + r * 0.34], fill=ICON)


def _bolt(d, cx, cy, r):
    d.polygon([(cx - r * 0.15, cy - r), (cx + r * 0.5, cy - r), (cx + r * 0.02, cy - r * 0.05),
               (cx + r * 0.42, cy - r * 0.05), (cx - r * 0.4, cy + r), (cx - r * 0.02, cy - r * 0.12),
               (cx - r * 0.5, cy - r * 0.12)], fill=ICON)


def _person(d, cx, cy, r):
    d.ellipse([cx - r * 0.42, cy - r, cx + r * 0.42, cy - r * 0.16], fill=ICON)        # head
    d.pieslice([cx - r * 0.78, cy - r * 0.1, cx + r * 0.78, cy + r * 1.4], 180, 360, fill=ICON)  # shoulders


def _bookmark(d, cx, cy, r):
    w = r * 0.6
    d.polygon([(cx - w, cy - r), (cx + w, cy - r), (cx + w, cy + r),
               (cx, cy + r * 0.4), (cx - w, cy + r)], fill=ICON)


_GLYPHS = {"likes": _heart, "comments": _bubble, "shares": _share,
           "views": _eye, "interactions": _bolt, "reach": _person, "saves": _bookmark}


# --------------------------------------------------------------------------- #
# Card rendering
# --------------------------------------------------------------------------- #
def _png_bytes(img) -> bytes:
    buf = io.BytesIO()
    img.save(buf, "PNG")
    return buf.getvalue()


COL_GUTTER = 28   # minimum clear space between adjacent column contents (collision guard)


def _fit_size(d, texts: list[str], start_size: int, max_w: float, min_size: int = 26,
              step: int = 4) -> int:
    """The largest font size (<= start_size) at which EVERY string in `texts` fits max_w.
    ONE size for the whole row — uniform numerals that can never run into a neighbouring
    column, whatever the digit count (the '826.1K39.7K538.8K' collision: 70px numerals in a
    ~226px column). Bottoms out at min_size (a 6-char compact value always fits there)."""
    size = start_size
    while size > min_size:
        f = _font(size)
        if all(d.textbbox((0, 0), t, font=f)[2] <= max_w for t in texts):
            return size
        size -= step
    return min_size


def render_card(title: str, metrics: list[tuple[str, int, str]],
                receipt: Optional[str] = None) -> Optional[bytes]:
    """metrics = [(glyph_key, value, label), ...] — already per-line degraded by the caller.
    Returns PNG bytes, or None when there's nothing to show (so the caller deletes the slot).
    Every metric owns a fixed-width column; the numeral row shares ONE size fitted to the
    widest value so columns stay aligned and can never collide. `receipt` (optional) is the
    one-line classification receipt drawn opposite the title — the Reel cards carry the
    day-bucket math that made them curated (team ask 2026-07-20)."""
    metrics = [m for m in metrics if m[1] is not None]
    if not metrics:
        return None
    from PIL import Image, ImageDraw  # noqa: PLC0415
    img = Image.new("RGB", (CARD_W, CARD_H), BG)
    d = ImageDraw.Draw(img)
    d.rounded_rectangle([5, 5, CARD_W - 6, CARD_H - 6], radius=30, outline=BORDER, width=3)
    d.text((44, 30), title.upper(), font=_font(34), fill=MUTED)
    if receipt:
        # Own line under the title (right-aligning beside it collided), fitted to the card
        # width like every other line here — long receipts shrink, never clip or wrap.
        rtxt = receipt.strip()[:96]
        rf = _font(_fit_size(d, [rtxt], 24, CARD_W - 88, min_size=13))
        d.text((44, 84), rtxt, font=rf, fill=MUTED)

    n = len(metrics)
    col = (CARD_W - 80) / n
    max_w = col - COL_GUTTER
    base_num, base_lab = (70, 32) if n <= 3 else (52, 28)
    num_size = _fit_size(d, [_fmt(v) for _k, v, _l in metrics], base_num, max_w)
    lab_size = _fit_size(d, [label for _k, _v, label in metrics], base_lab, max_w, min_size=20)
    numf, labf = _font(num_size), _font(lab_size)
    for i, (key, val, label) in enumerate(metrics):
        cx = int(44 + col * i + col / 2)
        _GLYPHS[key](d, cx, 175, 48)
        s = _fmt(val)
        bb = d.textbbox((0, 0), s, font=numf)
        # vertically centre shrunken numerals in the base-size band so rows stay aligned
        d.text((cx - (bb[2] - bb[0]) / 2, 250 + (base_num - num_size) / 2), s, font=numf, fill=INK)
        bb2 = d.textbbox((0, 0), label, font=labf)
        d.text((cx - (bb2[2] - bb2[0]) / 2, 345), label, font=labf, fill=MUTED)
    return _png_bytes(img)


def _engagement_rows(perf: dict) -> list:
    # Saves rides as a 4th per-line metric — render_card drops any None line, so posts
    # captured before the lifetime.saves ingest (or on networks without it) show 3-up.
    return [("likes", perf.get("likes"), "Likes"),
            ("comments", perf.get("comments"), "Comments"),
            ("shares", perf.get("shares"), "Shares"),
            ("saves", perf.get("saves"), "Saves")]


def _overview_rows(perf: dict) -> list:
    """Views · Interactions · (Viewers). Views/Interactions are None-able so a not-captured metric is
    omitted by render_card (never a fabricated 0); Reach is appended ONLY when > 0, so YouTube (no
    reach) drops the Viewers line. "Viewers" is Sprout's label + keeps the 3-up labels from colliding."""
    rows = [("views", perf.get("views"), "Views"),
            ("interactions", perf.get("interactions"), "Interactions")]
    if (perf.get("reach") or 0) > 0:
        rows.append(("reach", perf.get("reach"), "Viewers"))
    return rows


def engagement_card(perf: dict) -> Optional[bytes]:
    """Likes · Comments · Shares · Saves — per-line degrade (omit any metric the ingest didn't
    capture — e.g. Saves on pre-ingest snapshots or save-less networks). None when the performer
    has no engagement metrics at all."""
    return render_card("Engagement", _engagement_rows(perf))


def overview_card(perf: dict) -> Optional[bytes]:
    """Views · Interactions · Viewers — per-line honest: a not-captured (None) metric is omitted (not
    shown as 0), and YouTube drops the Viewers line (no reach). Profile activity + Top-sources are not
    stored, so they're never shown. None when the performer has no overview metrics at all.
    Reel performers carry their classification receipt on the card (statics have none)."""
    return render_card("Overview", _overview_rows(perf), receipt=perf.get("receipt"))


def resolve_stat_cards(deck: dict) -> dict[str, bytes]:
    """{engagement_slot|overview_slot: png_bytes} for every shown performer that yields a card.
    Pure (PIL only, no network). Slots absent from the map are deleted by the injector."""
    from web.deck_images import PERFORMER_PANELS  # noqa: PLC0415 — slot map lives with the injector
    out: dict[str, bytes] = {}
    for kind, bucket, idx, _post, eng, over in PERFORMER_PANELS:
        try:
            perf = deck["performers"][kind][bucket][idx]
        except (KeyError, IndexError, TypeError):
            continue
        try:
            e, o = engagement_card(perf), overview_card(perf)
        except Exception:  # noqa: BLE001 — one performer's render glitch -> its slots delete, never abort
            continue
        if e:
            out[eng] = e
        if o:
            out[over] = o
    return out

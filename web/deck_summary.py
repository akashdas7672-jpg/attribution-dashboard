"""Weekly Deck — Weekly Performance Update slide (slide 8) reconstructed summary panels.

The slide's WoW headline (Followers/Reach/Views/Interactions %) is already auto-filled by the text
tokens; its summary PANELS are hand-captured Sprout screenshots. Pulse already computes the
underlying totals (deck["wow"] + the followers block), so we RECONSTRUCT the panels from those
numbers as PNGs and replaceImage them into the slide's own slots:

  * _217 (the wide slot)  -> render_metric_bar:  the content totals (Views (Impressions) +
                             Content Interactions), big number + signed WoW delta each.
  * _218 (a tall slot)    -> render_spotlight:    Followers (current + WoW%).
  * _219 (a tall slot)    -> render_spotlight:    Accounts Reached (reach + WoW%).

HONESTY:
  * Only metrics Pulse carries are drawn. ads/organic split, demographics, top-locations,
    top-content-by-follows are NOT stored -> never shown.
  * A metric that a platform doesn't report (YouTube impressions) or that is a DATA GAP (the sparse
    Facebook reach — a week summing to 0 reach with posts present) is OMITTED, never a fabricated 0
    or a false -100%.
  * UNLIKE the 10-week tables (which always reconstruct), a summary slot we can't fill is DELETED
    (the performer-panel pattern) — we never leave the original Sprout screenshot, which would show
    a STALE wrong-week number for a metric we couldn't reconstruct.
"""
from __future__ import annotations

import io
from pathlib import Path
from typing import Optional

# Slide-8 object ids (survive drive.files.copy; confirmed via the master dump).
BAR_SLOT = "g4098ae9ce22_0_217"          # wide  -> content totals bar
FOLLOWERS_SLOT = "g4098ae9ce22_0_218"    # tall  -> Followers spotlight
REACH_SLOT = "g4098ae9ce22_0_219"        # tall  -> Accounts Reached spotlight

BG = (255, 255, 255)
BORDER = (224, 226, 231)
INK = (26, 28, 32)
MUTED = (120, 125, 135)
POS = (22, 138, 75)
NEG = (196, 52, 56)
DIVIDER = (232, 234, 238)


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


def _fmt(v) -> str:
    # Truncated, never rounded up — the platform/manual-deck convention (deck_generate.fmt_k).
    if v is None:
        return "—"
    n = int(v)
    sign, a = ("-" if n < 0 else ""), abs(n)
    if a >= 1_000_000:
        return f"{sign}{a // 100_000 / 10:.1f}M"
    if a >= 1_000:
        return f"{sign}{a // 1_000}K"
    return str(n)


def _delta(pct) -> tuple[str, tuple]:
    # ASCII '-' sign: U+2212 '−' is not in PIL's fallback bitmap font (no system TTF on the
    # hosted image) and shipped as tofu — same bug as deck_trends' Difference column.
    if pct is None:
        return "", MUTED
    return f"{'+' if pct >= 0 else '-'}{abs(pct)}%", (POS if pct >= 0 else NEG)


def _png(img) -> bytes:
    buf = io.BytesIO()
    img.save(buf, "PNG")
    return buf.getvalue()


def _centered(d, cx, y, text, font, fill):
    bb = d.textbbox((0, 0), text, font=font)
    d.text((cx - (bb[2] - bb[0]) / 2, y), text, font=font, fill=fill)


def summary_metrics(deck: dict) -> dict:
    """Pull the slide's four metrics off the existing deck payload (no new compute). Each is None
    when Pulse can't honestly report it: the platform doesn't carry it (available_metrics), or the
    current week sums to 0 (a data gap — the sparse FB reach / YT impressions / a no-data week). A
    real 0 for these performance metrics means "no data", so it's omitted, never drawn as 0."""
    wow = deck.get("wow") or {}
    avail = deck.get("available_metrics") or {}

    def metric(avail_key: str, wow_key: str, label: str) -> Optional[dict]:
        # Omit a metric the platform doesn't report (avail) or whose current week sums to 0 (a data
        # gap: sparse FB reach, YT impressions, a no-data week). 0 == "no data" for these, never drawn.
        if not avail.get(avail_key):
            return None
        d = wow.get(wow_key) or {}
        cur = d.get("current")
        return {"label": label, "value": cur, "pct": d.get("pct")} if cur else None

    fol = wow.get("followers") or {}
    followers = ({"label": "Followers", "value": fol.get("current"), "pct": fol.get("pct")}
                 if fol.get("current") else None)
    return {
        "followers": followers,
        "reach": metric("reach", "reach", "Accounts Reached"),
        "views": metric("impressions", "impressions", "Views (Impressions)"),
        "interactions": metric("interactions", "interactions", "Content Interactions"),
    }


def render_spotlight(metric: dict, w: int = 520, h: int = 1130) -> bytes:
    """A tall portrait panel: label, the big current number, the signed WoW delta."""
    from PIL import Image, ImageDraw  # noqa: PLC0415
    img = Image.new("RGB", (w, h), BG)
    d = ImageDraw.Draw(img)
    d.rounded_rectangle([6, 6, w - 7, h - 7], radius=26, outline=BORDER, width=3)
    cx = w / 2
    _centered(d, cx, h * 0.16, metric["label"].upper(), _font(34, bold=True), MUTED)
    _centered(d, cx, h * 0.40, _fmt(metric["value"]), _font(118, bold=True), INK)
    dtext, dcol = _delta(metric.get("pct"))
    if dtext:
        _centered(d, cx, h * 0.62, dtext, _font(56, bold=True), dcol)
        _centered(d, cx, h * 0.70, "vs last week", _font(28), MUTED)
    return _png(img)


def render_metric_bar(metrics: list[dict], w: int = 2208, h: int = 860) -> Optional[bytes]:
    """A wide landscape panel: each metric as label / big number / signed WoW delta, side by side
    with dividers. Returns None if there are no metrics to show (caller then deletes the slot)."""
    metrics = [m for m in metrics if m]
    if not metrics:
        return None
    from PIL import Image, ImageDraw  # noqa: PLC0415
    img = Image.new("RGB", (w, h), BG)
    d = ImageDraw.Draw(img)
    d.rounded_rectangle([6, 6, w - 7, h - 7], radius=26, outline=BORDER, width=3)
    n = len(metrics)
    col = w / n
    for i, m in enumerate(metrics):
        cx = col * i + col / 2
        if i:
            d.line([col * i, h * 0.16, col * i, h * 0.84], fill=DIVIDER, width=2)
        _centered(d, cx, h * 0.18, m["label"].upper(), _font(38, bold=True), MUTED)
        _centered(d, cx, h * 0.40, _fmt(m["value"]), _font(120, bold=True), INK)
        dtext, dcol = _delta(m.get("pct"))
        if dtext:
            _centered(d, cx, h * 0.66, f"{dtext} vs last week", _font(40, bold=True), dcol)
    return _png(img)


def resolve_summary_cards(deck: dict) -> dict[str, bytes]:
    """{slot: png_bytes} for the panels we can honestly draw. A render exception is caught + logged
    (the slot is then deleted by the injector, never left as a stale sample)."""
    import sys  # noqa: PLC0415
    m = summary_metrics(deck)
    out: dict[str, bytes] = {}
    jobs = (
        (BAR_SLOT, lambda: render_metric_bar([m["views"], m["interactions"]])),
        (FOLLOWERS_SLOT, lambda: render_spotlight(m["followers"]) if m["followers"] else None),
        (REACH_SLOT, lambda: render_spotlight(m["reach"]) if m["reach"] else None),
    )
    for slot, render in jobs:
        try:
            png = render()
            if png:
                out[slot] = png
        except Exception as exc:  # noqa: BLE001
            print(f"[deck_summary] WARNING: render for slot {slot} failed ({exc}); slot will be "
                  "deleted (no stale sample)", file=sys.stderr)
    return out


def inject_summary(session, presentation_id: str, deck: dict) -> dict:
    """Replace the slide-8 summary screenshots with the reconstructed panels, DELETING any slot we
    can't fill (absent metric or a render/upload glitch) — never leaving a stale Sprout screenshot.
    Reuses deck_images' Drive upload/replace/delete/cleanup. Master untouched; temps cleaned in
    `finally`."""
    import sys  # noqa: PLC0415
    from web import deck_images as di  # noqa: PLC0415
    cards = resolve_summary_cards(deck)
    slots = (BAR_SLOT, FOLLOWERS_SLOT, REACH_SLOT)
    items = [(s, cards[s], "image/png") for s in slots if cards.get(s)]
    temp_ids: list[str] = []
    try:
        # Re-host the present panels concurrently, then fill them + delete the absent slots in one
        # batched write (per-slot fallback). An unfilled slot is DELETED — never a stale Sprout shot.
        slot_url, temp_ids, _failed = di._upload_many(session, items)
        replacements = {s: (url, "CENTER_INSIDE") for s, url in slot_url.items()}
        deletes = [s for s in slots if s not in replacements]
        filled, deleted = di._apply_image_writes(session, presentation_id, replacements, deletes)
        return {"filled": filled, "deleted": deleted}
    finally:
        cleaned = di._delete_many(session, temp_ids)
        if cleaned != len(temp_ids):
            print(f"[deck_summary] WARNING: cleaned {cleaned}/{len(temp_ids)} temp Drive files",
                  file=sys.stderr)

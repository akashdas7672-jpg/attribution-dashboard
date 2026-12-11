"""Weekly Deck — Trial Reels slide (slide 7) reconstructed panels.

The slide's two panels are hand-captured Sprout reel-analytics screenshots (Overview + Feed
preview) for the week's trial reels. Pulse has each trial reel's metrics, so we RECONSTRUCT each
panel as a landscape composite:

  * the per-reel OVERVIEW (Views · Viewers · Likes · Comments · Shares · Interactions) — reusing the
    deck_cards metric glyphs — on the right;
  * the Feed PREVIEW (the reel image, resolved via deck_images' cache-first Graph fetch) inset on
    the left WHEN available; Facebook is opaque and Instagram needs the hosted Meta token, so a
    missing preview degrades to CARD-ONLY (the stats fill the panel) — accepted.

Selection: deck["trial_reels"] = the flagship reels with real-but-low reach (the trial proxy),
ranked by views. HONESTY: watch_time + saves are NOT stored, so they are NEVER shown; a per-line
None metric is omitted; a slot with no trial reel is DELETED (never a stale screenshot).
"""
from __future__ import annotations

import io
from pathlib import Path
from typing import Callable, Optional

# Slide-7 object ids for the two trial-reel panels (landscape ~3:2; from the master dump).
TRIAL_SLOTS = ("g4098ae9ce22_0_204", "g4098ae9ce22_0_205")

BG = (255, 255, 255)
BORDER = (224, 226, 231)
INK = (26, 28, 32)
MUTED = (120, 125, 135)
PLACEHOLDER_BG = (238, 240, 244)


def _png(img) -> bytes:
    buf = io.BytesIO()
    img.save(buf, "PNG")
    return buf.getvalue()


def render_trial_panel(reel: dict, preview_bytes: Optional[bytes] = None,
                       w: int = 1520, h: int = 1000) -> Optional[bytes]:
    """One trial reel as a landscape composite: the Feed preview inset (left, when available) + the
    Overview metric grid (right). Reuses deck_cards' glyphs/format/font. Per-line honest — a None
    metric is omitted; watch_time + saves are never drawn. None if the reel has no metrics at all."""
    from PIL import Image, ImageDraw, ImageOps  # noqa: PLC0415
    from web.deck_cards import _GLYPHS, _fmt, _font  # noqa: PLC0415 — reuse the metric glyphs

    cells = [("views", "Views", reel.get("views")), ("reach", "Viewers", reel.get("reach")),
             ("likes", "Likes", reel.get("likes")), ("comments", "Comments", reel.get("comments")),
             ("shares", "Shares", reel.get("shares")),
             ("interactions", "Interactions", reel.get("interactions"))]
    # A not-captured metric is None and drops out. REACH additionally drops on 0: unlike a
    # genuine 0 likes/comments on a reel nobody engaged with, a 0 alongside real views is
    # arithmetically impossible (reach <= impressions), so it is always a gap, never a
    # measurement — Facebook's live W27 trial reels are 2/2 reach-0 against 127,331 and
    # 41,214 views, which this filter would otherwise draw as "Viewers 0". Same rule as
    # deck_generate._reach; scoped to reach for the same reason.
    cells = [c for c in cells
             if c[2] is not None and not (c[0] == "reach" and c[2] <= 0)]
    if not cells:
        return None

    img = Image.new("RGB", (w, h), BG)
    d = ImageDraw.Draw(img)
    d.rounded_rectangle([6, 6, w - 7, h - 7], radius=28, outline=BORDER, width=3)
    pad = 44

    # Feed preview inset (left) — a portrait box, cover-fit; degrade to a labelled placeholder if
    # there's no resolvable image (FB opaque / IG without the hosted token / a decode failure).
    box_w, box_h = int(w * 0.30), h - 2 * pad
    bx, by = pad, pad
    if preview_bytes:
        try:
            pv = ImageOps.fit(Image.open(io.BytesIO(preview_bytes)).convert("RGB"), (box_w, box_h))
            img.paste(pv, (bx, by))
        except Exception:  # noqa: BLE001 — bad bytes -> placeholder
            preview_bytes = None
    if not preview_bytes:
        d.rounded_rectangle([bx, by, bx + box_w, by + box_h], radius=18, fill=PLACEHOLDER_BG)
        _ph = _font(30)
        for k, line in enumerate(("Feed preview", "unavailable")):
            bb = d.textbbox((0, 0), line, font=_ph)
            d.text((bx + (box_w - (bb[2] - bb[0])) / 2, by + box_h / 2 - 30 + k * 38), line,
                   font=_ph, fill=MUTED)
    d.rectangle([bx, by, bx + box_w, by + box_h], outline=BORDER, width=2)

    # Title + the classification RECEIPT (the compressed day-bucket math that filed this reel
    # as a trial — team ask 2026-07-20, third classification round) + the Overview grid.
    sx = bx + box_w + pad
    title = (reel.get("display_title") or "Trial Reel").strip() or "Trial Reel"
    d.text((sx, pad), title[:46], font=_font(40), fill=INK)
    receipt = (reel.get("receipt") or "").strip()
    if receipt:
        d.text((sx, pad + 52), receipt[:88], font=_font(26), fill=MUTED)

    gx, gy = sx, pad + (128 if receipt else 96)
    gw, gh = w - pad - sx, h - gy - pad
    cols, rows = 3, 2
    cw, ch = gw / cols, gh / rows
    # ONE numeral size fitted to the widest value in the grid (deck_cards._fit_size) — fixed
    # columns whose contents can never run together, whatever the digit count.
    from web.deck_cards import COL_GUTTER, _fit_size  # noqa: PLC0415
    num_size = _fit_size(d, [_fmt(v) for _k, _l, v in cells], 60, cw - COL_GUTTER)
    lab_size = _fit_size(d, [l for _k, l, _v in cells], 30, cw - COL_GUTTER, min_size=20)
    numf, labf = _font(num_size), _font(lab_size)
    for i, (key, label, val) in enumerate(cells):
        r, c = divmod(i, cols)
        cx = gx + cw * c + cw / 2
        cy = gy + ch * r
        _GLYPHS[key](d, int(cx), int(cy + 40), 32)
        s = _fmt(val)
        bb = d.textbbox((0, 0), s, font=numf)
        d.text((cx - (bb[2] - bb[0]) / 2, cy + 82 + (60 - num_size) / 2), s, font=numf, fill=INK)
        bb2 = d.textbbox((0, 0), label, font=labf)
        d.text((cx - (bb2[2] - bb2[0]) / 2, cy + 152), label, font=labf, fill=MUTED)
    return _png(img)


def resolve_trial_panels(
        deck: dict,
        fetcher: Optional[Callable[[Optional[str], Optional[str]], Optional[Path]]] = None
) -> dict[str, bytes]:
    """{slot: png_bytes} for each featured trial reel (<= len(TRIAL_SLOTS)). The Feed preview is
    fetched cache-first (IG/FB via the matcher fetcher); a miss degrades to card-only. A render
    exception is caught + logged; that slot is then deleted by the injector (no stale sample)."""
    import sys  # noqa: PLC0415
    reels = deck.get("trial_reels") or []
    out: dict[str, bytes] = {}
    for slot, reel in zip(TRIAL_SLOTS, reels):
        preview = None
        native, platform = reel.get("native_post_id"), reel.get("platform")
        if fetcher and native and platform in ("instagram", "facebook"):
            try:
                p = fetcher(platform, native)
                if p and Path(p).is_file():
                    preview = Path(p).read_bytes()
            except Exception:  # noqa: BLE001 — preview is optional; fall to card-only
                preview = None
        try:
            png = render_trial_panel(reel, preview)
            if png:
                out[slot] = png
        except Exception as exc:  # noqa: BLE001
            print(f"[deck_trials] WARNING: trial-reel render for slot {slot} failed ({exc}); slot "
                  "will be deleted (no stale sample)", file=sys.stderr)
    return out


def inject_trials(session, presentation_id: str, deck: dict,
                  fetcher: Optional[Callable] = None) -> dict:
    """Replace the slide-7 trial-reel screenshots with the reconstructed panels, DELETING any slot
    with no trial reel (a quiet week) or a render/upload miss — never leaving a stale screenshot.
    Reuses deck_images' Drive upload/replace/delete/cleanup. Master untouched; temps cleaned in
    `finally`."""
    import sys  # noqa: PLC0415
    from web import deck_images as di  # noqa: PLC0415
    panels = resolve_trial_panels(deck, fetcher)
    items = [(s, panels[s], "image/png") for s in TRIAL_SLOTS if panels.get(s)]
    temp_ids: list[str] = []
    try:
        # Re-host the present panels concurrently, then fill them + delete the empty slots in one
        # batched write (per-slot fallback). An empty slot is DELETED — never a stale screenshot.
        slot_url, temp_ids, _failed = di._upload_many(session, items)
        replacements = {s: (url, "CENTER_INSIDE") for s, url in slot_url.items()}
        deletes = [s for s in TRIAL_SLOTS if s not in replacements]
        filled, deleted = di._apply_image_writes(session, presentation_id, replacements, deletes)
        return {"filled": filled, "deleted": deleted}
    finally:
        cleaned = di._delete_many(session, temp_ids)
        if cleaned != len(temp_ids):
            print(f"[deck_trials] WARNING: cleaned {cleaned}/{len(temp_ids)} temp Drive files",
                  file=sys.stderr)

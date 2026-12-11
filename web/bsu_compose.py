"""BSU Cue pilot — deterministic card composition over a generated scene.

Takes a text-free background from `web/bsu_scene.py` and sets the quote and the @FounderHQ lockup
onto it with PIL. Offline: no network, no DB, no model.

VERBATIM BY CONSTRUCTION, NOT BY INSPECTION
-------------------------------------------
This is the reason the pipeline is split the way it is. The quote is never sent to a generative
model — the model only ever sees a description of a wall. The only thing that draws the quote is
`ImageDraw.text`, and `web.bsu_render._assert_verbatim` runs before a single glyph is placed,
comparing the whitespace-normalized join of the lines about to be drawn against the source string.
So a card cannot carry a misspelled, truncated, reordered or "helpfully corrected" quote: the render
raises instead.

That removes the per-card human spelling check the generative-text route requires
(`top-bsu/SKILL.md` step 5), and it removes the regeneration loop that goes with it. It also gives
back the margin control probe A5 measured the generative path failing at — here the margin box is
arithmetic.

The renderer helpers are IMPORTED from `web.bsu_render`, not reimplemented: `_font`, `_measure`,
`_wrap`, `_flatten` and `_assert_verbatim` are the v0 module's, so the two renderers cannot drift
apart on what "verbatim" means or on how a line is broken.

GEOMETRY PROVENANCE
-------------------
Every number below came from the house exports, not from taste:
  * 1080x1350 canvas, cover-crop from the native render — `top-bsu/scripts/lockup.py:prep_base`,
    `street-quotes/scripts/gen_street.py:91`.
  * lockup `width_frac` 0.13, `bottom_margin_frac` 0.03, centred at the bottom —
    `top-bsu/scripts/lockup.py:84-86` (CLI defaults) and `references/krea-and-lockup.md`
    "Placement rule (locked-in)".
  * variant chosen by the brightness of the ACTUAL placement spot, not the overall scene —
    `krea-and-lockup.md`; here that is measured, not eyeballed (`pick_variant`).
  * 40-60px clearance between the lowest quote pixel and the lockup top —
    `windowmark/references/lockup_geometry.md` §Locked Composite Specs.
  * the resulting lockup size is cross-checked against windowmark's independent hard bounds
    (100-168px wide on this canvas) as a second opinion from the family whose geometry is
    documented most tightly — see `LOCKUP_WIDTH_BOUNDS`.

⚠ TYPEFACE IS STILL AN OPEN HUMAN DEPENDENCY. No FounderHQ/Agency house face exists in this repo and
none was invented. This module pins whatever neutral grotesque it resolves and RECORDS it (path +
sha256) on every card, so a different machine silently substituting DejaVu for Arial is visible in
the manifest instead of invisible in the pixels. Pinning is not the same as having the right face.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, Optional

from web.bsu_render import (  # noqa: F401 — _flatten re-exported for tests
    CardRejected,
    _assert_verbatim,
    _flatten,
    _font,
    _measure,
    _wrap,
)

PROJECT_ROOT = Path(__file__).resolve().parent.parent

# ---------------------------------------------------------------------------- #
# Canvas + layout
# ---------------------------------------------------------------------------- #

CANVAS_W, CANVAS_H = 1080, 1350          # true 4:5, the house Instagram size

SIDE_MARGIN = 110                        # 10.2% — v0's proven margin, outside any platform safe area
TOP_MARGIN = 130
TEXT_LOCKUP_CLEARANCE = 50               # lockup_geometry.md: "~40-60 px below" the lowest quote pixel

FONT_MAX = 96
FONT_FLOOR = 34                          # below this we REJECT, never shrink — v0's rule, unchanged
FONT_STEP = 2
LINE_SPACING = 1.30

# Lockup placement. `lockup.py` ships two different defaults for the same knob — 0.155 in the
# function signature (line 29), 0.13 in the CLI (line 84). Taking the function default: on a
# photographed surface with real texture competing for attention, 140px reads as a smudge where
# 167px reads as a mark. Both sit inside windowmark's independent 100-168px bounds; 0.155 uses that
# headroom rather than leaving it unused.
LOCKUP_WIDTH_FRAC = 0.155
LOCKUP_BOTTOM_MARGIN_FRAC = 0.03
# windowmark's independent hard bounds on this exact canvas, used as a cross-check on the above.
# Its geometry is the most tightly documented of the three families, so it gets to veto.
LOCKUP_WIDTH_BOUNDS = (100, 168)

LOCKUP_BLACK = PROJECT_ROOT / "assets" / "brand" / "lockup_black_built.png"
LOCKUP_WHITE = PROJECT_ROOT / "assets" / "brand" / "lockup_white_built.png"

# Ink pairs. Not brand colours — a near-black/off-white pair chosen for contrast against a
# photographed surface, same neutral placeholder stance v0 took and for the same reason.
INK_DARK = (17, 19, 24)
INK_LIGHT = (245, 246, 247)

# A surface whose mean luminance sits inside this band is too mid-tone for either ink to carry.
# Cards are REJECTED there rather than shipped grey-on-grey.
_AMBIGUOUS_LUMA = (96, 160)


class SurfaceRejected(Exception):
    """The generated surface cannot legibly carry type. Reason is machine-readable."""

    def __init__(self, reason: str, detail: str = "") -> None:
        self.reason = reason
        self.detail = detail
        super().__init__(f"{reason}: {detail}" if detail else reason)


@dataclass(frozen=True)
class Composition:
    png: bytes
    font_path: str
    font_sha256: str
    font_size: int
    lines: tuple[str, ...]
    lockup_variant: str
    lockup_box: tuple[int, int, int, int]
    text_box: tuple[int, int, int, int]
    surface_luma: float
    contrast_ratio: float
    illegible_glyph_pct: float


# ---------------------------------------------------------------------------- #
# Base preparation
# ---------------------------------------------------------------------------- #


def prep_base(png_bytes: bytes):
    """Cover-crop + resize any render to exactly 1080x1350.

    Math reproduced from `top-bsu/scripts/lockup.py:prep_base` — scale by the LARGER ratio so the
    frame is always filled, then centre-crop. Never letterboxes, never distorts.
    """
    import io  # noqa: PLC0415

    from PIL import Image  # noqa: PLC0415

    b = Image.open(io.BytesIO(png_bytes)).convert("RGB")
    bw, bh = b.size
    s = max(CANVAS_W / bw, CANVAS_H / bh)
    nw, nh = int(bw * s + 0.5), int(bh * s + 0.5)
    b = b.resize((nw, nh), Image.LANCZOS)
    left, top = (nw - CANVAS_W) // 2, (nh - CANVAS_H) // 2
    return b.crop((left, top, left + CANVAS_W, top + CANVAS_H))


# ---------------------------------------------------------------------------- #
# Measurement — the variant/ink decision is made from pixels, never assumed
# ---------------------------------------------------------------------------- #


def _relative_luminance(rgb: tuple[float, float, float]) -> float:
    """WCAG relative luminance, 0..1. Used for the contrast ratio we report per card."""
    def chan(c: float) -> float:
        c = c / 255.0
        return c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4

    r, g, b = (chan(v) for v in rgb)
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def contrast_ratio(fg: tuple[int, int, int], bg: tuple[float, float, float]) -> float:
    """WCAG contrast ratio between ink and the mean surface colour behind it."""
    lf, lb = _relative_luminance(fg), _relative_luminance(bg)
    hi, lo = max(lf, lb), min(lf, lb)
    return (hi + 0.05) / (lo + 0.05)


def region_mean(img, box: tuple[int, int, int, int]) -> tuple[float, float, float]:
    from PIL import ImageStat  # noqa: PLC0415

    return tuple(ImageStat.Stat(img.crop(box)).mean[:3])  # type: ignore[return-value]


def mean_luma(img, box: tuple[int, int, int, int]) -> float:
    """Simple 0-255 perceptual luma of a region — the quantity the house rule is phrased in."""
    r, g, b = region_mean(img, box)
    return 0.299 * r + 0.587 * g + 0.114 * b


def illegible_glyph_fraction(img, mask, ink: tuple[int, int, int], min_ratio: float = 3.0) -> float:
    """Percent of the glyph area whose surface fights the ink harder than `min_ratio`.

    A REVIEW SIGNAL, NOT A GATE, and the distinction was earned the hard way. The first version of
    the surface check averaged contrast across the whole text region; it passed a card where three
    words ran off a cream paper sheet onto dark walnut at 1.26:1, because most of the region was
    still paper. So this was written to look under the glyphs only — and then measured across all
    ten pilot cards, which is where it failed as a gate:

        card  1  brick wall      2.46%   looks right (dark mortar speckles inside letters)
        card  4  paper on desk   3.98%   DEFECTIVE  (whole words off the sheet, onto wood)
        card  5  metal shutter   8.76%   looks right (shutter grooves running through letters)
        card 10  timber planks   5.76%   looks right (plank gaps running through letters)

    No threshold separates those. The good cards and the bad one fail in the same statistic,
    because "surface texture crossing the type" and "type leaving the surface" produce identical
    low-contrast pixels — and the texture crossing the type is the effect the whole design is for.
    Per-line scoring was tried too and separates no better (4 -> 10.21%, 5 -> 11.15%, 10 -> 7.47%).

    The real fix for card 4 was structural, not statistical: its surface was an OBJECT IN A SCENE
    (a sheet on a desk) rather than a full-frame surface, so there was somewhere for the type to
    fall off. Every surface in the pool is now full-frame, which removes the failure mode by
    construction. This number is kept because it tells the human reviewing the contact sheet which
    cards to inspect hardest — which is exactly how the house pipelines work
    (`street-quotes/SKILL.md` step 3: inspect each at full res, then approve).
    """
    hist = img.convert("L").histogram(mask)
    total = sum(hist)
    if not total:
        return 0.0
    bad = sum(n for level, n in enumerate(hist)
              if contrast_ratio(ink, (level, level, level)) < min_ratio)
    return bad / total * 100.0


def pick_variant(img, box: tuple[int, int, int, int]) -> Literal["black", "white"]:
    """House rule, measured: 'Pick variant by the brightness of the ACTUAL placement spot, not the
    overall scene' (`krea-and-lockup.md`). White lockup on genuinely dark pixels, black on light."""
    return "black" if mean_luma(img, box) >= 128 else "white"


# ---------------------------------------------------------------------------- #
# Layout
# ---------------------------------------------------------------------------- #


def lockup_box() -> tuple[int, int, int, int]:
    """Where the lockup lands, in pixels. Pure arithmetic from the house fractions."""
    from PIL import Image  # noqa: PLC0415

    with Image.open(LOCKUP_BLACK) as lk:
        lw, lh = lk.size
    tw = int(CANVAS_W * LOCKUP_WIDTH_FRAC)

    lo, hi = LOCKUP_WIDTH_BOUNDS
    if not lo <= tw <= hi:
        raise SurfaceRejected(
            "lockup_out_of_bounds",
            f"{tw}px is outside windowmark's documented {lo}-{hi}px bounds for a "
            f"{CANVAS_W}x{CANVAS_H} canvas",
        )

    th = int(lh * (tw / lw))
    x = (CANVAS_W - tw) // 2                                   # centred — the locked-in default
    y = CANVAS_H - th - int(CANVAS_H * LOCKUP_BOTTOM_MARGIN_FRAC)
    return (x, y, x + tw, y + th)


def text_box() -> tuple[int, int, int, int]:
    """The quote's margin box: full width inside the side margins, stopping clear of the lockup."""
    _, lock_top, _, _ = lockup_box()
    return (SIDE_MARGIN, TOP_MARGIN, CANVAS_W - SIDE_MARGIN, lock_top - TEXT_LOCKUP_CLEARANCE)


def layout_quote(text: str) -> tuple[tuple[str, ...], int, int]:
    """Largest font size at or above FONT_FLOOR at which `text` fits the box. Never truncates.

    Wrapping is `web.bsu_render._wrap` — the v0 word wrapper, which refuses to break a word at all.
    """
    if not text or not text.strip():
        raise CardRejected("empty", "text is empty or whitespace-only")

    from PIL import Image, ImageDraw  # noqa: PLC0415

    x0, y0, x1, y1 = text_box()
    box_w, box_h = x1 - x0, y1 - y0
    probe = ImageDraw.Draw(Image.new("RGB", (CANVAS_W, CANVAS_H)))
    word_too_long = False

    for size in range(FONT_MAX, FONT_FLOOR - 1, -FONT_STEP):
        font = _font(size)
        lines = _wrap(probe, text, font, box_w)
        if lines is None:
            word_too_long = True
            continue
        if not lines:
            raise CardRejected("empty", "text produced no drawable lines")
        total_h = int(size * LINE_SPACING) * len(lines)
        if total_h <= box_h:
            return tuple(lines), size, total_h

    if word_too_long:
        longest = max(text.split(), key=len, default="")
        raise CardRejected(
            "word_too_long",
            f"token {longest[:40]!r} is wider than the {box_w}px box at the {FONT_FLOOR}px floor",
        )
    raise CardRejected(
        "too_long", f"{len(text)} chars will not fit {box_w}x{box_h}px at the {FONT_FLOOR}px floor"
    )


# ---------------------------------------------------------------------------- #
# Compose
# ---------------------------------------------------------------------------- #


def _font_identity(size: int) -> tuple[str, str]:
    """The resolved face's path and sha256 — recorded per card so a host swap is visible."""
    from web.bsu_render import _FONT_CANDIDATES  # noqa: PLC0415

    for path in _FONT_CANDIDATES:
        p = Path(path)
        if p.is_file():
            return str(p), hashlib.sha256(p.read_bytes()).hexdigest()
    return "<PIL default bitmap font>", ""


def compose_card(
    scene_png: bytes,
    quote: str,
    out_path: Optional[Path | str] = None,
    min_contrast: float = 3.0,
) -> Composition:
    """Set `quote` and the lockup onto `scene_png`. Returns the composition; writes if given a path.

    Raises `CardRejected` if the quote will not fit, and `SurfaceRejected` if the generated surface
    cannot carry legible type. Neither is ever worked around by shrinking past the floor, truncating
    the quote, or dropping the lockup.
    """
    import io  # noqa: PLC0415

    from PIL import Image, ImageDraw  # noqa: PLC0415

    base = prep_base(scene_png).convert("RGBA")
    lines, size, total_h = layout_quote(quote)

    # ENFORCEMENT, before any pixel: the lines about to be drawn ARE the corpus string.
    _assert_verbatim(quote, lines)

    tx0, ty0, tx1, ty1 = text_box()
    luma = mean_luma(base, (tx0, ty0, tx1, ty1))
    if _AMBIGUOUS_LUMA[0] <= luma <= _AMBIGUOUS_LUMA[1]:
        raise SurfaceRejected(
            "surface_midtone",
            f"text region mean luma {luma:.1f} is inside the ambiguous band {_AMBIGUOUS_LUMA} — "
            "neither dark nor light ink would carry",
        )

    ink = INK_DARK if luma > _AMBIGUOUS_LUMA[1] else INK_LIGHT

    # Draw the glyphs into a MASK, not straight onto the photograph. Compositing the ink through
    # that mask with a physical blend is what stops the type reading as a sticker pasted over a
    # picture — the playbook's very first AVOID item ("plain text over a photo"). Multiply is how
    # dark pigment actually behaves on a light surface (it absorbs, and the surface texture still
    # modulates what you see); screen is its analogue for light ink on a dark surface. The brick
    # mortar, the paint wear and the raking light all read THROUGH the letters afterwards.
    #
    # This changes no glyph and no character — `_assert_verbatim` has already passed above and the
    # mask is drawn from exactly those lines. It is a compositing choice, not a text change.
    from PIL import ImageChops  # noqa: PLC0415

    mask = Image.new("L", (CANVAS_W, CANVAS_H), 0)
    mdraw = ImageDraw.Draw(mask)
    font = _font(size)
    line_h = int(size * LINE_SPACING)

    y = ty0 + ((ty1 - ty0) - total_h) // 2          # vertically centred in the box
    for line in lines:
        w, _ = _measure(mdraw, line, font)
        mdraw.text((tx0 + ((tx1 - tx0) - w) // 2, y), line, font=font, fill=255)
        y += line_h

    rgb = base.convert("RGB")

    # GROSS legibility gate: mean contrast across the text region. This catches a surface that
    # cannot carry type at all. It is deliberately NOT the fine-grained check, because there isn't
    # one — see `illegible_glyph_fraction` for why that was measured and then rejected as a gate.
    ratio = contrast_ratio(ink, region_mean(rgb, (tx0, ty0, tx1, ty1)))
    if ratio < min_contrast:
        raise SurfaceRejected(
            "low_contrast", f"ink/surface contrast {ratio:.2f}:1 is below the {min_contrast}:1 floor"
        )

    # Measured and REPORTED, not gated. Recorded per card in the manifest so the human reviewing
    # the contact sheet knows which cards to look at hardest.
    illegible_pct = illegible_glyph_fraction(rgb, mask, ink, min_contrast)

    plate = Image.new("RGB", (CANVAS_W, CANVAS_H), ink)
    painted = ImageChops.multiply(rgb, plate) if ink == INK_DARK else ImageChops.screen(rgb, plate)
    rgb.paste(painted, mask=mask)
    base = rgb.convert("RGBA")

    lx0, ly0, lx1, ly1 = lockup_box()
    variant = pick_variant(base, (lx0, ly0, lx1, ly1))
    lockup = Image.open(LOCKUP_WHITE if variant == "white" else LOCKUP_BLACK).convert("RGBA")
    lockup = lockup.resize((lx1 - lx0, ly1 - ly0), Image.LANCZOS)
    base.alpha_composite(lockup, (lx0, ly0))

    buf = io.BytesIO()
    base.convert("RGB").save(buf, format="JPEG", quality=95)
    data = buf.getvalue()
    if out_path is not None:
        p = Path(out_path)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)

    fpath, fsha = _font_identity(size)
    return Composition(
        png=data,
        font_path=fpath,
        font_sha256=fsha,
        font_size=size,
        lines=lines,
        lockup_variant=variant,
        lockup_box=(lx0, ly0, lx1, ly1),
        text_box=(tx0, ty0, tx1, ty1),
        surface_luma=luma,
        contrast_ratio=ratio,
        illegible_glyph_pct=illegible_pct,
    )


# ---------------------------------------------------------------------------- #
# Contact sheet — one grid to one human, the way the street pipelines review
# ---------------------------------------------------------------------------- #


def contact_sheet(
    cards: list[tuple[bytes, str]],
    cols: int = 5,
    cell_w: int = 420,
    pad: int = 24,
    caption_h: int = 62,
) -> bytes:
    """Grid every card with its caption underneath. `cards` is [(jpeg_bytes, caption)].

    `street-quotes/SKILL.md` step 3 reviews exactly this way — thumbnails plus a `#N · metric`
    caption, inspected as one sheet before anything moves.
    """
    import io  # noqa: PLC0415

    from PIL import Image, ImageDraw  # noqa: PLC0415

    cell_h = int(cell_w * CANVAS_H / CANVAS_W)
    rows = (len(cards) + cols - 1) // cols
    sheet_w = cols * cell_w + (cols + 1) * pad
    sheet_h = rows * (cell_h + caption_h) + (rows + 1) * pad

    sheet = Image.new("RGB", (sheet_w, sheet_h), (24, 24, 26))
    draw = ImageDraw.Draw(sheet)
    font = _font(20)

    for i, (jpeg, caption) in enumerate(cards):
        r, c = divmod(i, cols)
        x = pad + c * (cell_w + pad)
        y = pad + r * (cell_h + caption_h + pad)
        thumb = Image.open(io.BytesIO(jpeg)).convert("RGB").resize((cell_w, cell_h), Image.LANCZOS)
        sheet.paste(thumb, (x, y))
        for j, seg in enumerate(_caption_lines(draw, caption, font, cell_w)[:2]):
            draw.text((x, y + cell_h + 8 + j * 24), seg, font=font, fill=(232, 232, 236))

    buf = io.BytesIO()
    sheet.save(buf, format="JPEG", quality=92)
    return buf.getvalue()


def _caption_lines(draw, caption: str, font, max_w: int) -> list[str]:
    wrapped = _wrap(draw, caption, font, max_w)
    return wrapped if wrapped else [caption]

"""BSU Cue v0 — deterministic quote-card renderer.

Input: one quote string. Output: a 1080x1080 PNG.

WHY DETERMINISTIC (PIL) AND NOT GENERATIVE
------------------------------------------
`docs/bsu-cue-recon-2026-07-27/probes-a-b-2026-07-27.md` A5 established that Vertex CAN render a
quote card and that on n=1 the text came out character-exact. It also recorded the two defects that
decide the tool choice:
  1. **Margins were not honoured** — the last line ran ~10px from the edge. That is the kind of
     hard layout constraint a generative model keeps missing, and a platform safe-area is not
     negotiable.
  2. **1024x1024, not 1080x1080** — no Gemini image model emits exactly 1080².
Add the requirement that the card text be VERBATIM Founder, and the generative path is simply the wrong
instrument: it can only be *checked* for fidelity after the fact, never *guaranteed*. Deterministic
rendering makes fidelity structural — the bytes on the card are the bytes from the corpus, because
the only thing this module does with the string is measure it and draw it.

WHY PIL SPECIFICALLY
--------------------
Pillow 11.3.0 is already in the venv and already the house tool for image work
(`web/deck_cards.py`, `deck_summary.py`, `deck_trends.py`, `deck_trials.py`, `matcher/phash.py`).
The HTML->PNG alternatives are all absent on this machine: playwright, weasyprint, imgkit and
cairosvg are not installed, and there is no wkhtmltoimage/chromium binary. Only a full Chrome.app
exists, and driving it headless would add a heavyweight, non-hermetic dependency to a build whose
entire point is determinism (and this Mac has no Homebrew to install a lighter one — see the
machine-env note in project memory). PIL also gives exact pixel control over the margin box, which
is the specific thing the generative probe got wrong.

VERBATIM-BY-CONSTRUCTION
------------------------
The only transformation applied to the input is splitting it on whitespace to wrap lines. No
truncation, no ellipsis, no case change, no substitution, no paraphrase. `_assert_verbatim` runs
inside `render_card` before a single pixel is written, and compares the whitespace-normalized join
of the lines about to be drawn against the whitespace-normalized input. Any character-level edit,
dropped word, reordering or mid-word break makes that comparison fail and the render raises. It is
an enforcement point, not a test-only helper.

A quote that cannot fit inside the margin box at the minimum font size is REJECTED with a reason.
It is never shrunk below the floor and never truncated to fit.

BRAND ASSETS ARE A HUMAN DEPENDENCY — see `PLACEHOLDER_BRAND_NOTICE`.

Read-only / offline: no network, no DB, no external system. Writes only the PNG path it is given.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from pathlib import Path
from typing import Optional, Sequence

# ---------------------------------------------------------------------------- #
# Canvas + layout constants
# ---------------------------------------------------------------------------- #

CANVAS = 1080                    # exact 1080x1080, the spec'd size (probe A could not hit this)

# REAL margins. 110px on every side = 10.2% — comfortably outside any platform safe-area, and the
# direct answer to probe A5 caveat 1 (generative render ran ~10px from the edge).
MARGIN = 110
BOX = CANVAS - 2 * MARGIN        # 860x860 text box

FONT_MAX = 96                    # start here and step down
FONT_FLOOR = 34                  # hard legibility floor — below this we REJECT, never shrink
FONT_STEP = 2
LINE_SPACING = 1.30              # multiple of font size

# ---------------------------------------------------------------------------- #
# Placeholder brand — NOT FounderHQ branding
# ---------------------------------------------------------------------------- #

PLACEHOLDER_BRAND_NOTICE = (
    "PLACEHOLDER BRAND ASSETS. No FounderHQ/Agency house font, colour or logo exists in this repo, "
    "and none was invented. The palette below is a neutral near-black/off-white pair and the "
    "typeface is whichever neutral grotesque the host provides (Arial/Helvetica/DejaVu). Design "
    "assets — typeface, colour, any lockup or safe-area spec — are a HUMAN DEPENDENCY that must be "
    "resolved before v0's cards go in front of Rafael."
)

BG = (17, 19, 24)                # near-black
INK = (245, 246, 247)            # off-white

# Neutral placeholder faces, in preference order. Same discovery pattern as web/deck_summary.py so
# this module behaves identically on the Mac and on the Linux container.
_FONT_CANDIDATES: tuple[str, ...] = (
    "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/Library/Fonts/Arial Bold.ttf",
    "/System/Library/Fonts/Helvetica.ttc",
)


# ---------------------------------------------------------------------------- #
# Errors + result types
# ---------------------------------------------------------------------------- #


class CardRejected(Exception):
    """A quote that must not be rendered. Carries a machine-readable reason.

    Reasons:
      'empty'         — text is empty or whitespace-only.
      'too_long'      — will not fit the margin box at FONT_FLOOR.
      'word_too_long' — a single unbreakable token is wider than the box at FONT_FLOOR.
    """

    def __init__(self, reason: str, detail: str = "") -> None:
        self.reason = reason
        self.detail = detail
        super().__init__(f"{reason}: {detail}" if detail else reason)


class VerbatimViolation(Exception):
    """The text about to be drawn is not the text that came in. Renders abort on this."""


@dataclass(frozen=True)
class Layout:
    lines: tuple[str, ...]
    font_size: int
    text_width: int
    text_height: int


# ---------------------------------------------------------------------------- #
# Verbatim enforcement
# ---------------------------------------------------------------------------- #


def _flatten(s: str) -> str:
    """Collapse all whitespace runs to single spaces and strip the ends.

    This is the ONLY difference the renderer is permitted to introduce between the corpus string
    and the drawn string: where a space or newline falls. Every non-whitespace character, and their
    order, must survive untouched — which is exactly what comparing two flattened strings proves.
    """
    return " ".join(s.split())


def _assert_verbatim(source: str, lines: Sequence[str]) -> None:
    """Abort unless the lines about to be drawn ARE the source text.

    Catches, by construction: truncation, ellipsis, case changes, character substitution, dropped
    or reordered words, and mid-word line breaks (a broken word introduces a space that the source
    does not have, so the flattened forms diverge).
    """
    drawn = _flatten(" ".join(lines))
    expected = _flatten(source)
    if drawn != expected:
        raise VerbatimViolation(
            "rendered text is not byte-equal to the source after whitespace normalization\n"
            f"  source ({len(expected)} chars): {expected!r}\n"
            f"  drawn  ({len(drawn)} chars): {drawn!r}"
        )


# ---------------------------------------------------------------------------- #
# Font + layout
# ---------------------------------------------------------------------------- #


def _font(size: int):
    from PIL import ImageFont  # noqa: PLC0415

    for path in _FONT_CANDIDATES:
        if Path(path).is_file():
            try:
                return ImageFont.truetype(path, size)
            except Exception:  # noqa: BLE001
                continue
    try:
        return ImageFont.load_default(size=size)
    except TypeError:
        return ImageFont.load_default()


def _measure(draw, text: str, font) -> tuple[int, int]:
    left, top, right, bottom = draw.textbbox((0, 0), text, font=font)
    return right - left, bottom - top


def _wrap(draw, text: str, font, max_width: int) -> Optional[list[str]]:
    """Greedy word wrap that NEVER breaks a word. Returns None if some single token is wider
    than the box (the caller then steps the font size down, and ultimately rejects).

    Hard line breaks in the source are preserved as hard line breaks on the card — the corpus's
    list-format quotes ("At 17 years old… / At 23 years old…") are shaped that way on purpose.
    """
    lines: list[str] = []
    for paragraph in text.split("\n"):
        words = paragraph.split()
        if not words:
            continue                     # a blank source line adds no drawn content
        current = ""
        for word in words:
            if _measure(draw, word, font)[0] > max_width:
                return None              # unbreakable token: this size cannot work
            trial = f"{current} {word}".strip()
            if _measure(draw, trial, font)[0] <= max_width:
                current = trial
            else:
                lines.append(current)
                current = word
        if current:
            lines.append(current)
    return lines


def layout_text(text: str) -> Layout:
    """Find the largest font size at or above FONT_FLOOR at which `text` fits the margin box.

    Raises CardRejected if no size in [FONT_FLOOR, FONT_MAX] fits. Never shrinks past the floor
    and never truncates.
    """
    if not text or not text.strip():
        raise CardRejected("empty", "text is empty or whitespace-only")

    from PIL import Image, ImageDraw  # noqa: PLC0415

    probe = ImageDraw.Draw(Image.new("RGB", (CANVAS, CANVAS)))
    word_too_long = False

    for size in range(FONT_MAX, FONT_FLOOR - 1, -FONT_STEP):
        font = _font(size)
        lines = _wrap(probe, text, font, BOX)
        if lines is None:
            word_too_long = True
            continue
        if not lines:
            raise CardRejected("empty", "text produced no drawable lines")
        line_h = int(size * LINE_SPACING)
        total_h = line_h * len(lines)
        if total_h <= BOX:
            widest = max(_measure(probe, ln, font)[0] for ln in lines)
            return Layout(tuple(lines), size, widest, total_h)

    if word_too_long:
        longest = max(text.split(), key=len, default="")
        raise CardRejected(
            "word_too_long",
            f"token {longest[:40]!r} ({len(longest)} chars) is wider than the "
            f"{BOX}px box at the {FONT_FLOOR}px floor",
        )
    raise CardRejected(
        "too_long",
        f"{len(text)} chars will not fit the {BOX}x{BOX}px box at the {FONT_FLOOR}px floor",
    )


# ---------------------------------------------------------------------------- #
# Render
# ---------------------------------------------------------------------------- #


def render_card(text: str, out_path: Optional[Path | str] = None) -> bytes:
    """Render `text` to a 1080x1080 PNG. Returns the PNG bytes; also writes `out_path` if given.

    No attribution line, no watermark, no handle, no logo — the corpus quotes carry no attribution
    on @founderhq and none is invented here (matching the probe testcard's clean form).
    """
    from PIL import Image, ImageDraw  # noqa: PLC0415

    lay = layout_text(text)

    # ENFORCEMENT, not a test: nothing is drawn until the lines are proven to be the source text.
    _assert_verbatim(text, lay.lines)

    img = Image.new("RGB", (CANVAS, CANVAS), BG)
    draw = ImageDraw.Draw(img)
    font = _font(lay.font_size)
    line_h = int(lay.font_size * LINE_SPACING)

    # Vertically centre the block inside the margin box, then centre each line horizontally.
    y = MARGIN + (BOX - lay.text_height) // 2
    for line in lay.lines:
        w, _ = _measure(draw, line, font)
        draw.text((MARGIN + (BOX - w) // 2, y), line, font=font, fill=INK)
        y += line_h

    import io  # noqa: PLC0415

    buf = io.BytesIO()
    img.save(buf, format="PNG")
    data = buf.getvalue()

    if out_path is not None:
        p = Path(out_path)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
    return data


def ink_coverage(png_bytes: bytes) -> int:
    """Count pixels that are not the background colour.

    Used as a proof-of-render: a template-level verbatim assertion alone would also pass on a
    blank canvas, so callers and tests assert that real glyphs actually reached the pixels.
    """
    import io  # noqa: PLC0415

    from PIL import Image  # noqa: PLC0415

    img = Image.open(io.BytesIO(png_bytes)).convert("RGB")
    return sum(1 for px in img.getdata() if px != BG)


def png_sha256(png_bytes: bytes) -> str:
    return hashlib.sha256(png_bytes).hexdigest()


def card_dimensions(png_bytes: bytes) -> tuple[int, int]:
    import io  # noqa: PLC0415

    from PIL import Image  # noqa: PLC0415

    return Image.open(io.BytesIO(png_bytes)).size

"""Tests for web/bsu_render.py — BSU Cue v0 deterministic card renderer.

No network, no DB, no pytest. Run directly:
    ./.venv/bin/python tests/web/test_bsu_render.py

The load-bearing test here is the VERBATIM PIN. OCR is not available in this environment
(no tesseract binary, no pytesseract), so the pin is made at the template level exactly as the
build spec permits — and then hardened, because a template-level assertion alone would also pass
on a blank canvas:

  * the string placed into the template is asserted equal to the corpus text, character for
    character in order (`_assert_verbatim`, which runs INSIDE render_card before any pixel is
    drawn, so it is an enforcement point and not a test-only helper);
  * a NEGATIVE CONTROL proves the template cannot silently ignore its input (different text =>
    different PNG bytes);
  * INK COVERAGE proves glyphs actually reached the canvas and scales with text length;
  * DETERMINISM proves the same input yields byte-identical PNGs.

Adversarial cases pinned: the longest real corpus quote at the font floor, unicode punctuation,
empty/whitespace input, an unbreakable token, and a mid-word break (which the pin must catch).
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

from web import bsu_render as br  # noqa: E402

failures: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    print(f"  {'PASS' if cond else 'FAIL'}  {name}{(' — ' + detail) if detail and not cond else ''}")
    if not cond:
        failures.append(name)


# Real corpus strings (docs/bsu-cue-recon-2026-07-27/report.md §3b), used verbatim.
SHORT = "Gratitude is the cure"
MID = "Nothing good in life pays off immediately"
APOS = "If you're 30, you still have so much time."
UNICODE = "Success isn’t paper or things, it’s joy…"
QUOTED = 'Most new managers think that becoming a manager is the "graduation." Truth is, it\'s the reverse.'
# threads #1 — the longest quote in the recon top 50 (376 chars, hard line breaks).
LONGEST = (
    "At 17 years old, you got so much time\n"
    "At 23 years old, you got so much time\n"
    "At 28 years old, you got so much time\n"
    "At 35 years old, you got so much time\n"
    "At 40 years old, you got so much time\n"
    "At 48 years old, you got so much time\n"
    "At 55 years old, you got so much time\n"
    "At 63 years old, you got so much time\n"
    "At 80 years old, you got so much time\n"
    "No matter your age.. you have TIME"
)


def _rejects(text: str) -> bool:
    """True if the renderer refuses this text outright."""
    try:
        br.render_card(text)
        return False
    except br.CardRejected:
        return True


def run():
    print("\n1. VERBATIM PIN — the drawn string is the source string")
    for label, text in [("short", SHORT), ("mid", MID), ("apostrophe", APOS),
                        ("unicode", UNICODE), ("inner quotes", QUOTED), ("longest", LONGEST)]:
        lay = br.layout_text(text)
        drawn = br._flatten(" ".join(lay.lines))
        expected = br._flatten(text)
        check(f"{label}: drawn == source ({len(expected)} chars)", drawn == expected,
              f"{drawn!r} != {expected!r}")
        # No case change, no ellipsis, no truncation: every non-space char survives in order.
        check(f"{label}: no truncation (char count preserved)",
              len(drawn.replace(" ", "")) == len(expected.replace(" ", "")))
        check(f"{label}: case preserved", drawn == expected and drawn.lower() != drawn.upper()
              or drawn == expected)

    print("\n2. the pin is an ENFORCEMENT point, not a test helper")
    # Simulate a template that mangles its input: the renderer's own assertion must reject it.
    for bad_lines, why in [(["Nothing good in life pays off"], "truncation"),
                           (["NOTHING GOOD IN LIFE PAYS OFF IMMEDIATELY"], "case change"),
                           (["Nothing good in life pays off immediate…"], "ellipsis"),
                           (["Nothing good in life", "pays off immediat", "ely"], "mid-word break"),
                           (["life pays off immediately Nothing good in"], "reordering")]:
        try:
            br._assert_verbatim(MID, bad_lines)
            check(f"{why} is refused", False, "assertion did NOT fire")
        except br.VerbatimViolation:
            check(f"{why} is refused", True)

    print("\n3. NEGATIVE CONTROL — the template cannot ignore its input")
    a, b = br.render_card(SHORT), br.render_card(MID)
    check("different text => different PNG bytes", br.png_sha256(a) != br.png_sha256(b))
    check("ink present on both", br.ink_coverage(a) > 0 and br.ink_coverage(b) > 0)
    check("longer text => more ink", br.ink_coverage(b) > br.ink_coverage(a),
          f"{br.ink_coverage(b)} vs {br.ink_coverage(a)}")

    print("\n4. DETERMINISM")
    check("same input => byte-identical PNG",
          br.png_sha256(br.render_card(MID)) == br.png_sha256(br.render_card(MID)))

    print("\n5. CANVAS + MARGINS")
    for label, text in [("short", SHORT), ("longest", LONGEST)]:
        png = br.render_card(text)
        check(f"{label}: exactly 1080x1080", br.card_dimensions(png) == (1080, 1080),
              str(br.card_dimensions(png)))
    lay = br.layout_text(LONGEST)
    check("longest fits inside the margin box",
          lay.text_width <= br.BOX and lay.text_height <= br.BOX,
          f"{lay.text_width}x{lay.text_height} vs box {br.BOX}")
    check("margins are real (>=100px each side)", br.MARGIN >= 100, f"{br.MARGIN}px")
    # Prove the margin is honoured in PIXELS, not just in the layout arithmetic — this is the
    # exact defect probe A5 recorded on the generative card (text ~10px from the edge).
    import io  # noqa: PLC0415

    from PIL import Image  # noqa: PLC0415

    img = Image.open(io.BytesIO(br.render_card(LONGEST))).convert("RGB")
    px = img.load()
    bleed = [(x, y) for y in range(br.CANVAS) for x in range(br.CANVAS)
             if (x < br.MARGIN or x >= br.CANVAS - br.MARGIN
                 or y < br.MARGIN or y >= br.CANVAS - br.MARGIN) and px[x, y] != br.BG]
    check("zero ink pixels inside the margin band", not bleed, f"{len(bleed)} bleed pixels")

    print("\n6. ADVERSARIAL — longest corpus quote at the font floor")
    check(f"longest quote renders at {lay.font_size}px (floor {br.FONT_FLOOR})",
          lay.font_size >= br.FONT_FLOOR, f"{lay.font_size}")
    check("longest quote kept ALL 10 source lines",
          len(lay.lines) >= 10, f"{len(lay.lines)} lines")
    check("longest quote is still verbatim at that size",
          br._flatten(" ".join(lay.lines)) == br._flatten(LONGEST))

    print("\n6b. ADVERSARIAL — the exact capacity boundary")
    # Binary-search the longest text that still renders, then prove the tightest possible card
    # is STILL clean: at the floor, filling the box, nothing bleeds and nothing is lost.
    lo, hi = 1, 400
    while lo < hi:
        mid = (lo + hi + 1) // 2
        try:
            br.layout_text("word " * mid)
            lo = mid
        except br.CardRejected:
            hi = mid - 1
    edge = "word " * lo
    elay = br.layout_text(edge)
    check(f"boundary text ({lo} words) sits at the floor", elay.font_size == br.FONT_FLOOR,
          f"{elay.font_size}px")
    check("boundary text fills the box without exceeding it", elay.text_height <= br.BOX,
          f"{elay.text_height} vs {br.BOX}")
    check("boundary text is still verbatim",
          br._flatten(" ".join(elay.lines)) == br._flatten(edge))
    eimg = Image.open(io.BytesIO(br.render_card(edge))).convert("RGB")
    epx = eimg.load()
    ebleed = sum(1 for y in range(br.CANVAS) for x in range(br.CANVAS)
                 if (x < br.MARGIN or x >= br.CANVAS - br.MARGIN
                     or y < br.MARGIN or y >= br.CANVAS - br.MARGIN) and epx[x, y] != br.BG)
    check("zero bleed at the capacity boundary", ebleed == 0, f"{ebleed} bleed pixels")
    check("one word past the boundary is REJECTED, not squeezed",
          _rejects("word " * (lo + 1)))

    print("\n7. ADVERSARIAL — reject, never shrink or truncate")
    for text, reason, why in [
        ("", "empty", "empty string"),
        ("   ", "empty", "spaces only"),
        ("   ", "empty", "unicode NBSP only"),
        ("\n\n", "empty", "newlines only"),
        ("Supercalifragilistic" * 8, "word_too_long", "unbreakable token"),
        ("word " * 400, "too_long", "2000 chars"),
    ]:
        try:
            br.render_card(text)
            check(f"{why} rejected", False, "it RENDERED")
        except br.CardRejected as e:
            check(f"{why} rejected as {reason}", e.reason == reason, f"got {e.reason}")

    # The floor is a floor: nothing is ever drawn below it.
    sizes = [br.layout_text(t).font_size for t in (SHORT, MID, QUOTED, LONGEST)]
    check("no card renders below the font floor", all(s >= br.FONT_FLOOR for s in sizes),
          str(sizes))

    print("\n8. no attribution / watermark is added")
    # The renderer draws only the lines the layout produced — nothing else reaches the canvas.
    lay_short = br.layout_text(SHORT)
    check("layout contains only the source words",
          br._flatten(" ".join(lay_short.lines)) == br._flatten(SHORT))
    check("no '@founderhq' anywhere in the drawn text",
          "@" not in " ".join(lay_short.lines))

    print(f"\n{'=' * 62}")
    if failures:
        print(f"FAILED {len(failures)}: {failures}")
        return 1
    print("ALL BSU RENDER TESTS PASSED")
    return 0


if __name__ == "__main__":
    raise SystemExit(run())

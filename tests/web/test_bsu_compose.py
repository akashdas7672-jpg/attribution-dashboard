"""Tests for the BSU pilot's deterministic compositor and the text-free scene prompt.

The central claim under test is that the quote on a pilot card is verbatim BY CONSTRUCTION — not
verbatim because someone looked at it. Two halves have to hold for that:

  1. the quote is never sent to the generative model (so it cannot come back mangled), and
  2. the only thing that draws it refuses to draw anything but the source string.

Both are tested here as enforcement, not as documentation.
"""

import io
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))

from PIL import Image  # noqa: E402

from web.bsu_compose import (  # noqa: E402
    CANVAS_H,
    CANVAS_W,
    INK_DARK,
    INK_LIGHT,
    LOCKUP_BLACK,
    LOCKUP_WHITE,
    LOCKUP_WIDTH_BOUNDS,
    CardRejected,
    SurfaceRejected,
    compose_card,
    contact_sheet,
    contrast_ratio,
    layout_quote,
    lockup_box,
    pick_variant,
    prep_base,
    text_box,
)
from web.bsu_render import VerbatimViolation, _assert_verbatim  # noqa: E402
from web.bsu_scene import ASPECT_RATIO, LOCATION, MODEL, SURFACES, build_prompt  # noqa: E402

# The real pilot quotes, hosted-verified 2026-07-28.
QUOTES = [
    "Stop valuing someone else's opinion over your own",
    "There no longer has to be a difference between who you are and what you do.",
    "Nothing good in life pays off immediately",
    "Ask yourself what you want to achieve and more important, why you want to achieve it",
    "Once you stop caring about proving to anybody, you can go slow.",
    "No, you didn't waste time. You learned.",
    'Most new managers think that becoming a manager is the "graduation." Truth is, it\'s the reverse.',
    "People are better at creating ceiling for themselves than any outside force",
    "No one cares about your failures, when you realize that, your fear goes away.",
    "The best way to build a business: Slowly.",
]


def _surface(rgb=(230, 228, 224), size=(1856, 2304)) -> bytes:
    """A flat synthetic 'render' at the model's real native size. No network."""
    buf = io.BytesIO()
    Image.new("RGB", size, rgb).save(buf, format="PNG")
    return buf.getvalue()


class TestSceneIsTextFree(unittest.TestCase):
    """Half 1: the quote never reaches the model."""

    def test_prompt_never_contains_the_quote(self):
        for surface in SURFACES:
            prompt = build_prompt(surface)
            for quote in QUOTES:
                self.assertNotIn(quote, prompt)
                # and no substantial fragment either
                self.assertNotIn(quote[:24], prompt)

    def test_prompt_forbids_text_explicitly(self):
        prompt = build_prompt(SURFACES[0]).lower()
        for demand in ("no text", "no letters", "no words", "no writing", "no signage"):
            self.assertIn(demand, prompt)

    def test_prompt_takes_no_quote_parameter(self):
        import inspect

        params = inspect.signature(build_prompt).parameters
        self.assertEqual(list(params), ["surface"])

    def test_global_endpoint_is_pinned(self):
        # probe A3: gemini-3-pro-image is 404 in us-central1 and reachable only on global.
        self.assertEqual(LOCATION, "global")
        self.assertEqual(MODEL, "gemini-3-pro-image")
        self.assertEqual(ASPECT_RATIO, "4:5")


class TestVerbatimByConstruction(unittest.TestCase):
    """Half 2: the compositor refuses to draw anything but the source string."""

    def test_every_pilot_quote_renders_verbatim(self):
        for quote in QUOTES:
            lines, _size, _h = layout_quote(quote)
            _assert_verbatim(quote, lines)                     # raises on any divergence
            self.assertEqual(" ".join(" ".join(lines).split()), " ".join(quote.split()))

    def test_mangled_text_is_refused(self):
        source = QUOTES[0]
        for attack in (
            ["Stop valuing someone else's opinion over your"],          # truncation
            ["STOP VALUING SOMEONE ELSE'S OPINION OVER YOUR OWN"],      # case change
            ["Stop valuing someone elses opinion over your own"],       # apostrophe dropped
            ["Stop valuing someone else's opinion over your own..."],   # ellipsis added
            ["over your own", "Stop valuing someone else's opinion"],   # reordering
            ["Stop valuing someone el se's opinion over your own"],     # mid-word break
        ):
            with self.assertRaises(VerbatimViolation):
                _assert_verbatim(source, attack)

    def test_card_7_nested_quotes_and_apostrophes_survive(self):
        """The highest-risk string: nested double quotes, a period inside the closing quote, and
        an apostrophe — exactly what a generative renderer silently normalizes."""
        quote = QUOTES[6]
        lines, _, _ = layout_quote(quote)
        _assert_verbatim(quote, lines)
        joined = " ".join(lines)
        self.assertIn('"graduation."', joined)
        self.assertIn("it's", joined)

    def test_empty_and_whitespace_refused(self):
        for bad in ("", "   ", "\n\n", " "):
            with self.assertRaises(CardRejected):
                layout_quote(bad)

    def test_unfittable_quote_is_rejected_never_shrunk(self):
        with self.assertRaises(CardRejected) as ctx:
            layout_quote("word " * 400)
        self.assertEqual(ctx.exception.reason, "too_long")

    def test_unbreakable_token_is_rejected(self):
        with self.assertRaises(CardRejected) as ctx:
            layout_quote("A" * 300)
        self.assertEqual(ctx.exception.reason, "word_too_long")


class TestGeometry(unittest.TestCase):
    def test_canvas_is_true_four_five(self):
        self.assertEqual((CANVAS_W, CANVAS_H), (1080, 1350))
        self.assertAlmostEqual(CANVAS_W / CANVAS_H, 4 / 5, places=6)

    def test_prep_base_normalizes_native_render_size(self):
        # The model's real output is 1856x2304 — measured, not assumed.
        self.assertEqual(prep_base(_surface(size=(1856, 2304))).size, (1080, 1350))

    def test_prep_base_handles_wrong_aspect_without_distorting(self):
        for size in ((2048, 2048), (3000, 1000), (900, 2400)):
            self.assertEqual(prep_base(_surface(size=size)).size, (1080, 1350))

    def test_lockup_within_windowmark_bounds(self):
        x0, _, x1, _ = lockup_box()
        lo, hi = LOCKUP_WIDTH_BOUNDS
        self.assertTrue(lo <= (x1 - x0) <= hi, f"{x1 - x0}px outside {LOCKUP_WIDTH_BOUNDS}")

    def test_lockup_is_horizontally_centred(self):
        """Centred to the pixel grid. An odd lockup width cannot split evenly across an even
        canvas, so one side carries the leftover pixel — ±1 is exact, not sloppy."""
        x0, _, x1, _ = lockup_box()
        self.assertLessEqual(abs(x0 - (CANVAS_W - x1)), 1)

    def test_lockup_sits_inside_the_canvas(self):
        _, y0, _, y1 = lockup_box()
        self.assertGreater(y0, 0)
        self.assertLessEqual(y1, CANVAS_H)

    def test_text_never_collides_with_the_lockup(self):
        _, _, _, ty1 = text_box()
        _, ly0, _, _ = lockup_box()
        gap = ly0 - ty1
        # lockup_geometry.md: "Place lockup top ~40-60 px below" the lowest quote pixel.
        self.assertGreaterEqual(gap, 40)
        self.assertLessEqual(gap, 60)

    def test_lockup_aspect_ratio_is_preserved(self):
        with Image.open(LOCKUP_BLACK) as src:
            ratio = src.width / src.height
        x0, y0, x1, y1 = lockup_box()
        self.assertAlmostEqual((x1 - x0) / (y1 - y0), ratio, places=1)

    def test_both_lockup_assets_exist_with_alpha(self):
        for path in (LOCKUP_BLACK, LOCKUP_WHITE):
            self.assertTrue(path.is_file(), f"missing brand asset: {path}")
            with Image.open(path) as im:
                self.assertIn(im.mode, ("RGBA", "LA"))


class TestSurfaceMeasurement(unittest.TestCase):
    """The variant/ink decision is made from pixels. These pin that it is, in both directions."""

    def test_variant_black_on_bright_surface(self):
        img = prep_base(_surface((240, 238, 235)))
        self.assertEqual(pick_variant(img, lockup_box()), "black")

    def test_variant_white_on_dark_surface(self):
        img = prep_base(_surface((22, 22, 26)))
        self.assertEqual(pick_variant(img, lockup_box()), "white")

    def test_midtone_surface_is_rejected_not_shipped(self):
        with self.assertRaises(SurfaceRejected) as ctx:
            compose_card(_surface((128, 128, 128)), QUOTES[2])
        self.assertEqual(ctx.exception.reason, "surface_midtone")

    def test_contrast_ratio_matches_wcag(self):
        # black on white is the known 21:1 anchor
        self.assertAlmostEqual(contrast_ratio((0, 0, 0), (255, 255, 255)), 21.0, places=1)
        self.assertAlmostEqual(contrast_ratio((255, 255, 255), (255, 255, 255)), 1.0, places=2)

    def test_illegible_fraction_is_reported_not_gated(self):
        """The measured-and-reported decision, pinned.

        A surface with a hard dark/light split has real low-contrast glyph area but is NOT
        rejected for it — because that same statistic cannot tell "surface texture crossing the
        type" (wanted) from "type leaving the surface" (a defect). Measured across all ten pilot
        cards: brick 2.46% looked right, the paper-on-desk defect 3.98%, shutter 8.76% looked
        right. So it is surfaced to the human reviewing the contact sheet, not enforced.
        """
        import io as _io

        from PIL import Image as _Image

        split = _Image.new("RGB", (1856, 2304), (238, 236, 232))
        split.paste(_Image.new("RGB", (500, 2304), (30, 26, 22)), (1356, 0))
        buf = _io.BytesIO()
        split.save(buf, format="PNG")

        comp = compose_card(buf.getvalue(), QUOTES[3])       # composes rather than raising
        self.assertGreater(comp.illegible_glyph_pct, 0.0,
                           "a hard dark band under light-surface type should register")

    def test_illegible_fraction_is_zero_on_a_uniform_surface(self):
        self.assertEqual(compose_card(_surface(), QUOTES[0]).illegible_glyph_pct, 0.0)

    def test_dark_ink_chosen_on_bright_surface(self):
        comp = compose_card(_surface((238, 236, 232)), QUOTES[2])
        self.assertEqual(comp.lockup_variant, "black")
        self.assertGreater(comp.contrast_ratio, 3.0)

    def test_light_ink_chosen_on_dark_surface(self):
        comp = compose_card(_surface((20, 20, 24)), QUOTES[2])
        self.assertEqual(comp.lockup_variant, "white")
        self.assertGreater(comp.contrast_ratio, 3.0)


class TestComposeCard(unittest.TestCase):
    def test_output_is_exactly_1080x1350(self):
        comp = compose_card(_surface(), QUOTES[0])
        self.assertEqual(Image.open(io.BytesIO(comp.png)).size, (1080, 1350))

    def test_all_ten_pilot_quotes_compose(self):
        for i, quote in enumerate(QUOTES, 1):
            comp = compose_card(_surface(), quote)
            self.assertEqual(" ".join(" ".join(comp.lines).split()), " ".join(quote.split()),
                             f"card {i} text diverged")

    def test_ink_actually_reaches_the_pixels(self):
        """A verbatim assertion alone would also pass on a blank canvas — v0's lesson, reused."""
        from PIL import ImageChops

        blank = prep_base(_surface()).convert("RGB")
        rendered = Image.open(io.BytesIO(compose_card(_surface(), QUOTES[0]).png)).convert("RGB")
        diff = ImageChops.difference(blank, rendered).convert("L")
        self.assertIsNotNone(diff.getbbox(), "nothing was drawn at all")
        self.assertGreater(sum(diff.point(lambda v: 255 if v > 8 else 0).convert("1").getdata()),
                           20_000)

    def test_different_quotes_give_different_pixels(self):
        """Negative control: the template is not ignoring its input."""
        a = compose_card(_surface(), QUOTES[0]).png
        b = compose_card(_surface(), QUOTES[2]).png
        self.assertNotEqual(a, b)

    def test_render_is_deterministic(self):
        a = compose_card(_surface(), QUOTES[0]).png
        b = compose_card(_surface(), QUOTES[0]).png
        self.assertEqual(a, b)

    def test_no_ink_lands_in_the_side_margins(self):
        """Margin control is the thing probe A5 measured the generative path failing at.

        Checked pixel-by-pixel against the untouched base, not by arithmetic — the same standard
        v0's attack 4 used. Two wrinkles this has to respect to stay honest:
          * the card is JPEG, so EVERY pixel differs from the source PNG by a little. An exact
            compare would fail on compression noise and prove nothing, so the bar is a channel
            delta small enough that no glyph could hide under it.
          * the lockup band is excluded — the lockup is supposed to be there.
        The control at the end is what gives the threshold meaning: the text band, measured the
        same way, blows straight through it.
        """
        from PIL import ImageChops, ImageStat

        jpeg_noise_ceiling = 24                       # max channel delta attributable to JPEG
        comp = compose_card(_surface(), QUOTES[3])
        img = Image.open(io.BytesIO(comp.png)).convert("RGB")
        base = prep_base(_surface()).convert("RGB")
        x0, y0, x1, y1 = comp.text_box
        _, lock_top, _, _ = comp.lockup_box

        def peak_delta(band):
            return max(ImageStat.Stat(
                ImageChops.difference(img.crop(band), base.crop(band))).extrema[c][1]
                for c in range(3))

        for band in ((0, 0, x0, lock_top), (x1, 0, CANVAS_W, lock_top), (0, 0, CANVAS_W, y0)):
            self.assertLess(peak_delta(band), jpeg_noise_ceiling,
                            f"ink found outside the text box in band {band}")

        # Control: the same measurement inside the text box must be far above the ceiling,
        # otherwise the threshold above would pass on a card with no text at all.
        self.assertGreater(peak_delta((x0, y0, x1, y1)), 100)

    def test_font_identity_is_recorded(self):
        comp = compose_card(_surface(), QUOTES[0])
        self.assertTrue(comp.font_path)
        # The face is host-dependent and still an open brand dependency; the point of recording it
        # is that a silent substitution shows up in the manifest.
        if comp.font_sha256:
            self.assertEqual(len(comp.font_sha256), 64)

    def test_ink_constants_are_the_two_expected(self):
        self.assertEqual(INK_DARK, (17, 19, 24))
        self.assertEqual(INK_LIGHT, (245, 246, 247))


class TestContactSheet(unittest.TestCase):
    def test_sheet_grids_all_ten(self):
        cards = [(compose_card(_surface(), q).png, f"#{i} · 1,000 impressions")
                 for i, q in enumerate(QUOTES, 1)]
        sheet = Image.open(io.BytesIO(contact_sheet(cards)))
        self.assertEqual(sheet.width, 5 * 420 + 6 * 24)          # 5 columns
        self.assertGreater(sheet.height, 2 * 525)                # 2 rows of 4:5 cells

    def test_sheet_handles_a_partial_row(self):
        cards = [(compose_card(_surface(), QUOTES[0]).png, "#1")] * 3
        self.assertGreater(len(contact_sheet(cards)), 0)


class TestNoPublishingSurface(unittest.TestCase):
    """The council verdict pins v0 to render-and-select. These modules must have no way to post."""

    @staticmethod
    def _code_only(path: Path) -> str:
        """Source with comments and docstrings stripped, so the check reads CODE.

        The naive version of this test failed on these modules' own prose ("no Publer call of any
        kind"), which is the opposite of what it is for — a docstring promising not to publish is
        evidence, not a violation.
        """
        import ast
        import io as _io
        import tokenize

        src = path.read_text()
        out = _io.StringIO()
        prev_end = (1, 0)
        for tok in tokenize.generate_tokens(_io.StringIO(src).readline):
            if tok.type == tokenize.COMMENT:
                continue
            if tok.start[0] > prev_end[0]:
                out.write("\n")
            out.write(tok.string if tok.type != tokenize.STRING else '""')
            prev_end = tok.end
        # Belt and braces: also confirm the module parses, so a mangled strip can't hide anything.
        ast.parse(src)
        return out.getvalue().lower()

    def test_modules_reference_no_publishing_system(self):
        root = Path(__file__).resolve().parent.parent.parent
        for name in ("web/bsu_compose.py", "web/bsu_scene.py", "scripts/bsu_pilot_cards.py"):
            code = self._code_only(root / name)
            for forbidden in ("publer", "clickup", "schedule_publish", "posts/schedule",
                              "media_upload", "sproutsocial"):
                self.assertNotIn(forbidden, code, f"{name} has CODE referencing {forbidden}")

    def test_only_expected_network_hosts_appear(self):
        """The only host any of these actually calls is Vertex.

        `www.googleapis.com` is allowed because the only occurrence is the OAuth SCOPE identifier
        `https://www.googleapis.com/auth/cloud-platform` — a constant string passed to the Google
        auth library, never a request target. That is asserted below rather than waved through.
        """
        import re

        allowed = {"aiplatform.googleapis.com", "www.googleapis.com"}
        root = Path(__file__).resolve().parent.parent.parent
        for name in ("web/bsu_compose.py", "web/bsu_scene.py", "scripts/bsu_pilot_cards.py"):
            src = (root / name).read_text()
            for url in re.findall(r"https?://[\w./-]+", src):
                host = url.split("//", 1)[1].split("/", 1)[0]
                self.assertIn(host, allowed, f"{name} reaches {host}")
                if host == "www.googleapis.com":
                    self.assertTrue(
                        url.startswith("https://www.googleapis.com/auth/"),
                        f"{name} uses www.googleapis.com for something other than a scope: {url}",
                    )

    def test_no_credential_literals_in_source(self):
        root = Path(__file__).resolve().parent.parent.parent
        for name in ("web/bsu_compose.py", "web/bsu_scene.py", "scripts/bsu_pilot_cards.py"):
            src = (root / name).read_text()
            self.assertNotIn("Bearer-API", src)
            self.assertNotIn("bearer ", src.lower().replace('f"bearer {', ""))


if __name__ == "__main__":
    unittest.main(verbosity=2)

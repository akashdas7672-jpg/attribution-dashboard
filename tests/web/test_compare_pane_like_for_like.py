"""The two compare panes must show the SAME elements, at the same size.

OPERATOR, 2026-10-04: "need to make sure comparable elements are fully visible
and shown like for like across each as clearly have not been properly for
tickets vs posts".

The pane asks one question — "are these the same thing?" — so an element that
exists on both sides must appear on both sides. Three ways it did not:

  1. FORMAT WAS ONE-SIDED. The ticket rendered `title_format`; the post carried
     `post_format` all the way to the browser (it is in _candidate and in the
     breakdown-trim allowlist) and then never rendered it.
  2. THE COPY WAS CLIPPED ON BOTH SIDES. Ticket title and post caption both went
     through .rev-prop-cap — font-size 11px, white-space nowrap, ellipsis — one
     truncated line of the single most decisive evidence on the card. The
     no-creative branch already did this right with .rev-textcmp at 15px
     pre-wrap; the creative branch, which is the common case, did not.
  3. THE ROWS DID NOT LINE UP. .rev-compare was align-items:center with a 340px
     image on one side and a 200px dashed placeholder on the other, so the
     ticket's creative sat beside the post's caption.

This test reads the shipped JSX and CSS, not a docstring. Earlier tests in this
repo passed by matching prose that described the bug.

    ./.venv/bin/python tests/web/test_compare_pane_like_for_like.py
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
JSX = (ROOT / "web/ui-next/screens-suggestions.jsx").read_text()
CSS = (ROOT / "web/ui-next/styles.css").read_text()

FAILED = 0


def check(name, got, want):
    global FAILED
    ok = got == want
    if not ok:
        FAILED += 1
    print(f"  {'ok' if ok else 'FAIL'}: {name}" + ("" if ok else f" — got {got!r}, want {want!r}"))


def sug_compare() -> str:
    """The body of SugCompare, up to the next top-level function."""
    i = JSX.index("function SugCompare(")
    j = JSX.index("\nfunction ", i + 1)
    return JSX[i:j]


BODY = sug_compare()
# The creative branch is everything after the text-only early return.
CREATIVE = BODY[BODY.index('rev-question">Do these show the same creative?'):]
# Each branch is two <figure> panes separated by the =/? glyph. Slice from the
# first <figure so the CONTAINER's own classes (rev-question, rev-compare) do not
# land in the left pane and read as an asymmetry.
LEFT, RIGHT = CREATIVE.split('className="rev-vs"', 1)
LEFT = LEFT[LEFT.index("<figure"):]


def classes(frag: str) -> set:
    return set(re.findall(r'className="([a-z0-9 _-]+)"', frag))


print("1. FORMAT appears on both sides, via ONE builder that cannot drift")
check("a shared ticket-meta builder exists", "const sugTicketMeta" in JSX, True)
check("a shared post-meta builder exists", "const sugPostMeta" in JSX, True)
check("the ticket builder reads its format", "title_format" in
      JSX[JSX.index("const sugTicketMeta"):JSX.index("const sugPostMeta")], True)
post_builder = JSX[JSX.index("const sugPostMeta"):]
post_builder = post_builder[:post_builder.index(");") + 2]
check("🔴 the post builder reads its format", "post_format" in post_builder, True)
check("both builders share one join", JSX.count("const sugMeta = "), 1)
# The literal arrays these replaced must not come back anywhere in the file.
check("no hand-rolled post meta array survives",
      bool(re.search(r"\[sugDate\(shown[^]]*\]\.filter", JSX)), False)
check("no hand-rolled ticket meta array survives",
      bool(re.search(r"\[sugDate\(cur[^]]*\]\.filter", JSX)), False)

print("2. THE COPY IS FULLY VISIBLE, and identically on both sides")
check("ticket side uses the full-copy block", "rev-copy" in classes(LEFT), True)
check("post side uses the full-copy block", "rev-copy" in classes(RIGHT), True)
check("🔴 neither side clips copy to one line",
      "rev-prop-cap" in classes(LEFT) or "rev-prop-cap" in classes(RIGHT), False)
check("both sides label the copy block", CREATIVE.count("rev-copy-label"), 2)

cap = re.search(r"\.rev-copy \{(.*?)\}", CSS, re.S)
check(".rev-copy is defined", cap is not None, True)
if cap:
    rule = cap.group(1)
    check("it wraps instead of truncating", "pre-wrap" in rule, True)
    check("it does not ellipsize", "text-overflow" in rule, False)
    check("it does not nowrap", "nowrap" in rule, False)
    size = re.search(r"font-size:\s*([\d.]+)px", rule)
    check("it is at reading size, not 11px", float(size.group(1)) >= 13.0 if size else False, True)
# positive control: the class this replaced really is the clipping one, so the
# checks above are testing a difference that exists.
clip = re.search(r"\.rev-prop-cap \{(.*?)\}", CSS, re.S)
check("positive control: .rev-prop-cap really does clip", 
      bool(clip) and "nowrap" in clip.group(1) and "ellipsis" in clip.group(1), True)

print("3. THE ROWS LINE UP")
comp = re.search(r"\.rev-compare \{(.*?)\}", CSS, re.S).group(1)
check("🔴 panes are top-aligned, not centre-aligned", "align-items: start" in comp, True)
check("...and center is gone", "align-items: center" in comp, False)
media = re.search(r"\.rev-media \{(.*?)\}", CSS, re.S)
check("a fixed-height media cell exists", media is not None, True)
check("both sides put their media in it", 
      "rev-media" in classes(LEFT) and "rev-media" in classes(RIGHT), True)
if media:
    check("the media cell has one height for every state",
          "height: 340px" in media.group(1), True)
# The placeholder must FILL that cell. At its own 200px it is a visibly smaller
# frame than the 340px image opposite — the same asymmetry, one layer down.
fill = re.search(r"\.rev-media > \.rev-fig-empty \{(.*?)\}", CSS, re.S)
check("the empty placeholder fills the media cell", 
      bool(fill) and "height: 100%" in fill.group(1), True)
# positive control: on its own, .rev-fig-empty really is shorter than the cell.
# Anchored to start-of-line: an unanchored search matches the DESCENDANT rule
# `.rev-media > .rev-fig-empty` above, which is the override, not the base — and
# the control then reads the override's own height back as proof of itself.
own = re.search(r"(?m)^\.rev-fig-empty \{(.*?)\}", CSS, re.S)
check("positive control: .rev-fig-empty is 200px by default",
      bool(own) and "height: 200px" in own.group(1), True)

print("4. THE ELEMENT SETS MATCH — the property, not the implementation")
# Classes legitimately on one side only: the ticket's Drive asset filename, and
# the post's below-tau flag. Everything else must be on both.
ASYMMETRIC_OK = {"rev-asset-note", "rev-fig-flag", "rev-fig-dim", "rev-fig",
                 "rev-fig-empty", "rev-asset-none"}
left_only = (classes(LEFT) - classes(RIGHT)) - ASYMMETRIC_OK
right_only = (classes(RIGHT) - classes(LEFT)) - ASYMMETRIC_OK
check("nothing extra on the ticket side", sorted(left_only), [])
check("nothing extra on the post side", sorted(right_only), [])

print("FAIL" if FAILED else "PASS")
sys.exit(1 if FAILED else 0)

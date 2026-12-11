"""Tests for web/deck_full_template.py + web/deck_full_generate.py — the Slides template.

No network, no pytest. Run directly:
    ./.venv/bin/python tests/web/test_deck_full_template.py

The template is the last place the deck's honesty rules can be silently lost: every guarantee
`deck_full` enforces over the token SET can still be defeated by a box that does not exist, is
too small for its sentence, or sits on top of another. So this file tests the template as a
CONTRACT, in five groups:

  1. COVERAGE — the slot set equals the spec's token set exactly, both directions, and no
     token has two slots (replaceAllText would fill both).
  2. GEOMETRY — every element is on the canvas, and no two slots overlap. An overlap is not
     cosmetic here: the empty-state boxes exist to be READ on a week that produced them, and
     a box drawn over them would hide exactly the honest form they carry.
  3. FIT — every token's LONGEST REAL STRING fits its box. The strings are a measured fixture
     (longest live value over all 12 selectable weeks on the hosted DB, 2026-07-27, plus each
     declared absent form), not invented examples — the Slides API cannot shrink text to fit,
     so a slot that overruns SPILLS across the slide.
  4. EMISSION — build_requests produces one addressable shape/cell per token.
  5. ADVERSARIAL — the three ways template and assembler can disagree, each of which must
     fail loudly: a value with no box, a box with no value, and a value in the wrong box.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

# Generated decks are parented into the shared team folder; the generate path verifies
# the folder before copying (web/deck_parent.py), so the fakes below answer for this id.
os.environ["DECK_PARENT_FOLDER_ID"] = "SHARED-DECK-FOLDER-TEST"

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

from web import deck_full as full            # noqa: E402
from web import deck_full_generate as gen    # noqa: E402
from web import deck_full_template as tpl    # noqa: E402

FIXTURE = Path(__file__).parent / "fixtures" / "deck_full_token_maxlen.json"

_fails: list[str] = []


def check(cond, msg):
    if cond:
        print(f"  ok   {msg}")
    else:
        print(f"  FAIL {msg}")
        _fails.append(msg)


def raises(fn, exc=Exception, contains=None):
    try:
        fn()
    except exc as e:                                  # noqa: BLE001
        return contains is None or contains in str(e)
    except Exception:                                 # noqa: BLE001
        return False
    return False


# --------------------------------------------------------------------------- #
# 1. Coverage — the drift guarantee, carried to the file the reader sees
# --------------------------------------------------------------------------- #
def test_coverage():
    print("\n[1] coverage — slot set == spec token set")
    slots = tpl.slots()
    declared = {r["token"] for r in full.token_spec()}
    check(len(declared) == 376, f"spec declares 376 tokens (got {len(declared)})")
    check(len(slots) == len(declared),
          f"template has one slot per token ({len(slots)} vs {len(declared)})")
    check(set(slots) == declared, "slot set equals the spec token set, both directions")
    check(len(tpl.layout()) == 15, f"15 slides (got {len(tpl.layout())})")

    # every slide in the spec has at least its own tokens' slots on the matching slide
    by_spec: dict[int, set] = {}
    for r in full.token_spec():
        by_spec.setdefault(r["slide"], set()).add(r["token"])
    misplaced = [t for t, s in slots.items()
                 if t not in by_spec.get(s["slide"], set())]
    check(not misplaced,
          f"every token's slot is on ITS OWN spec slide ({len(misplaced)} misplaced)")

    check(all(s["object_id"] for s in slots.values()),
          "every slot carries a deterministic read-back address")
    oids = [(s["object_id"], s["cell"]) for s in slots.values()]
    check(len(set(oids)) == len(oids), "no two tokens share one shape/cell address")


# --------------------------------------------------------------------------- #
# 2. Geometry
# --------------------------------------------------------------------------- #
def _rects(slide):
    """(token_or_None, x, y, w, h) for every element on one slide."""
    out = []
    for el in slide["elements"]:
        if el["kind"] == "box":
            out.append((el["token"], el["x"], el["y"], el["w"], el["h"]))
        else:
            total_h = tpl._HEADER_ROW_H + (el["rows"] - 1) * tpl._DATA_ROW_H
            out.append((None, el["x"], el["y"], tpl.CONTENT_W, total_h))
    return out


def test_geometry():
    print("\n[2] geometry — on canvas, and no slot drawn over another")
    off, overlaps = [], []
    for sl in tpl.layout():
        rects = _rects(sl)
        for tok, x, y, w, h in rects:
            if x < 0 or y < 0 or x + w > tpl.CANVAS_W + 0.01 or y + h > tpl.CANVAS_H + 0.01:
                off.append((sl["n"], tok, x, y, w, h))
        for i in range(len(rects)):
            for j in range(i + 1, len(rects)):
                a, b = rects[i], rects[j]
                if (a[1] < b[1] + b[3] - 0.01 and b[1] < a[1] + a[3] - 0.01
                        and a[2] < b[2] + b[4] - 0.01 and b[2] < a[2] + a[4] - 0.01):
                    overlaps.append((sl["n"], a[0], b[0]))
    check(not off, f"every element sits inside 720x405pt ({len(off)} off-canvas: {off[:3]})")
    check(not overlaps,
          f"no two elements overlap ({len(overlaps)} overlapping: {overlaps[:3]})")

    # The title box is the source deck's own, to the point.
    check(tpl.TITLE_BOX == (49.0, -5.0, 524.0, 58.0),
          "title box matches the Archive VX source exactly")
    check(tpl.CANVAS_W == 720.0 and tpl.CANVAS_H == 405.0,
          "canvas is the source deck's 720x405pt")

    # The trend grids are the layout-risk slides: an 11-row populated grid must fit.
    for sl in tpl.layout():
        for el in sl["elements"]:
            if el["kind"] == "table":
                total_h = tpl._HEADER_ROW_H + (el["rows"] - 1) * tpl._DATA_ROW_H
                check(el["rows"] == 14,
                      f"slide {sl['n']} grid is 14 rows (header + 11 weeks + avg + diff)")
                check(el["y"] + total_h <= tpl.CANVAS_H,
                      f"slide {sl['n']} populated grid ends at "
                      f"{el['y'] + total_h:.0f}pt, inside the 405pt slide")
                check(abs(sum(el["col_w"]) - tpl.CONTENT_W) < 0.01,
                      f"slide {sl['n']} columns sum to the 668pt text column")


# --------------------------------------------------------------------------- #
# 3. Fit — against MEASURED strings
# --------------------------------------------------------------------------- #
def test_fit():
    print("\n[3] fit — longest real string per token fits its box")
    if not FIXTURE.exists():
        check(False, f"fixture missing: {FIXTURE}")
        return
    fx = json.loads(FIXTURE.read_text())
    longest = fx["longest"]
    check(len(longest) == 376, f"fixture covers all 376 tokens (got {len(longest)})")

    # Two DIFFERENT guarantees, because they are not equally negotiable.
    #
    # (i) A DISCLOSURE must fit at the template's own size. These are the deck's claims —
    #     the grain, the scope, the exclusion, the coverage. A claim that shrinks to fit is a
    #     claim the layout is allowed to overrule, so none of them may ever need an override.
    # (ii) A DATA VALUE may be shrunk, within a readability floor. Captions are user text of
    #      unbounded length; the honest handling is a computed size, then a MARKED truncation.
    bad = tpl.fit_violations(longest)
    over = {b["token"] for b in bad}
    value_slots = {t for t in longest
                   if any(k in t for k in ("_caption", "_beyond", "_visible", "_link"))}
    disclosure_overflow = sorted(over - value_slots)
    check(not disclosure_overflow,
          f"no DISCLOSURE overflows at the template's own size "
          f"({len(disclosure_overflow)}: {disclosure_overflow[:4]})")
    for b in bad:
        print(f"       (shrinks) slide {b['slide']} {b['token']}: {b['chars']} chars needs "
              f"{b['lines_needed']} lines, box holds {b['lines_fit']} ({b['box']})")

    # After the computed shrink, everything fits — and anything that could not is TRUNCATED
    # with a visible mark, never silently clipped and never spilling across the slide.
    plan = tpl.shrink_plan(longest)
    slots_all = tpl.slots()
    unfit = [t for t, p in plan.items()
             if not tpl.fits(p["text"], slots_all[t]["w"], slots_all[t]["h"], p["pt"])]
    check(not unfit, f"after shrink, every value fits its box ({len(unfit)} still over)")
    check(all(p["pt"] >= tpl.FIT_MIN_PT for p in plan.values()),
          f"no value is shrunk below the {tpl.FIT_MIN_PT}pt readability floor")
    trunc = sorted(t for t, p in plan.items() if p["truncated"])
    check(all(plan[t]["text"].endswith(tpl.TRUNCATION_MARK) for t in trunc),
          f"every truncation carries a visible mark ({len(trunc)} truncated: {trunc})")
    check(all(t in value_slots for t in trunc),
          "only user-text values are ever truncated — never a disclosure")
    print(f"       worst case over 12 weeks: {len(plan)} values shrink, "
          f"{len(trunc)} truncate ({trunc})")

    # The honest-state forms specifically: a box whose absent form is a SENTENCE must have
    # room for a sentence. These are the tokens the spec marks REQUIRED.
    required = ("deck_coverage", "tx_coverage", "tx_window_basis", "tx_views_caveat",
                "x_rank_basis", "x_exclusion", "x_scope", "th_rank_basis", "th_exclusion",
                "th_scope", "x_trend_basis", "th_trend_basis", "li_trend_basis",
                "li_article_absence", "li_timing_label", "li_timing_note",
                "li_timing_rejected")
    slots = tpl.slots()
    for t in required:
        s = slots.get(t)
        v = longest.get(t, "")
        check(s is not None and tpl.fits(v, s["w"], s["h"], s["pt"]),
              f"REQUIRED {t}: {len(v)} chars fit "
              f"{s['w']:.0f}x{s['h']:.0f}pt @{s['pt']}pt" if s else f"REQUIRED {t}: NO SLOT")

    # The fit model must actually be capable of failing.
    check(not tpl.fits("x" * 4000, 100, 12, 9), "fit model rejects a string that cannot fit")
    check(tpl.fits("", 1, 1, 9), "an empty value always fits")


# --------------------------------------------------------------------------- #
# 4. Emission
# --------------------------------------------------------------------------- #
def test_emission():
    print("\n[4] emission — one addressable shape/cell per token")
    # Derived from the layout rather than a hard-coded range, so adding a slide cannot make
    # this test fail for a reason that has nothing to do with what it checks.
    ids = {sl["n"]: f"vd_slide_{sl['n']}" for sl in tpl.layout()}
    reqs = tpl.build_requests(ids)
    kinds: dict[str, int] = {}
    for r in reqs:
        for k in r:
            kinds[k] = kinds.get(k, 0) + 1
    check(kinds.get("createShape", 0) >= 146,
          f"a shape per box slot plus furniture (createShape={kinds.get('createShape')})")
    check(kinds.get("createTable", 0) == 3, f"3 trend grids (got {kinds.get('createTable')})")
    n_slides = len(tpl.layout())
    n_ruled = sum(1 for sl in tpl.layout() if sl["rule"])
    check(kinds.get("updatePageProperties", 0) == n_slides,
          f"every slide gets the #EEEEEE background ({n_slides})")
    check(kinds.get("createLine", 0) == n_ruled,
          f"{n_ruled} content slides get the rule; the title slide does not")
    check(n_slides - n_ruled == 1, "exactly one slide (the title) has no rule")

    # every token's literal appears exactly once across all inserted text
    inserted = [r["insertText"]["text"] for r in reqs if "insertText" in r]
    blob = "\n".join(inserted)
    missing = [t for t in tpl.slots() if ("{{" + t + "}}") not in blob]
    check(not missing, f"every token literal is emitted ({len(missing)} missing)")
    dupes = [t for t in tpl.slots() if blob.count("{{" + t + "}}") != 1]
    check(not dupes, f"no token literal is emitted twice ({len(dupes)}: {dupes[:4]})")

    pages = {r[k]["elementProperties"]["pageObjectId"] for r in reqs for k in r
             if k in ("createShape", "createLine", "createTable")}
    check(pages <= set(ids.values()), "every created element targets a known slide")

    # REQUEST SHAPE. Every request is a real Slides request type, and every one addresses its
    # target by the field name that request actually takes. This test exists because the first
    # build attempt died on a 400: updateTableColumn/RowProperties take `objectId`, not the
    # `tableObjectId` that reads naturally — a mistake no amount of local logic testing catches
    # and that costs a round-trip and an orphaned Drive file to find.
    KNOWN = {"createSlide", "createShape", "createLine", "createTable", "insertText",
             "updateTextStyle", "updateParagraphStyle", "updatePageProperties",
             "updateLineProperties", "updateTableColumnProperties",
             "updateTableRowProperties", "updateTableCellProperties",
             "updateTableBorderProperties", "deleteObject", "replaceAllText"}
    unknown = sorted({k for r in reqs for k in r} - KNOWN)
    check(not unknown, f"every request is a known Slides request type ({unknown})")

    ELEMENT_PROPS = {"createShape", "createLine", "createTable"}
    BY_OBJECT_ID = {"insertText", "updateTextStyle", "updateParagraphStyle",
                    "updatePageProperties", "updateLineProperties",
                    "updateTableColumnProperties", "updateTableRowProperties",
                    "updateTableCellProperties", "updateTableBorderProperties"}
    misaddressed = []
    for r in reqs:
        for k, body in r.items():
            if k in BY_OBJECT_ID and "objectId" not in body:
                misaddressed.append((k, sorted(body)[:4]))
            if k in ELEMENT_PROPS and "elementProperties" not in body:
                misaddressed.append((k, sorted(body)[:4]))
    check(not misaddressed,
          f"every request addresses its target by `objectId` ({misaddressed[:3]})")
    check(not any("tableObjectId" in body for r in reqs for body in r.values()),
          "no request uses `tableObjectId` — the Slides API has no such field")


# --------------------------------------------------------------------------- #
# 5. Adversarial — the three ways template and assembler can disagree
# --------------------------------------------------------------------------- #
class FakeSession:
    """Minimal Slides/Drive stub: records requests, serves a scripted read-back."""

    def __init__(self, get_payload=None):
        self.batches: list[list[dict]] = []
        self.get_payload = get_payload or {"slides": []}
        self.copied = None

    class _R:
        def __init__(self, code, body):
            self.status_code, self._b, self.text = code, body, json.dumps(body)

        def json(self):
            return self._b

    def post(self, url, **kw):
        if "/copy" in url:
            self.copied = url
            return self._R(200, {"id": "NEWID"})
        reqs = kw.get("json", {}).get("requests", [])
        self.batches.append(reqs)
        replies = [{"replaceAllText": {"occurrencesChanged": 1}} if "replaceAllText" in r
                   else {} for r in reqs]
        return self._R(200, {"replies": replies})

    def get(self, url, **kw):
        if "SHARED-DECK-FOLDER-TEST" in url:
            return self._R(200, {"id": "SHARED-DECK-FOLDER-TEST",
                                 "mimeType": "application/vnd.google-apps.folder",
                                 "trashed": False,
                                 "capabilities": {"canAddChildren": True}})
        return self._R(200, self.get_payload)


def _payload(shapes: dict, cells=None):
    """A presentations.get body with one slide carrying the given shapes/cells."""
    els = [{"objectId": oid, "shape": {"text": {"textElements": [
        {"textRun": {"content": txt}}]}}} for oid, txt in shapes.items()]
    for tid, rows in (cells or {}).items():
        els.append({"objectId": tid, "table": {"tableRows": [
            {"tableCells": [{"text": {"textElements": [{"textRun": {"content": c}}]}}
                            for c in row]} for row in rows]}})
    return {"title": "t", "slides": [{"objectId": "p1", "pageElements": els}]}


def test_adversarial():
    print("\n[5] adversarial — every disagreement must fail loudly")
    real_layout = tpl.layout
    spec_tokens = {r["token"] for r in full.token_spec()}

    # (a) A VALUE WITH NO BOX — the template drops a slot.
    def drop_one():
        plan = real_layout()
        for sl in plan:
            for el in sl["elements"]:
                if el["kind"] == "box" and el["token"] == "li_article_absence":
                    el["token"] = None
                    el["text"] = "static"
        return plan
    tpl.layout = drop_one
    check(raises(tpl._assert_covers_spec, AssertionError, "no box"),
          "(a) a spec token with no box is an AssertionError at build time")
    tpl.layout = real_layout

    # (b) A BOX WITH NO VALUE — the template invents a token.
    def add_one():
        plan = real_layout()
        plan[0]["elements"].append(tpl._slot("li_ghost_metric", 10, 380, 100, 12, 8))
        return plan
    tpl.layout = add_one
    check(raises(tpl._assert_covers_spec, AssertionError, "no spec token"),
          "(b) a template box with no spec token is an AssertionError at build time")
    tpl.layout = real_layout

    # (c) TWO SLOTS FOR ONE TOKEN — replaceAllText would fill both.
    def dupe():
        plan = real_layout()
        plan[0]["elements"].append(tpl._slot("deck_title", 10, 380, 100, 12, 8))
        return plan
    tpl.layout = dupe
    check(raises(tpl.slots, AssertionError, "two slots"),
          "(c) a token with two slots is refused (its value would print twice)")
    tpl.layout = real_layout

    # (d) At GENERATE time: a token that changed nothing had no box in the file.
    order = [r["token"] for r in full.token_spec()]
    replies = [{"replaceAllText": {"occurrencesChanged": 1}} for _ in order]
    replies[7] = {"replaceAllText": {"occurrencesChanged": 0}}
    check(raises(lambda: gen._check_occurrences({t: "" for t in order}, replies),
                 RuntimeError, "NO box"),
          "(d) a token that matched 0 boxes raises at generate time, never silently skips")
    good = [{"replaceAllText": {"occurrencesChanged": 1}} for _ in order]
    check(not raises(lambda: gen._check_occurrences({t: "" for t in order}, good), Exception),
          "(d) a fully-matched fill passes")

    # (e) A literal {{token}} must never reach a slide.
    back = gen.read_back(FakeSession(_payload({"a": "fine", "b": "{{li_ghost}}"},
                                              {"t1": [["ok", "{{x_ghost}}"]]})), "P")
    res = gen.residual_tokens(back)
    check({r["token"] for r in res} == {"{{li_ghost}}", "{{x_ghost}}"},
          "(e) residual tokens are found in BOTH shapes and table cells")
    s = FakeSession(_payload({"b": "{{li_ghost}}"}))
    found = gen._sweep_unfilled(s, "P")
    ins = [r["insertText"]["text"] for batch in s.batches for r in batch if "insertText" in r]
    check(found and ins == [gen.UNFILLED_MARK],
          "(e) an unfilled box is overwritten with a visible error state, not left as syntax")

    # ...but a CAPTION that happens to contain braces is Founder's text, not a template box. It
    # is reported (the run still fails) and NOT rewritten — falsifying a quote to report a
    # template bug would be a worse outcome than the bug.
    s2 = FakeSession(_payload({"b": "he said {{whatever}} and moved on"}))
    found2 = gen._sweep_unfilled(s2, "P")
    ins2 = [r for batch in s2.batches for r in batch if "insertText" in r]
    check(found2 and not ins2,
          "(e) a value merely CONTAINING braces is reported but never overwritten")
    check(raises(lambda: gen.generate_full_deck(
              FakeSession(_payload({"b": "{{li_ghost}}"})), "TID",
              {t: "v" for t in spec_tokens}, "n"), RuntimeError, "unfilled"),
          "(e) generate RAISES when any box was left unfilled")

    # (f) The token set handed to generate must be the spec's, both directions.
    short = {t: "v" for t in list(spec_tokens)[:-1]}
    check(raises(lambda: gen.generate_full_deck(FakeSession(), "TID", short, "n"),
                 AssertionError, "unfilled"),
          "(f) generate refuses a token set missing a declared token")
    extra = {t: "v" for t in spec_tokens} | {"made_up": "v"}
    check(raises(lambda: gen.generate_full_deck(FakeSession(), "TID", extra, "n"),
                 AssertionError, "undeclared"),
          "(f) generate refuses a token set carrying an undeclared token")

    # (g) A VALUE IN THE WRONG BOX — verify must not pass just because the string is present
    #     SOMEWHERE in the deck. Two tokens' values are swapped between their own slots.
    slots = tpl.slots()
    a, b = "deck_title", "deck_platforms"
    payload = _payload({slots[a]["object_id"]: "WRONG-B",
                        slots[b]["object_id"]: "WRONG-A"})
    out = gen.verify(FakeSession(payload), "P", {a: "WRONG-A", b: "WRONG-B"})
    check(out["ok"] == 0 and len(out["failed"]) == 2,
          "(g) two values swapped between their own slots are BOTH caught, "
          "not passed by string presence")
    payload_ok = _payload({slots[a]["object_id"]: "A", slots[b]["object_id"]: "B"})
    out2 = gen.verify(FakeSession(payload_ok), "P", {a: "A", b: "B"})
    check(out2["ok"] == 2 and not out2["failed"], "(g) correctly-placed values verify clean")

    # (h) replaceAllText covers every token, empty values included, case-sensitively.
    reqs = gen.replace_requests({t: "" for t in spec_tokens})
    check(len(reqs) == 376, f"(h) one replaceAllText per token (got {len(reqs)})")
    check(all(r["replaceAllText"]["containsText"]["matchCase"] for r in reqs),
          "(h) every replacement is case-sensitive")
    empties = [r for r in reqs if r["replaceAllText"]["replaceText"] == ""]
    check(len(empties) == 376,
          "(h) an empty value is still REPLACED — that is what stops a literal {{token}}")


# --------------------------------------------------------------------------- #
# 6. The palette is the source deck's, not a new one
# --------------------------------------------------------------------------- #
def test_palette():
    print("\n[6] palette — measured off Archive VX, not invented")
    check(tpl.BG == (0.93333334, 0.93333334, 0.93333334), "background is its LIGHT2 #EEEEEE")
    check(tpl.BODY == (0.34901962, 0.34901962, 0.34901962), "body text is its DARK2 #595959")
    check(tpl.TITLE_RED == (0.93333334, 0.20392157, 0.2), "header red is its #EE3433")
    check(tpl.DISPLAY_FONT == "Bebas Neue" and tpl.BODY_FONT == "Arial",
          "fonts are its Bebas Neue / Arial pair")
    titles = [sl["title"] for sl in tpl.layout() if sl["title"]]
    for word in ("overview", "TOP tweets", "TOP Threads", "Linkedin weekly overview",
                 "Top BSU", "Top TEXT", "Top videos", "bottom", "TOP ARTICLES"):
        check(word in titles, f"slide title {word!r} reuses the source deck's own wording")

    # deck_full_template must NEVER be able to write to the IG deck's template-of-record.
    # The Archive VX deck is a read-only DESIGN reference. Its docstring citation is elided
    # on purpose: the full file id appears nowhere, so no code path here can open, copy or
    # write to the deck the team actually uses.
    src = (ROOT / "web" / "deck_full_template.py").read_text()
    check("1sIT8h5L_B3fmFuIvkMF41yqBuLoR8SwDIrUM5Im5seL" not in src,
          "the Archive VX file id is never complete in source — it cannot be opened from here")
    check("1rGF1w3Q" in src, "its provenance IS cited, elided, so the design is traceable")
    check("DECK_FULL_TEMPLATE_ID" in src and "MASTER_TEMPLATE_ID" not in src,
          "the full deck reads its OWN template variable, never the IG deck's")


if __name__ == "__main__":
    test_coverage()
    test_geometry()
    test_fit()
    test_emission()
    test_adversarial()
    test_palette()
    print("\n" + "=" * 70)
    if _fails:
        print(f"FAILED: {len(_fails)}")
        for f in _fails:
            print("  -", f)
        sys.exit(1)
    print("all checks passed")

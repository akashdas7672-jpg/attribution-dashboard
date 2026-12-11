"""Tests for web/deck_facebook.py — the Facebook per-post card.

No network, no DB, no pytest. Run:
    ./.venv/bin/python tests/web/test_deck_facebook.py

The load-bearing property is D3: on Facebook, absence arrives as a literal 0, so a card that
degrades on `is not None` renders a confident fabricated zero. Measured on the hosted corpus
2026-07-31, all handles all time: 9,959 of 11,507 FB posts carry `saves` as a literal 0 and
ZERO posts anywhere have saves > 0. `test_structurally_absent_metric_never_renders_as_zero`
is the regression guard and is mutation-proved in the PR — reverting `_present` to the
emit-on-not-None behaviour must make it fail.

Fixture values below are the four M3 posts, read from the hosted DB (docs/fb-post-card-2026-07-31).
Note the natural spread: fixture A's saves is NULL, B/C/D's is a literal 0 — both absence shapes
are exercised without construction.
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

from web import deck_cards as dc          # noqa: E402
from web import deck_facebook as fb       # noqa: E402

PNG_MAGIC = b"\x89PNG\r\n\x1a\n"


def _is_png(b) -> bool:
    return isinstance(b, bytes) and b[:8] == PNG_MAGIC


# The four M3 fixtures, exactly as they read on hosted 2026-07-31.
FIXTURES = {
    "A": {"post_format": "FACEBOOK_REEL", "impressions": 3020388, "reach": 2722660,
          "views": 1620805, "likes": 49363, "comments": 1501, "shares": 6254,
          "saves": None, "interactions": 97400, "editor": None},
    "B": {"post_format": "FACEBOOK_REEL", "impressions": 1235948, "reach": 759018,
          "views": 404406, "likes": 5029, "comments": 350, "shares": 294,
          "saves": 0, "interactions": 76486, "editor": None},
    "C": {"post_format": "FACEBOOK_POST", "impressions": 13688323, "reach": 9409036,
          "views": None, "likes": 135352, "comments": 5156, "shares": 39635,
          "saves": 0, "interactions": 359768, "editor": None},
    "D": {"post_format": "FACEBOOK_POST", "impressions": 2499646, "reach": 1686130,
          "views": None, "likes": 5533, "comments": 717, "shares": 518,
          "saves": 0, "interactions": 59356, "editor": None},
}


def _rows(perf: dict) -> list:
    return fb._fb_engagement_rows(perf) + fb._fb_overview_rows(perf)


def _drawn(perf: dict) -> list:
    """The rows that survive render_card's own filter — i.e. what actually reaches the canvas."""
    return [r for r in _rows(perf) if r[1] is not None]


# --------------------------------------------------------------------------- #
# D3 — the regression guard
# --------------------------------------------------------------------------- #
# A performer whose RENDERED metrics are themselves absent-as-zero. The four M3 fixtures cannot
# carry this load: their zeros all sit in saves/comments/interactions, which are not rows, so a
# guard regression is invisible to them. These are the shapes that actually kill a mutant.
#   impressions 0 + views present -> the exact D1 fallback trap (reachable: impressions == 0 on
#   545 FB posts corpus-wide, 9 of them flagship).
ZERO_SHAPES = {
    "impressions-absent, views present": {"impressions": 0, "views": 1620805, "reach": 2722660,
                                          "likes": 49363, "shares": 6254, "saves": 0},
    "reach-absent (the D1 coercion)": {"impressions": 3020388, "views": 1620805, "reach": 0,
                                       "likes": 49363, "shares": 6254, "saves": 0},
    "likes key missing entirely": {"impressions": 3020388, "reach": 2722660, "shares": 6254},
    "shares literal zero": {"impressions": 3020388, "reach": 2722660, "likes": 49363,
                            "shares": 0, "saves": 0},
    "everything absent": {"impressions": 0, "reach": 0, "likes": 0, "shares": 0, "saves": 0,
                          "comments": 0, "interactions": 0},
}


def test_structurally_absent_metric_never_renders_as_zero():
    """THE D3 REGRESSION TEST. Fails if a structurally-absent metric reaches the card as 0.

    Two independent defences, each mutation-killed by a DIFFERENT assertion below — they are not
    interchangeable, so the test names which is which:
      * assertions 1/3/4 kill a `_present` revert (emit-on-not-None over a coerced 0);
      * assertion 2 kills a spec revert (saves/comments put back into a row list).
    Reverting only one still fails this test. Assertion 1 is the load-bearing one and it runs on
    ZERO_SHAPES, not on the M3 fixtures — the fixtures' zeros are all in columns we never render,
    so they cannot detect a guard regression at all."""
    # 1. No absent metric is ever DRAWN as a zero — on the shapes where a zero is actually
    #    reachable. Under emit-on-not-None every one of these draws a "0".
    for name, perf in ZERO_SHAPES.items():
        for _key, val, label in _drawn(perf):
            assert val != 0, f"{name}: fabricated zero reached the card — {label} = {val}"
        # and the absent metric must be gone, not merely non-zero
        drawn_labels = [r[2] for r in _drawn(perf)]
        for label, src in (("Views", "impressions"), ("Viewers", "reach"),
                           ("Likes", "likes"), ("Shares", "shares")):
            if not perf.get(src):
                assert label not in drawn_labels, \
                    f"{name}: {label} drew despite {src}={perf.get(src)!r}"

    # 1b. The D1 fallback trap, stated directly: Views must be ABSENT when impressions is 0,
    #     even though `views` carries a large number right beside it.
    trap = ZERO_SHAPES["impressions-absent, views present"]
    assert "Views" not in [r[2] for r in _drawn(trap)], \
        "Views fell back to the 3-second-views column when impressions was absent"

    # 2. The never-read metrics are absent by KEY from the specs, not merely zero-valued.
    for tag, perf in FIXTURES.items():
        keys = [r[0] for r in _rows(perf)]
        for banned in fb.FB_NEVER_EMITTED:
            assert banned not in keys, f"fixture {tag}: {banned!r} must never be a Facebook row"
    spec_keys = {k for _g, k, _l in fb._ENGAGEMENT_SPEC + fb._OVERVIEW_SPEC}
    assert not (spec_keys & set(fb.FB_NEVER_READ)), \
        f"a spec reads a banned metric: {spec_keys & set(fb.FB_NEVER_READ)}"

    # 3. An all-absent performer renders NO card at all — not a card full of zeros. Under
    #    emit-on-not-None this returns two PNGs reading "Views 0 / Viewers 0 / Likes 0 / Shares 0".
    dead = ZERO_SHAPES["everything absent"]
    assert fb.fb_engagement_card(dead) is None, "all-zero perf must yield NO engagement card"
    assert fb.fb_overview_card(dead) is None, "all-zero perf must yield NO overview card"

    # 4. Pixel-level. NOT the tautology of comparing dicts that differ only in unread keys — this
    #    compares a payload whose RENDERED metric is a zero against one where that metric is
    #    simply absent. They must be byte-identical; under emit-on-not-None the zero draws an
    #    extra column and the layout shifts.
    zero_shares = {"impressions": 3020388, "reach": 2722660, "likes": 49363, "shares": 0}
    no_shares = {"impressions": 3020388, "reach": 2722660, "likes": 49363}
    assert fb.fb_engagement_card(zero_shares) == fb.fb_engagement_card(no_shares), \
        "a literal-zero shares rendered a column that absence does not"
    zero_reach = {"impressions": 3020388, "reach": 0}
    no_reach = {"impressions": 3020388}
    assert fb.fb_overview_card(zero_reach) == fb.fb_overview_card(no_reach), \
        "a literal-zero reach rendered a Viewers column that absence does not"
    print("  ok: 5 zero-shapes draw no zero; Views never falls back to the 3-second column; "
          "specs read no banned key; all-absent -> no card; zero renders identically to absence")


def test_present_maps_every_absence_shape_to_none_and_never_raises():
    """_present is the guard. It must never raise: a raise on the synchronous generate path costs
    the whole deck a 503, where the old code merely rendered one wrong line
    (docs/deck-d1-reach-zero-2026-07-27 §7). `int()` fails with more than TypeError/ValueError —
    inf and Decimal('Infinity') raise OverflowError, and a hostile __int__ raises anything."""
    from decimal import Decimal  # noqa: PLC0415

    class _Hostile:
        def __int__(self):
            raise RuntimeError("boom")

    class _Overflowing:
        def __int__(self):
            raise OverflowError("too big")

    absences = (None, 0, 0.0, -1, -12345, "", "0", "abc", [], {}, False, True,
                float("nan"), float("inf"), float("-inf"), Decimal("Infinity"),
                Decimal("NaN"), _Hostile(), _Overflowing(), 0.4, -0.0, object())
    for absent in absences:
        assert fb._present(absent) is None, f"{absent!r} must read as absence"
    for real, want in ((1, 1), (294, 294), (3020388, 3020388), ("6254", 6254),
                       (2.9, 2), (Decimal("49363"), 49363)):
        assert fb._present(real) == want, f"{real!r} must survive as {want}"
    # and the public card entry points must survive the same inputs without raising
    for bad in (float("inf"), Decimal("Infinity"), _Hostile(), 10**400):
        fb.fb_overview_card({"impressions": bad, "reach": 2722660})
        fb.fb_engagement_card({"likes": bad, "shares": 6254})
    print(f"  ok: {len(absences)} absence shapes -> None (incl. inf/NaN/Decimal/hostile __int__), "
          "positives survive, card entry points never raise")


def test_render_card_shared_behaviour_is_untouched():
    """Requirement (b): saves is REAL on Instagram. The IG path must still emit a literal 0."""
    ig_rows = dc._engagement_rows({"likes": 10, "comments": 2, "shares": 3, "saves": 0})
    assert ("saves", 0, "Saves") in ig_rows, "IG must still carry saves, including a real 0"
    assert _is_png(dc.render_card("Engagement", ig_rows)), "IG card still renders its 0 line"
    # and render_card's own filter is still the None-based one we rely on
    assert dc.render_card("X", [("likes", None, "Likes")]) is None
    assert _is_png(dc.render_card("X", [("likes", 0, "Likes")])), \
        "render_card must still draw a literal 0 — the FB guard lives in deck_facebook, not here"
    print("  ok: render_card unchanged — IG saves=0 still renders; None still drops")


# --------------------------------------------------------------------------- #
# Field decisions
# --------------------------------------------------------------------------- #
def test_views_reads_impressions_never_the_views_column():
    """Fixture A: impressions 3,020,388 (Meta says 3.0M) vs views 1,620,805 (Meta's 3-second
    views). Printing the latter under a "Views" label is the D1 defect."""
    rows = dict((r[0], r[1]) for r in fb._fb_overview_rows(FIXTURES["A"]))
    assert rows["views"] == 3020388, f"Views must read impressions, got {rows['views']}"
    assert rows["views"] != 1620805, "Views must NOT read the 3-second-views column"
    assert dc._fmt(rows["views"]) == "3.0M", "renders as Meta's own 3.0M"
    # Fixture C (BSU) has views NULL — under the IG expression the headline metric vanishes.
    c = dict((r[0], r[1]) for r in fb._fb_overview_rows(FIXTURES["C"]))
    assert c["views"] == 13688323 and FIXTURES["C"]["views"] is None, \
        "BSU must still show Views from impressions where the views column is NULL"
    print("  ok: Views=impressions on reels and BSU; the 3-second-views column is never read")


def test_comments_interactions_and_saves_are_never_emitted():
    for tag, perf in FIXTURES.items():
        keys = [r[0] for r in _rows(perf)]
        assert keys == ["likes", "shares", "views", "reach"], \
            f"fixture {tag} rendered unexpected rows: {keys}"
    assert set(fb.FB_CARD_METRICS) == {"views", "reach", "likes", "shares"}
    print("  ok: every fixture renders exactly Likes/Shares/Views/Viewers")


# --------------------------------------------------------------------------- #
# Per-format empty states + editor credit
# --------------------------------------------------------------------------- #
def test_each_format_empty_state_is_absence_not_zero():
    """Reels / BSU / Text. Absent means absent — no zero, no dash, no placeholder."""
    reel = FIXTURES["A"]
    bsu = FIXTURES["C"]
    text = {"post_format": "FACEBOOK_POST", "impressions": 84210, "reach": 61044,
            "views": None, "likes": 912, "comments": 44, "shares": 61,
            "saves": 0, "interactions": 1130, "editor": None}
    for tag, perf in (("Reel", reel), ("BSU", bsu), ("Text", text)):
        drawn = [r[0] for r in _drawn(perf)]
        assert drawn == ["likes", "shares", "views", "reach"], f"{tag}: {drawn}"
        assert _is_png(fb.fb_engagement_card(perf)) and _is_png(fb.fb_overview_card(perf))
    # A reel with no reach reported draws Likes/Shares/Views and simply no Viewers line.
    no_reach = dict(reel, reach=0)
    assert [r[0] for r in _drawn(no_reach)] == ["likes", "shares", "views"]
    print("  ok: Reel/BSU/Text all draw 4 lines; a reach-less reel drops Viewers, prints no 0")


def test_editor_credit_blank_means_absent():
    """FB credit coverage is 0/32 — blank is the NORMAL case, never an error state.

    The shape that matters is the one `_performers` actually writes: `perf["editor"]` is the
    credit DICT built at web/deck.py:1468, not a string. A gate that only accepts `str` reports
    None for a fully-credited post — it fails safe, but the credit can never surface and the
    blank looks like the expected FB coverage gap. Pinned here against the real shape."""
    for tag, perf in FIXTURES.items():
        assert fb.fb_editor_credit(perf) is None, f"fixture {tag} must report NO credit"
    for placeholder in (None, "", "   ", 0, [], {}, {"display_name": None},
                        {"display_name": "  "}, {"credit_label": "Confirmed assignment"}):
        assert fb.fb_editor_credit({"editor": placeholder}) is None, \
            f"{placeholder!r} must read as absent, not render as a placeholder"
    # the real payload shape (web/deck.py:1468) — a credited post MUST surface its name
    real = {"person_id": 42, "display_name": "Ana Ruiz", "credit_via": "assignee",
            "credit_method": "clickup", "credit_label": "Confirmed assignment",
            "credit_is_weaker": False}
    assert fb.fb_editor_credit({"editor": real}) == "Ana Ruiz", \
        "a real credit dict must surface its display_name — see web/deck.py:1478"
    assert fb.fb_editor_credit({"editor": "  Ana  "}) == "Ana", "a flattened string still works"
    print("  ok: real credit DICT surfaces display_name; 0/32 reads absent; "
          "blank/whitespace/partial dicts never become a placeholder")


def test_receipt_is_guarded_before_the_shared_renderer():
    """render_card does `receipt.strip()`, so a non-string receipt raises on the render path.
    Guarded in this module rather than in the shared renderer, which Instagram also uses."""
    base = dict(FIXTURES["A"])
    assert _is_png(fb.fb_overview_card(dict(base, receipt="Trial · 7/16 ET · 6 trials")))
    for bad in (123, [], {}, object(), b"bytes"):
        assert _is_png(fb.fb_overview_card(dict(base, receipt=bad))), \
            f"receipt={bad!r} must not break the card"
    # a receipt of pure whitespace is absence, not an empty line
    assert fb._receipt_text({"receipt": "   "}) is None
    assert fb._receipt_text({"receipt": " Normal cadence "}) == "Normal cadence"
    print("  ok: non-string receipts never reach render_card; whitespace reads as absent")


def test_slot_map_is_our_own_and_resolver_deletes_empty_slots():
    from web.deck_images import PERFORMER_PANELS  # noqa: PLC0415
    assert fb.FB_PERFORMER_PANELS is not PERFORMER_PANELS, \
        "the FB slot map must be our own object, not the IG one"
    assert len(fb.FB_PERFORMER_PANELS) == 6
    # DRIFT TRIPWIRE — delete this assertion the day Facebook gets its own template.
    # Today both decks render into the SAME master, so a slot id is a property of the template,
    # not of a deck: if the template is regenerated and deck_images.PERFORMER_PANELS is updated,
    # our copy would silently keep stale ids pointing at slots that no longer exist. Nothing else
    # in the repo would notice (test_deck_images derives from PERFORMER_PANELS rather than
    # pinning literals). This makes the divergence a deliberate act with a test to delete.
    assert fb.FB_PERFORMER_PANELS == PERFORMER_PANELS, (
        "the FB slot map has drifted from deck_images.PERFORMER_PANELS while both decks still "
        "share one master template — either re-sync it, or delete this assertion because "
        "Facebook now has its own template")

    deck = {"performers": {"video": {"top": [FIXTURES["A"], FIXTURES["B"]],
                                     "bottom": [{"impressions": 0, "reach": 0,
                                                 "likes": 0, "shares": 0}]},
                           "static": {"top": [FIXTURES["C"], FIXTURES["D"]], "bottom": []}}}
    out = fb.fb_resolve_stat_cards(deck)
    # 4 real performers x 2 cards; the all-zero bottom reel and the empty bucket yield nothing.
    assert len(out) == 8, f"expected 8 slots, got {len(out)}: {sorted(out)}"
    assert all(_is_png(v) for v in out.values())
    for _k, _b, _i, _p, eng, over in fb.FB_PERFORMER_PANELS[5:]:   # video/bottom/0 — all zeros
        assert eng not in out and over not in out, "an all-zero performer must yield NO slots"
    print("  ok: own slot map; 4 performers -> 8 slots; all-zero performer's slots deleted")


def main() -> int:
    tests = [test_structurally_absent_metric_never_renders_as_zero,
             test_present_maps_every_absence_shape_to_none_and_never_raises,
             test_render_card_shared_behaviour_is_untouched,
             test_views_reads_impressions_never_the_views_column,
             test_comments_interactions_and_saves_are_never_emitted,
             test_each_format_empty_state_is_absence_not_zero,
             test_editor_credit_blank_means_absent,
             test_receipt_is_guarded_before_the_shared_renderer,
             test_slot_map_is_our_own_and_resolver_deletes_empty_slots]
    failed = 0
    for t in tests:
        print(f"\n{t.__name__}:")
        try:
            t()
        except AssertionError as exc:
            failed += 1
            print(f"  FAIL: {exc}")
        except Exception as exc:  # noqa: BLE001
            failed += 1
            print(f"  ERROR: {type(exc).__name__}: {exc}")
    print("\n" + "=" * 52)
    print("ALL PASSED" if not failed else f"{failed} TEST(S) FAILED")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())

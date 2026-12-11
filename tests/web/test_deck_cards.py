"""Tests for web/deck_cards.py — the reconstructed Sprout-style stat cards (refinement C).

No network, no pytest. Run:
    ./.venv/bin/python tests/web/test_deck_cards.py

Honesty is the load-bearing property: a metric is rendered ONLY when Pulse carries it. Saves is
ingested (lifetime.saves) and rides the engagement card per-line — omitted on pre-ingest snapshots
or save-less networks; Profile activity and Top-sources bars are never drawn; YouTube (no reach)
drops the Viewers line; a metric Sprout didn't capture (None) is omitted, not shown as 0.
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

from web import deck_cards as dc  # noqa: E402

PNG_MAGIC = b"\x89PNG\r\n\x1a\n"


def _is_png(b):
    return isinstance(b, bytes) and b[:8] == PNG_MAGIC


def test_engagement_card_and_per_line_degrade():
    full = dc.engagement_card({"likes": 2151, "comments": 23, "shares": 302})
    assert _is_png(full), "full engagement card -> a valid PNG"
    # IG often lacks likes -> the card still renders with comments + shares (per-line degrade)
    assert _is_png(dc.engagement_card({"likes": None, "comments": 23, "shares": 302}))
    # genuine 0 is shown (real data), only None is omitted
    assert _is_png(dc.engagement_card({"likes": 0, "comments": 0, "shares": 0}))
    # nothing captured -> NO card (slot is deleted by the injector)
    assert dc.engagement_card({"likes": None, "comments": None, "shares": None}) is None
    assert dc.engagement_card({}) is None
    print("  ok: engagement card renders; per-line degrade omits None (keeps real 0); empty -> None")


def test_overview_card_drops_reach_for_youtube():
    full = dc.overview_card({"views": 1000, "interactions": 50, "reach": 900})
    yt = dc.overview_card({"views": 1200000, "interactions": 34000, "reach": 0})
    assert _is_png(full) and _is_png(yt), "overview renders with and without reach"
    # Pin the actual rows (not just "a PNG rendered"): YouTube (reach<=0) draws NO Viewers line; a
    # real reach draws one. Catches a `> 0` -> `>= 0` regression that would fabricate a "Viewers 0".
    assert "reach" not in [r[0] for r in dc._overview_rows({"views": 1, "interactions": 2, "reach": 0})]
    assert "reach" in [r[0] for r in dc._overview_rows({"views": 1, "interactions": 2, "reach": 900})]
    print("  ok: overview card drops the Viewers line when reach<=0 (YouTube); kept when reach>0")


def test_overview_per_line_honesty_none_vs_zero():
    # Views/Interactions are None-able: a not-captured metric (e.g. a LinkedIn performer with NULL
    # views) is OMITTED, never shown as a fabricated 0 — symmetric with the engagement row.
    assert _is_png(dc.overview_card({"views": None, "interactions": 5, "reach": 0})), "None views omitted, card still renders"
    assert dc.overview_card({"views": None, "interactions": None, "reach": 0}) is None, "all-None overview -> no card (slot deleted)"
    assert _is_png(dc.overview_card({"views": None, "interactions": 0, "reach": 0})), "a genuine 0 still shows"
    print("  ok: overview omits None metrics (no fabricated 0); a real 0 is shown; all-None -> no card")


def test_saves_per_line_and_unstored_fields_never_render():
    """Saves is now INGESTED (lifetime.saves) and rides the engagement card per-line, same honesty
    contract as the rest: shown when captured, omitted (never fabricated) when None — so pre-ingest
    snapshots and save-less networks render the old 3-up card. Profile activity / Top-sources are
    still never stored and never referenced."""
    rows = dc._engagement_rows({"likes": 5, "comments": 5, "shares": 5, "saves": 999})
    assert ("saves", 999, "Saves") in rows, rows
    assert _is_png(dc.engagement_card({"likes": 5, "comments": 5, "shares": 5, "saves": 999}))
    # pre-ingest snapshot (saves None / absent) -> the Saves line is omitted, card still renders
    assert [r[0] for r in dc._engagement_rows({"likes": 5, "comments": 5, "shares": 5})
            if r[1] is not None] == ["likes", "comments", "shares"]
    assert _is_png(dc.engagement_card({"likes": 5, "comments": 5, "shares": 5, "saves": None}))
    # saves alone is still an engagement signal; all-None still yields no card
    assert _is_png(dc.engagement_card({"likes": None, "comments": None, "shares": None, "saves": 7}))
    assert dc.engagement_card({"likes": None, "comments": None, "shares": None, "saves": None}) is None
    # the genuinely-unstored Sprout UI blocks remain unreferenced (never fabricated)
    import inspect  # noqa: PLC0415
    src = inspect.getsource(dc)
    assert "profile_activity" not in src and "top_sources" not in src, \
        "the card module must never reference unstored Sprout fields"
    print("  ok: Saves renders per-line when captured, omitted when None; unstored blocks never referenced")


def test_resolve_stat_cards_maps_slots():
    from web.deck_images import PERFORMER_PANELS  # noqa: PLC0415
    eng0 = next(p[4] for p in PERFORMER_PANELS if p[:3] == ("static", "top", 0))
    over0 = next(p[5] for p in PERFORMER_PANELS if p[:3] == ("static", "top", 0))
    deck = {"performers": {
        "static": {"top": [{"likes": 10, "comments": 2, "shares": 1, "views": 100, "interactions": 13, "reach": 80}],
                   "bottom": []},
        "video": {"top": [], "bottom": []}}}
    cards = dc.resolve_stat_cards(deck)
    assert eng0 in cards and over0 in cards, cards.keys()
    assert all(_is_png(v) for v in cards.values())
    # a performer with zero engagement metrics yields no engagement card (slot absent -> deleted)
    deck2 = {"performers": {"static": {"top": [{"likes": None, "comments": None, "shares": None,
                                                "views": 0, "interactions": 0, "reach": 0}], "bottom": []},
                            "video": {"top": [], "bottom": []}}}
    cards2 = dc.resolve_stat_cards(deck2)
    assert eng0 not in cards2, "no engagement metrics -> no engagement card"
    assert over0 in cards2, "views+interactions still produce an overview card"
    print("  ok: resolve_stat_cards maps eng/overview slots; metric-less performers yield no card")


def main() -> int:
    tests = [test_engagement_card_and_per_line_degrade,
             test_overview_card_drops_reach_for_youtube,
             test_overview_per_line_honesty_none_vs_zero,
             test_saves_per_line_and_unstored_fields_never_render,
             test_resolve_stat_cards_maps_slots]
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

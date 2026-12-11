"""Tests for web/deck_bottom_pair — the SECOND bottom-performer card (IG threshold only).

No pytest, no network. A FakeSession records every Slides/Drive call so the injector's
exact request stream is asserted. Run directly:
    ./.venv/bin/python tests/web/test_deck_bottom_pair.py
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

from web import deck_bottom_pair as bp  # noqa: E402
from web import deck_generate as g  # noqa: E402


def perf(post_id: str, reach: int, views: int, native: str | None = None) -> dict:
    return {"post_id": post_id, "platform": "instagram", "handle": "FounderHQ",
            "post_format": "INSTAGRAM_REEL", "is_video": True, "metric": "views",
            "value": views, "views": views, "views_are_impressions": False,
            "impressions": views, "reach": reach, "interactions": 1000,
            "likes": 10, "comments": 2, "shares": 3, "saves": 4,
            "display_title": "t", "permalink": None, "published_at": "2026-06-16T10:00:00+00:00",
            "native_post_id": native, "thumbnail": None, "editor": None}


def deck_with(static_bottom: list, video_bottom: list, threshold: bool = True) -> dict:
    def grp(bottom):
        d = {"top": [], "bottom": bottom, "n": len(bottom), "bottom_below_floor": 0}
        if threshold:
            d["bottom_threshold"] = {"below_reach": 1_000_000, "below": len(bottom),
                                     "overlap_excluded": 0, "shown": len(bottom),
                                     "truncated": 0}
        return d
    return {"performers": {"static": grp(static_bottom), "video": grp(video_bottom)}}


class FakeResp:
    def __init__(self, payload):
        self.status_code = 200
        self._payload = payload
        self.text = json.dumps(payload)

    def json(self):
        return self._payload


# Template-shaped decomposition (base 23550x51200 EMU images, 3Mx3M text boxes) for the
# video kind's sources — what presentations.get returns pre-replaceImage.
TEMPLATE_GEOM = {
    "g4098ae9ce22_0_192": {"w": 3_000_000, "h": 3_000_000, "sx": 0.9634, "sy": 0.1358},
    "g4098ae9ce22_0_194": {"w": 23_550, "h": 51_200, "sx": 93.2642, "sy": 71.7422},
    "g4098ae9ce22_0_195": {"w": 23_550, "h": 51_200, "sx": 95.656, "sy": 33.2925},
    "g4098ae9ce22_0_196": {"w": 23_550, "h": 51_200, "sx": 95.656, "sy": 36.4964},
}


class FakeSession:
    """Records posts; answers uploads with sequential file ids, the geometry read with a
    template-shaped decomposition, and everything else 200."""

    def __init__(self, geometry=None):
        self.batches: list[list[dict]] = []
        self.uploads = 0
        self.deleted_files: list[str] = []
        self.geometry = geometry if geometry is not None else TEMPLATE_GEOM

    def post(self, url, **kw):
        if "upload/drive" in url:
            self.uploads += 1
            return FakeResp({"id": f"tmpfile{self.uploads}"})
        if ":batchUpdate" in url:
            self.batches.append((kw.get("json") or {}).get("requests") or [])
            return FakeResp({"replies": []})
        return FakeResp({})   # permissions etc.

    def get(self, url, **kw):
        els = [{"objectId": oid,
                "size": {"width": {"magnitude": g["w"]}, "height": {"magnitude": g["h"]}},
                "transform": {"scaleX": g["sx"], "scaleY": g["sy"]}}
               for oid, g in self.geometry.items()]
        return FakeResp({"slides": [{"pageElements": els}]})

    def delete(self, url, **kw):
        self.deleted_files.append(url)
        return FakeResp({})


# --------------------------------------------------------------------------- #
def test_active_kinds_gating():
    """Second card ONLY on bottom-threshold payloads with >= 2 bottoms. A position-mode
    (YouTube/LinkedIn) payload with plenty of bottoms never activates — the
    non-interference pin at the module gate."""
    two = [perf("A", 100, 200), perf("B", 150, 300)]
    assert bp.active_kinds(deck_with(two, two)) == ["static", "video"]
    assert bp.active_kinds(deck_with(two, [perf("A", 100, 200)])) == ["static"]
    assert bp.active_kinds(deck_with([perf("A", 100, 200)], [])) == []
    assert bp.active_kinds(deck_with(two, two, threshold=False)) == [], \
        "position-mode payloads (no bottom_threshold) must NEVER get a second card"
    print("  ok: gate = threshold platforms with >= 2 bottoms; position mode never activates")


def test_one_bottom_means_no_ops_at_all():
    """H4: with exactly ONE bottom the second card is ABSENT — no duplicate, no move, no
    placeholder, not a single Slides/Drive call. The slide stays byte-identical to the
    single-card render. (Mutation target: activating on len>=1 fails here.)"""
    d = deck_with([perf("A", 100, 200)], [perf("B", 150, 300)])
    out = bp.inject_second_bottom(None, "pid", d, fetcher=None)   # session=None: any call would raise
    assert out["active"] == [] and not out["cards"] and not out["lines"], out
    print("  ok: exactly-one bottom -> zero requests issued (session never touched)")


def test_second_line_text_is_bottom_index_1():
    """Ordering pin (H3): card 1 keeps bottom[0] (the weakest — existing bot1 tokens);
    card 2 carries bottom[1], the SECOND-weakest, in the compact line voice."""
    d = deck_with([perf("S1", 222_601, 715_533), perf("S2", 252_855, 631_857)],
                  [perf("V1", 371_352, 505_201), perf("V2", 393_209, 579_256)])
    assert bp.second_line_text(d, "static") == "Reached 252K · 631K impressions"
    assert bp.second_line_text(d, "video") == "Reached 393K · 579K views"
    print("  ok: card 2 line = bottom[1] (weakest-first left to right), compact voice")


def test_geometry_computes_scale_from_current_decomposition():
    """The layout targets are RECTS; the scale is computed against each element's
    CURRENT base size — the load-bearing property, because replaceImage re-normalizes
    the decomposition (the first W31 build shipped ~26pt stat cards by assuming the
    template's transforms). Same target rect, template base OR replaced base, must
    render to the same rect."""
    def rendered(tf, base_w, base_h):
        t = tf["transform"]
        return (round(t["translateX"] / 12700, 1), round(t["translateY"] / 12700, 1),
                round(base_w * t["scaleX"] / 12700, 1), round(base_h * t["scaleY"] / 12700, 1))

    # template-shaped base (23550x51200)
    geom_t = {"g4098ae9ce22_0_194": {"w": 23_550, "h": 51_200, "sx": 93.0, "sy": 71.0}}
    reqs, _ = bp.geometry_requests("video", geom_t)
    tfs = {r["updatePageElementTransform"]["objectId"]: r["updatePageElementTransform"]
           for r in reqs if "updatePageElementTransform" in r}
    assert rendered(tfs["g4098ae9ce22_0_194"], 23_550, 51_200) == (23.0, 118.6, 165.5, 271.7)
    assert rendered(tfs["vd2_bot2_video_post"], 23_550, 51_200) == (367.2, 116.4, 169.4, 276.1)
    # post-replaceImage base (re-normalized, wildly different) -> SAME rendered rect
    geom_r = {"g4098ae9ce22_0_194": {"w": 19_052, "h": 11_434, "sx": 121.9, "sy": 297.4}}
    reqs, _ = bp.geometry_requests("video", geom_r)
    tfs = {r["updatePageElementTransform"]["objectId"]: r["updatePageElementTransform"]
           for r in reqs if "updatePageElementTransform" in r}
    assert rendered(tfs["g4098ae9ce22_0_194"], 19_052, 11_434) == (23.0, 118.6, 165.5, 271.7)
    assert rendered(tfs["vd2_bot2_video_post"], 19_052, 11_434) == (367.2, 116.4, 169.4, 276.1)
    print("  ok: scale computed from CURRENT base — replaced slots land the same target rect")


def test_geometry_moves_lines_position_only_and_skips_dead():
    """Text lines keep their template scale (position-only move — scaling a text box's
    transform would change the box, and the text must keep the template's own size);
    a dead/absent source is skipped whole (no dup, no move) so the batch can't reject."""
    reqs, live = bp.geometry_requests("video", TEMPLATE_GEOM)
    kinds = [next(iter(r)) for r in reqs]
    assert kinds.count("duplicateObject") == 4 and kinds.count("updatePageElementTransform") == 8
    tfs = {r["updatePageElementTransform"]["objectId"]: r["updatePageElementTransform"]["transform"]
           for r in reqs if "updatePageElementTransform" in r}
    assert tfs["g4098ae9ce22_0_192"]["scaleX"] == 0.9634, "line scale must be PRESERVED"
    assert tfs["vd2_bot2_video_line"]["scaleX"] == 0.9634
    assert tfs["vd2_bot2_video_line"]["translateX"] == int(382.7 * 12700)
    # dead post source -> its dup + both transforms gone; absent-from-geometry same
    reqs2, live2 = bp.geometry_requests("video", TEMPLATE_GEOM,
                                        dead_sources={"g4098ae9ce22_0_194"})
    assert "vd2_bot2_video_post" not in live2 and len(reqs2) == len(reqs) - 3
    geom_missing = {k: v for k, v in TEMPLATE_GEOM.items() if k != "g4098ae9ce22_0_195"}
    reqs3, live3 = bp.geometry_requests("video", geom_missing)
    assert "vd2_bot2_video_eng" not in live3, "absent-from-copy source must be skipped"
    print("  ok: lines move position-only; dead + absent sources skipped whole")


def test_inject_batch_replaces_cards_and_deletes_unresolved_post_dup():
    """The per-kind batch must: duplicate + move, replaceImage the two stat-card dups,
    DELETE the post dup when card 2's post image is unresolved (it holds a copy of card
    1's real image — leaving it would show the WRONG post), and write card 2's line via
    deleteText+insertText. Temp Drive files always cleaned."""
    d = deck_with([], [perf("V1", 371_352, 505_201), perf("V2", 393_209, 579_256)])
    s = FakeSession()
    out = bp.inject_second_bottom(s, "pid", d, fetcher=None)   # no fetcher -> post unresolved
    assert out["active"] == ["video"], out
    assert len(s.batches) == 1, f"one atomic batch per kind: {len(s.batches)}"
    reqs = s.batches[0]
    kinds = [next(iter(r)) for r in reqs]
    assert kinds.count("duplicateObject") == 4 and kinds.count("updatePageElementTransform") == 8
    repl = {r["replaceImage"]["imageObjectId"] for r in reqs if "replaceImage" in r}
    assert repl == {"vd2_bot2_video_eng", "vd2_bot2_video_over"}, repl
    dels = {r["deleteObject"]["objectId"] for r in reqs if "deleteObject" in r}
    assert dels == {"vd2_bot2_video_post"}, \
        f"unresolved post dup must be DELETED, never left showing card 1's image: {dels}"
    ins = [r["insertText"] for r in reqs if "insertText" in r]
    assert len(ins) == 1 and ins[0]["objectId"] == "vd2_bot2_video_line"
    assert ins[0]["text"] == "Reached 393K · 579K views", ins[0]
    assert out["cards"] == ["vd2_bot2_video_eng", "vd2_bot2_video_over"]
    assert out["deleted"] == ["vd2_bot2_video_post"] and out["lines"] == ["vd2_bot2_video_line"]
    assert s.uploads == 2 and len(s.deleted_files) == 2, "both temp files cleaned in finally"
    print("  ok: one batch = dup + move + card replaces + post-dup delete + line text; temps cleaned")


def test_line_dup_has_fit_width_registered():
    """Card 2's line ids must be in BOX_USABLE_PT so a long line fit-sizes instead of
    overflowing its box (the same guarantee every other overridden box has)."""
    # SOURCE-box widths (the dup keeps its source's box; position-only move) — using the
    # top slides' reach-2 widths here made the two lines fit-size to DIFFERENT font
    # sizes side by side (15pt vs 16pt, measured on the first W31 build).
    assert g.BOX_USABLE_PT.get("vd2_bot2_static_line") == g.BOX_USABLE_PT["g4098ae9ce22_0_164"]
    assert g.BOX_USABLE_PT.get("vd2_bot2_video_line") == g.BOX_USABLE_PT["g4098ae9ce22_0_192"]
    print("  ok: dup line ids registered for fit-sizing")


def main() -> int:
    tests = [
        test_active_kinds_gating,
        test_one_bottom_means_no_ops_at_all,
        test_second_line_text_is_bottom_index_1,
        test_geometry_computes_scale_from_current_decomposition,
        test_geometry_moves_lines_position_only_and_skips_dead,
        test_inject_batch_replaces_cards_and_deletes_unresolved_post_dup,
        test_line_dup_has_fit_width_registered,
    ]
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

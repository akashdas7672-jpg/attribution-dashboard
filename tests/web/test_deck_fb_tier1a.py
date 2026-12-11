"""Tier 1a — the 10 computable-identity FB deck slots (web/deck_fb_tier1a.py).

Offline, no network, no pytest. Run:
    ./.venv/bin/python tests/web/test_deck_fb_tier1a.py

Pins, in order of importance:
 1. SELECTION is deterministic and exactly the documented rules (C2) — including
    tie-breaks, the long-tail pick, and bottoms never reusing any top.
 2. The DISPLAY CONVENTION is house truncation (C3) — 1,257,495 renders 1.2M, and the
    chart axis uses the SAME formatter as the cards.
 3. ABSENCE (C6): saves is never a row; no Interactions total; no watch time; a chart
    with <2 valid points does not render; a NULL value reaching the chart RAISES; an
    absent slot issues NO Slides request at all (placeholder stays, nothing deleted).
 4. The source-declaration line (C4) is expected by the render verifier, by address.
Each of the C8 mutations (fabricated saves-zero, interpolated point, rendered total,
watch-time value) must flip at least one NAMED test here.
"""
from __future__ import annotations

import os
import sqlite3
import sys
import tempfile
from io import BytesIO
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

os.environ.setdefault("ATTRIBUTION_DB_PATH",
                      os.path.join(tempfile.mkdtemp(), "test-fb-tier1a.db"))

from db.db import register_week_day  # noqa: E402
from web import deck_cards  # noqa: E402
from web import deck_facebook_render as fbr  # noqa: E402
from web import deck_fb_tier1a as t1a  # noqa: E402


def _conn() -> sqlite3.Connection:
    c = sqlite3.connect(":memory:")
    c.execute("""CREATE TABLE posts (post_id TEXT PRIMARY KEY, platform TEXT, handle TEXT,
                 content_category TEXT, published_at TEXT, permalink TEXT,
                 native_post_id TEXT)""")
    c.execute("""CREATE TABLE post_metrics (post_id TEXT, captured_at TEXT,
                 source_system TEXT DEFAULT 'sprout',
                 impressions INTEGER, views INTEGER, reach INTEGER,
                 likes INTEGER, shares INTEGER, comments INTEGER)""")
    register_week_day(c)
    return c


def _post(c, pid, cat, pub, handle="Founder Prime"):
    c.execute("INSERT INTO posts VALUES (?,?,?,?,?,?,?)",
              (pid, "facebook", handle, cat, pub, f"https://fb/{pid}", f"native_{pid}"))


def _cap(c, pid, captured, impr, reach=None, likes=10, shares=5, comments=3,
         source="sprout"):
    c.execute("INSERT INTO post_metrics (post_id, captured_at, source_system, impressions,"
              " views, reach, likes, shares, comments) VALUES (?,?,?,?,?,?,?,?,?)",
              (pid, captured, source, impr, None,
               reach if reach is not None else (impr // 2 if impr is not None else None),
               likes, shares, comments))


# W30 = 2026-07-19 .. 2026-07-25
def _full_week(c):
    """3 reels (r1>r2>r3), 1 BSU, 4 texts (t1>t2>t3>t4), 1 low reel, and a long-tail
    crosser (REELS NS=1M): published Jul 10, before-max 900K, during-max 1.2M."""
    _post(c, "r1", "VIDEO", "2026-07-20T12:00:00+00:00")
    _cap(c, "r1", "2026-07-21T00:00:00+00:00", 900)
    _post(c, "r2", "VIDEO", "2026-07-20T13:00:00+00:00")
    _cap(c, "r2", "2026-07-21T00:00:00+00:00", 700)
    _post(c, "r3", "VIDEO", "2026-07-20T14:00:00+00:00")
    _cap(c, "r3", "2026-07-21T00:00:00+00:00", 100)
    _post(c, "b1", "PHOTO", "2026-07-21T12:00:00+00:00")
    _cap(c, "b1", "2026-07-22T00:00:00+00:00", 800)
    for pid, impr in (("t1", 600), ("t2", 400), ("t3", 300), ("t4", 50)):
        _post(c, pid, "TEXT", "2026-07-22T12:00:00+00:00")
        _cap(c, pid, "2026-07-23T00:00:00+00:00", impr)
    _post(c, "lt", "VIDEO", "2026-07-10T12:00:00+00:00")
    _cap(c, "lt", "2026-07-15T00:00:00+00:00", 900_000)     # before the week: under NS
    _cap(c, "lt", "2026-07-22T00:00:00+00:00", 1_200_000)   # during: crossed 1M
    return c


def test_selection_pinned(fails):
    sel = t1a.select_tier1a(_full_week(_conn()), "2026-W30")
    got = {k: (v["pid"] if v else None) for k, v in sel.items()}
    want = {"video_top0": "r1", "text_top0": "t1", "text_top1": "t2", "text_top2": "t3",
            "long_tail": "lt", "static_bottom0": "t4", "static_bottom1": None,
            "video_bottom0": "r3"}
    if got != want:
        fails.append(f"selection drifted: {got} != {want}")
    # b1 (the BSU top) and t1..t3 (text tops) may never be bottoms even though b1 is
    # not a Tier-1a slot itself; t4 is the only unpicked static -> bottom0, no bottom1.


def test_tie_break_is_post_id_asc(fails):
    c = _conn()
    for pid in ("za", "ab"):
        _post(c, pid, "VIDEO", "2026-07-20T12:00:00+00:00")
        _cap(c, pid, "2026-07-21T00:00:00+00:00", 500)
    sel = t1a.select_tier1a(c, "2026-W30")
    if sel["video_top0"]["pid"] != "ab":
        fails.append(f"equal impressions must tie-break post_id ASC, got "
                     f"{sel['video_top0']['pid']}")


def test_long_tail_pick_rules(fails):
    c = _conn()
    # two crossers: higher during_i wins regardless of insert order
    for pid, during in (("ltA", 1_100_000), ("ltB", 1_300_000)):
        _post(c, pid, "VIDEO", "2026-07-08T12:00:00+00:00")
        _cap(c, pid, "2026-07-15T00:00:00+00:00", 950_000)
        _cap(c, pid, "2026-07-22T00:00:00+00:00", during)
    # NOT a crosser: already over NS before the week
    _post(c, "old", "VIDEO", "2026-07-05T12:00:00+00:00")
    _cap(c, "old", "2026-07-15T00:00:00+00:00", 1_500_000)
    _cap(c, "old", "2026-07-22T00:00:00+00:00", 1_600_000)
    sel = t1a.select_tier1a(c, "2026-W30")
    if not sel["long_tail"] or sel["long_tail"]["pid"] != "ltB":
        fails.append(f"long-tail must pick highest during-impressions crosser, got "
                     f"{sel['long_tail']}")


def test_payload_slot_pairs_and_no_other_sharing(fails):
    d = t1a.build_tier1a_payload(_full_week(_conn()), "2026-W30")
    slots = d["slots"]
    by_oid = {oid: s.get("post_id") for oid, s in slots.items() if "post_id" in s}
    for a, b in t1a.SHARED_POST_PAIRS:
        if by_oid.get(a) != by_oid.get(b):
            fails.append(f"designed pair {a}/{b} must share a post")
    pair_oids = {o for pair in t1a.SHARED_POST_PAIRS for o in pair}
    rest = [pid for oid, pid in by_oid.items() if oid not in pair_oids]
    if len(rest) != len(set(rest)):
        fails.append(f"non-pair slots silently share a post: {sorted(by_oid.items())}")


def test_absent_slots_carry_reasons(fails):
    d = t1a.build_tier1a_payload(_conn(), "2026-W30")     # empty cohort
    for oid, s in d["slots"].items():
        if "absent" not in s or not s["absent"]:
            fails.append(f"empty week: slot {oid} must be absent with a reason")
        if "post_id" in s or "metrics" in s:
            fails.append(f"absent slot {oid} must carry no data keys")
    if d["long_tail_date_label"] is not None:
        fails.append("no crossing -> long_tail_date_label must be None")


def test_display_convention_truncation(fails):
    if deck_cards._fmt(1_257_495) != "1.2M":
        fails.append(f"house format must TRUNCATE: {deck_cards._fmt(1_257_495)!r}")
    if t1a._fmt is not deck_cards._fmt:
        fails.append("tier1a must use deck_cards._fmt — one formatter, one convention")


def test_no_saves_no_total_no_watchtime(fails):
    m = {"impressions": 100, "reach": 50, "likes": 10, "comments": 5, "shares": 2,
         "saves": 999, "watch_time": 12345, "engagements": 117}
    ov = t1a.overview_metrics(m)
    ix = t1a.interactions_metrics(m)
    if [label for _g, _v, label in ov] != ["Views", "Viewers"]:
        fails.append(f"overview rows drifted: {ov}")
    if [label for _g, _v, label in ix] != ["Likes", "Comments", "Shares"]:
        fails.append(f"interactions rows must be exactly Likes/Comments/Shares: {ix}")
    labels = {label.lower() for _g, _v, label in ov + ix}
    for banned in ("saves", "watch time", "interactions", "engagements", "total"):
        if banned in labels:
            fails.append(f"banned row {banned!r} rendered")
    vals = [v for _g, v, _l in ov + ix]
    if 999 in vals or 12345 in vals or 117 in vals:
        fails.append("a banned metric's VALUE leaked into a row")


def test_wrong_type_metric_raises(fails):
    for bad in ("1234", 12.5, True):
        try:
            t1a.overview_metrics({"impressions": bad, "reach": 1})
            fails.append(f"overview must raise on {type(bad).__name__} metric")
        except TypeError:
            pass
        try:
            t1a.interactions_metrics({"likes": bad, "comments": 1, "shares": 1})
            fails.append(f"interactions must raise on {type(bad).__name__} metric")
        except TypeError:
            pass


def test_missing_metric_omitted_never_zero(fails):
    m = {"impressions": 100, "reach": None, "likes": None, "comments": 5, "shares": None}
    ov = t1a.overview_metrics(m)
    ix = t1a.interactions_metrics(m)
    if len(ov) != 1 or ov[0][2] != "Views":
        fails.append(f"None reach must be omitted: {ov}")
    if len(ix) != 1 or ix[0][2] != "Comments":
        fails.append(f"None likes/shares must be omitted, columns close up: {ix}")
    if any(v == 0 for _g, v, _l in ov + ix):
        fails.append("a missing metric rendered as 0")


def test_chart_needs_two_points_and_null_raises(fails):
    m = {"impressions": 100, "reach": 50, "likes": 1, "comments": 1, "shares": 1}
    pub = "2026-07-20T12:00:00+00:00"
    one = [["2026-07-21T00:00:00+00:00", 40]]
    two = one + [["2026-07-22T00:00:00+00:00", 80]]
    from PIL import Image  # noqa: PLC0415
    h1 = Image.open(BytesIO(t1a.compose_slot("portrait_full", m, one, pub))).size[1]
    h2 = Image.open(BytesIO(t1a.compose_slot("portrait_full", m, two, pub))).size[1]
    if h2 <= h1:
        fails.append("2 valid points must add a trend panel; 1 point must not")
    if h1 != 2 * deck_cards.CARD_H or h2 != 3 * deck_cards.CARD_H:
        fails.append(f"portrait stack heights drifted: {h1}, {h2}")
    try:
        t1a.chart_points([["2026-07-21T00:00:00+00:00", None]], pub)
        fails.append("NULL series value must RAISE, never plot or interpolate")
    except ValueError:
        pass


def test_series7d_null_and_duplicate_rows_collapse(fails):
    c = _conn()
    _post(c, "p", "VIDEO", "2026-07-20T12:00:00+00:00")
    _cap(c, "p", "2026-07-21T00:00:00+00:00", 100)
    _cap(c, "p", "2026-07-22T00:00:00+00:00", None, source="air")   # NULL duplicate day
    _cap(c, "p", "2026-07-22T00:00:00+00:00", 200, source="sprout")
    _cap(c, "p", "2026-07-23T00:00:00+00:00", None, source="air")   # NULL-only day
    s = t1a._series7d(c, "p", "2026-07-20T12:00:00+00:00")
    if s != [["2026-07-21T00:00:00+00:00", 100], ["2026-07-22T00:00:00+00:00", 200]]:
        fails.append(f"series must exclude NULLs and collapse duplicate instants: {s}")


class _FakeResp:
    status_code = 200

    def __init__(self, body=None):
        self._body = body if body is not None else {"replies": []}

    def raise_for_status(self):
        pass

    def json(self):
        return self._body


class _FakeSession:
    """Captures batchUpdates; answers the geometry read with a 1.58-ratio box (the
    re-normalized placeholder shape the PR-#58 finding predicts on the template copy)."""

    def __init__(self):
        self.posts = []

    def post(self, url, **kw):
        self.posts.append((url, kw.get("json")))
        return _FakeResp()

    def get(self, url, **kw):
        els = [{"objectId": oid,
                "size": {"width": {"magnitude": 175.9 * 12700, "unit": "EMU"},
                         "height": {"magnitude": 111.1 * 12700, "unit": "EMU"}},
                "transform": {"scaleX": 1, "scaleY": 1}}
               for oid in t1a.TIER1A_SLOTS]
        return _FakeResp({"slides": [{"pageElements": els}]})

    def delete(self, url, **kw):
        return _FakeResp()


def test_apply_absent_keeps_placeholder_and_no_deletes(fails):
    sess = _FakeSession()
    import web.deck_images as di  # noqa: PLC0415
    orig = di._upload_many
    di._upload_many = lambda s, items: ({oid: f"https://u/{oid}" for oid, _d, _m in items},
                                        [], [])
    try:
        payload = {"asof": "2026-08-04", "tier1a": {"slots": {
            t1a._sel(64): {"slide": t1a._sel(59), "kind": "portrait_full",
                           "role": "text_top0", "post_id": "t1",
                           "published_at": "2026-07-22T12:00:00+00:00",
                           "metrics": {"impressions": 100, "reach": 50, "likes": 1,
                                       "comments": 2, "shares": 3},
                           "series": []},
            t1a._sel(140): {"slide": t1a._sel(135), "kind": "portrait_full",
                            "role": "static_bottom1", "absent": "fewer than 2"},
        }}}
        report = t1a.apply_tier1a(sess, "deckcopy123", payload)
    finally:
        di._upload_many = orig
    reqs = [r for _u, body in sess.posts if body for r in body.get("requests", [])]
    replaced = [r["replaceImage"]["imageObjectId"] for r in reqs if "replaceImage" in r]
    if replaced != [t1a._sel(64)]:
        fails.append(f"exactly the present slot must be replaced: {replaced}")
    if any("deleteObject" in r for r in reqs):
        fails.append("apply_tier1a must NEVER delete — absent slots keep placeholders")
    if t1a._sel(140) not in report["absent"]:
        fails.append("absent slot must be reported with its reason")
    if not any("createShape" in r for r in reqs):
        fails.append("the source-declaration line must be created (C4)")
    geo = [r["updatePageElementTransform"] for r in reqs
           if "updatePageElementTransform" in r]
    if len(geo) != 1 or geo[0]["objectId"] != t1a._sel(64):
        fails.append(f"the placed slot must get ONE absolute geometry restore: {geo}")
    if geo and geo[0]["applyMode"] != "ABSOLUTE":
        fails.append("geometry restore must be ABSOLUTE (never relative to template "
                     "transforms — PR #58)")


def test_geometry_map_covers_exactly_the_ten(fails):
    if set(t1a.TIER1A_GEOM) != set(t1a.TIER1A_SLOTS):
        fails.append("TIER1A_GEOM must cover exactly the Tier-1a slots")


def test_fit_box_math(fails):
    # portrait 760x1440 into the S07 box: fits height, centers horizontally
    x, y, w, h = t1a.fit_box(760, 1440, (12.0, 60.5, 275.8, 333.2))
    if abs(h - 333.2) > 0.01 or abs(w - 333.2 * 760 / 1440) > 0.1:
        fails.append(f"portrait fit wrong: {(x, y, w, h)}")
    if abs((x - 12.0) - (275.8 - w) / 2) > 0.1:
        fails.append("portrait fit must center horizontally")
    # wide strip into the strip box: fills the width
    x, y, w, h = t1a.fit_box(1520, 205, (0.0, 330.5, 273.7, 36.8))
    if abs(h - 36.8) > 0.2 and abs(w - 273.7) > 0.2:
        fails.append(f"strip fit must fill the slot: {(x, y, w, h)}")


def test_apply_refuses_foreign_slot(fails):
    try:
        t1a.apply_tier1a(_FakeSession(), "deckcopy123", {"tier1a": {"slots": {
            "g3f5e9052cd7_1_13": {"kind": "portrait_full", "absent": "x"}}}})
        fails.append("a non-Tier-1a slot in the payload must raise (S02 is HUMAN)")
    except ValueError:
        pass


def test_src_note_expected_by_render_verifier(fails):
    payload = {"asof": "2026-08-04", "tokens": {}, "tier1a": {"slots": {}}}
    exp = fbr._expected_render_inventory(payload)
    got = exp.get(t1a.SRC_NOTE_OID)
    want = (t1a.SRC_NOTE_SLIDE, t1a.src_note_text("2026-08-04"))
    if got != want:
        fails.append(f"verifier must expect the source line by address: {got} != {want}")
    if t1a.SRC_NOTE_OID in fbr._expected_render_inventory({"tokens": {}}):
        fails.append("no tier1a -> no source-line expectation")


def test_grain_label_fits_never_clips(fails):
    from PIL import Image, ImageDraw  # noqa: PLC0415
    d = ImageDraw.Draw(Image.new("RGB", (10, 10)))
    label = t1a._grain_label(7)
    for w in (760, 1520):
        size = deck_cards._fit_size(d, [label], 22, w - 88, min_size=12)
        f = deck_cards._font(size)
        if d.textlength(label, font=f) > w - 88:
            fails.append(f"grain label overflows at w={w}")


def _run():
    fails: list[str] = []
    tests = [(n, f) for n, f in sorted(globals().items())
             if n.startswith("test_") and callable(f)]
    for name, fn in tests:
        before = len(fails)
        fn(fails)
        print(f"  {'ok' if len(fails) == before else 'FAIL'}: {name}")
    if fails:
        print("\n".join(f"FAIL: {m}" for m in fails))
        sys.exit(1)
    print(f"all {len(tests)} tier1a tests passed")


if __name__ == "__main__":
    _run()

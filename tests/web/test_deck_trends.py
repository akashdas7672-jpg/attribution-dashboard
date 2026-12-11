"""Tests for the 10-Week Average slide (slide 9) — web/deck.compute_trends + web/deck_trends.

No network, no pytest. Run:
    ./.venv/bin/python tests/web/test_deck_trends.py

Covers:
  1. The rolling table = the 10 complete weeks BEFORE the selected week; the 10-week average; the
     This-Week-vs-average comparison with a CLEAN (Python) Difference — the manual #VALUE! can't recur.
  2. Followers degrade PER-LINE before the Sprout history starts (None in that week's row, excluded
     from the followers average — never a fabricated 0).
  3. A platform that doesn't report a metric omits that column (YouTube has no reach).
  4. A data-gap metric (current week posts present but the metric sums to 0 — the sparse FB reach)
     degrades to None: omitted from the average + shown as "—" Difference, never a -100% cliff.
  5. GET /api/deck/trends returns the structure; bad platform -> 400.
  6. The renderers produce valid PNG bytes and degrade honestly; inject_trends replaceImages both
     panels + sets the week range + cleans temp Drive files; a render miss leaves the sample.
"""
from __future__ import annotations

import io
import os
import sys
import tempfile
import threading
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

_TMP = tempfile.mkdtemp(prefix="deck_trends_test_")
# The fixtures live in June 2026; pin the deck's TODAY so the selector window and the
# default week are stable whenever the suite runs (web.deck.deck_today).
os.environ["PULSE_TODAY"] = "2026-06-24"
os.environ["ATTRIBUTION_DB_PATH"] = str(Path(_TMP) / "test.db")

from fastapi.testclient import TestClient  # noqa: E402

from db import db  # noqa: E402
from web import deck as deckmod  # noqa: E402
from web import api, deck, deck_trends as dt  # noqa: E402

client = TestClient(api.app)
CAP = "2026-06-29T00:00:00+00:00"
MAIN = "FounderHQ"
IG_PROFILE = deck.MAIN_PROFILE_BY_PLATFORM["instagram"]


def reset_db():
    path = Path(os.environ["ATTRIBUTION_DB_PATH"])
    for suffix in ("", "-wal", "-shm"):
        p = Path(str(path) + suffix)
        if p.exists():
            p.unlink()
    db.init_db()


def add_post(conn, post_id, platform, fmt, *, handle=MAIN, published=None):
    conn.execute(
        "INSERT INTO posts(post_id, platform, handle, handle_type, post_format, source, published_at) "
        "VALUES(?,?,?,?,?,?,?)",
        (post_id, platform, handle, "main", fmt, "sprout", published),
    )


def add_metric(conn, post_id, *, views=None, impressions=None, reach=None, engagements=None):
    conn.execute(
        "INSERT INTO post_metrics(post_id, captured_at, source_system, views, impressions, reach, "
        "engagements) VALUES(?,?,?,?,?,?,?)",
        (post_id, CAP, "sprout", views, impressions, reach, engagements),
    )


def add_profile_metric(conn, profile_id, day, followers):
    conn.execute(
        "INSERT INTO profile_metrics(profile_id, captured_at, source_system, platform, "
        "followers_count) VALUES(?,?,?,?,?)",
        (profile_id, day, "sprout", "instagram", followers),
    )


def add_profile_day(conn, day, *, impressions=None, engagements=None, profile_id=IG_PROFILE,
                    platform="instagram"):
    """One ACCOUNT-level daily activity row (the item-9 basis: weekly sums at read time)."""
    conn.execute(
        "INSERT INTO profile_metrics(profile_id, captured_at, source_system, platform, "
        "impressions, engagements) VALUES(?,?,?,?,?,?)",
        (profile_id, day, "sprout", platform, impressions, engagements),
    )


def add_weekly_insight(conn, week_start, week_end, *, reach=None, engaged=None,
                       profile_id=IG_PROFILE, platform="instagram"):
    """One Graph weekly-unique snapshot row (reach / accounts_engaged)."""
    conn.execute(
        "INSERT INTO profile_weekly_insights(profile_id, week_start, source_system, week_end, "
        "platform, reach, accounts_engaged) VALUES(?,?,?,?,?,?,?)",
        (profile_id, week_start, "meta_graph", week_end, platform, reach, engaged),
    )


def _midweek(week: str) -> str:
    start = date.fromisoformat(deck._week_bounds(week)[0])
    return (start + timedelta(days=2)).isoformat() + "T10:00:00+00:00"


def _week_end(week: str) -> str:
    """The week's END day (Saturday under the team's Sun–Sat convention)."""
    return deck._week_bounds(week)[1]


# Weeks W15..W25 (W25 = the selected week; W15..W24 = the previous-10 window).
WEEKS = [f"2026-W{n}" for n in range(15, 26)]


def seed_ig(followers_from="2026-W16"):
    """One IG static post per week W15..W25 (the posts count + available_metrics) PLUS the
    account-level basis rows the table reads since item 9: one daily activity row per week
    (impressions/engagements — summed at read time) and one Graph weekly-unique snapshot
    (reach + engaged). Constant prev weeks, higher current week, so averages/differences are
    exact. Followers snapshots from `followers_from` so the earlier week(s) degrade."""
    reset_db()
    conn = db.get_connection()
    for i, w in enumerate(WEEKS):
        cur = (w == "2026-W25")
        impr = 360_000 if cur else 300_000
        rch = 260_000 if cur else 200_000
        eng = 13_000 if cur else 10_000
        engd = 12_000 if cur else 8_000
        add_post(conn, f"P_{w}", "instagram", "INSTAGRAM_MEDIA", published=_midweek(w))
        add_metric(conn, f"P_{w}", impressions=impr, reach=rch, engagements=eng)
        add_profile_day(conn, _midweek(w)[:10], impressions=impr, engagements=eng)
        s, e = deck._week_bounds(w)
        add_weekly_insight(conn, s, e, reach=rch, engaged=engd)
        if w >= followers_from:
            add_profile_metric(conn, IG_PROFILE, _week_end(w), 11_100_000 if cur else 11_000_000)
    conn.commit()
    conn.close()


# --------------------------------------------------------------------------- #
def test_rolling_table_average_and_clean_difference():
    seed_ig()
    conn = db.get_connection()
    try:
        t = deck.compute_trends(conn, api, "instagram", "2026-W25", weeks=10)
    finally:
        conn.close()
    assert t["current_week"] == "2026-W25", t["current_week"]
    weeks = [r["week"] for r in t["rows"]]
    assert weeks == WEEKS[:-1], f"rows must be the 10 weeks BEFORE W25 (W15..W24): {weeks}"
    assert t["metric_keys"] == ["followers", "reach", "views", "engaged", "interactions", "posts"], t["metric_keys"]
    # averages over the previous 10 weeks (each prev week is constant)
    assert t["average"]["reach"] == 200_000 and t["average"]["views"] == 300_000, t["average"]
    assert t["average"]["interactions"] == 10_000 and t["average"]["posts"] == 1, t["average"]
    # This Week
    assert t["current"]["reach"] == 260_000 and t["current"]["views"] == 360_000, t["current"]
    # CLEAN difference (Python arithmetic — never #VALUE!)
    cmp = t["comparison"]
    assert cmp["reach"]["delta"] == 60_000 and cmp["reach"]["pct"] == 30.0, cmp["reach"]
    assert cmp["views"]["delta"] == 60_000 and cmp["views"]["pct"] == 20.0, cmp["views"]
    assert cmp["posts"]["delta"] == 0 and cmp["posts"]["pct"] == 0.0, cmp["posts"]
    assert t["average"]["engaged"] == 8_000 and cmp["engaged"]["pct"] == 50.0, cmp["engaged"]
    print("  ok: rolling table = prev-10 weeks (account basis); exact average + clean Difference")


def test_followers_degrade_before_history():
    seed_ig(followers_from="2026-W16")   # W15 has no snapshot -> degrade
    conn = db.get_connection()
    try:
        t = deck.compute_trends(conn, api, "instagram", "2026-W25", weeks=10)
    finally:
        conn.close()
    rows = {r["week"]: r for r in t["rows"]}
    assert rows["2026-W15"]["followers"] is None, "W15 (pre-history) followers must be None"
    assert rows["2026-W16"]["followers"] == 11_000_000, rows["2026-W16"]
    # the average is over the 9 weeks that DO carry a snapshot (W16..W24), never averaging in a 0
    assert t["average"]["followers"] == 11_000_000, t["average"]["followers"]
    assert t["comparison"]["followers"]["delta"] == 100_000, t["comparison"]["followers"]
    assert any("degrade per-line" in n for n in t["notes"]), t["notes"]
    print("  ok: followers degrade per-line (W15 None, excluded from the average)")


def test_omits_unreported_metric_column():
    # YouTube: views + interactions but NO reach -> the reach column is omitted (not zeroed).
    reset_db()
    conn = db.get_connection()
    for w in WEEKS:
        add_post(conn, f"Y_{w}", "youtube", "YOUTUBE_VIDEO", published=_midweek(w))
        add_metric(conn, f"Y_{w}", views=500_000, engagements=20_000)   # no reach, no followers
    conn.commit()
    try:
        t = deck.compute_trends(conn, api, "youtube", "2026-W25", weeks=10)
    finally:
        conn.close()
    assert "reach" not in t["metric_keys"], t["metric_keys"]
    assert "followers" not in t["metric_keys"], "no profile_metrics -> no followers column"
    assert t["metric_keys"] == ["views", "interactions", "posts"], t["metric_keys"]
    print("  ok: YouTube omits the reach + followers columns (omit, never zero)")


def test_data_gap_metric_degrades_not_minus_100():
    # FB reach gap: previous weeks carry reach, the current week has posts but reach sums to 0
    # (the A.I.R. gap) -> current reach is None -> Difference '—', never a fabricated -100%.
    reset_db()
    conn = db.get_connection()
    fb_pid = deck.MAIN_PROFILE_BY_PLATFORM["facebook"]
    for w in WEEKS:
        cur = (w == "2026-W25")
        add_post(conn, f"F_{w}", "facebook", "FACEBOOK_POST", published=_midweek(w))
        add_metric(conn, f"F_{w}", impressions=500_000,
                   reach=0 if cur else 200_000, engagements=10_000)
        add_profile_day(conn, _midweek(w)[:10], impressions=500_000, engagements=10_000,
                        profile_id=fb_pid, platform="facebook")
        if not cur:   # the CURRENT week has no Graph weekly snapshot -> reach is a data gap
            s, e = deck._week_bounds(w)
            add_weekly_insight(conn, s, e, reach=200_000,
                               profile_id=fb_pid, platform="facebook")
    conn.commit()
    try:
        t = deck.compute_trends(conn, api, "facebook", "2026-W25", weeks=10)
    finally:
        conn.close()
    assert "reach" in t["metric_keys"], "FB reports reach historically -> the column shows"
    assert t["current"]["reach"] is None, "no Graph weekly snapshot for the current week -> a data gap (None)"
    assert t["comparison"]["reach"]["delta"] is None, "no fabricated -100% Difference"
    assert any("Accounts Reached unavailable" in n for n in t["notes"]), t["notes"]
    # the previous-week reach average is unaffected (still real)
    assert t["average"]["reach"] == 200_000, t["average"]["reach"]
    print("  ok: FB current-week reach gap -> None (— Difference), never a -100% cliff")


def test_trends_endpoint_and_bad_platform():
    seed_ig()
    r = client.get("/api/deck/trends", params={"platform": "instagram", "week": "2026-W25"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["current_week"] == "2026-W25" and len(body["rows"]) == 10, body
    assert client.get("/api/deck/trends", params={"platform": "tiktok"}).status_code == 400
    print("  ok: GET /api/deck/trends returns the rolling structure; bad platform -> 400")


def test_rows_carry_wow_pct_honestly():
    """Each rolling row carries wow_pct (its WoW Δ% per performance metric) for the colored-Δ
    table treatment: 0.0 across the constant seed weeks, None wherever either side of the Δ is
    a data gap (the pre-history oldest row / pre-snapshot followers), and NO posts Δ (a plain
    count — the hand-built table carries no posts Δ row)."""
    seed_ig(followers_from="2026-W16")
    conn = db.get_connection()
    try:
        t = deck.compute_trends(conn, api, "instagram", "2026-W25", weeks=10)
    finally:
        conn.close()
    rows = {r["week"]: r for r in t["rows"]}
    # W15 is the oldest DISPLAYED row; its Δ anchor (W14) has no data -> every Δ None (neutral).
    assert all(v is None for v in rows["2026-W15"]["wow_pct"].values()), rows["2026-W15"]["wow_pct"]
    # constant weeks -> exact 0.0 deltas for the performance metrics.
    assert rows["2026-W17"]["wow_pct"]["reach"] == 0.0, rows["2026-W17"]["wow_pct"]
    assert rows["2026-W17"]["wow_pct"]["views"] == 0.0 and rows["2026-W17"]["wow_pct"]["interactions"] == 0.0
    # followers Δ: None while either side lacks a snapshot (W16's prior W15 has none), then 0.0.
    assert rows["2026-W16"]["wow_pct"]["followers"] is None, rows["2026-W16"]["wow_pct"]
    assert rows["2026-W17"]["wow_pct"]["followers"] == 0.0, rows["2026-W17"]["wow_pct"]
    assert rows["2026-W17"]["wow_pct"]["engaged"] == 0.0, rows["2026-W17"]["wow_pct"]
    assert "posts" not in rows["2026-W17"]["wow_pct"], "posts is a count — no Δ treatment"
    # the current week is NOT a rolling row and carries no wow_pct (slide 8 owns This-Week WoW).
    assert "wow_pct" not in t["current"], t["current"].keys()
    print("  ok: rows carry honest wow_pct (0.0 on constant weeks, None across data gaps, no posts Δ)")


def test_ascii_signs_and_dash_render_safety():
    """(3) the glyph bug: the Difference text must use ASCII signs only — U+2212 '−' is not in
    PIL's fallback bitmap font and shipped as tofu ('�5.2M (�27.3%)') on the hosted renderer.
    The honest blank degrades to '-' whenever the resolved font can't draw '—' (render-verified
    via _glyph_ok, not assumed)."""
    text, col = dt._fmt_signed("views", -5_200_000, -27.3, "—")
    assert text == "-5.2M (-27.3%)", text
    assert "−" not in text and col == dt.NEG, (text, col)
    ptext, pcol = dt._fmt_signed("views", 5_200_000, 27.3, "—")
    assert ptext == "+5.2M (+27.3%)" and pcol == dt.POS, (ptext, pcol)
    wtext, wcol = dt._fmt_wow(-8.2)
    assert wtext == "-8.2%" and "−" not in wtext and wcol == dt.NEG, (wtext, wcol)
    assert dt._fmt_wow(None) == ("", dt.MUTED), "a None Δ draws nothing, neutral"
    # the real resolved font must carry every glyph we draw (ASCII probes must always pass;
    # the em-dash probe decides dash degradation and must simply not crash).
    f = dt._font(25)
    assert dt._glyph_ok(f, "-") and dt._glyph_ok(f, "+"), "ASCII must render in any font"
    assert dt._dash(f) in ("—", "-"), dt._dash(f)
    # deck_summary shares the sign fix (same PNG pipeline, same hosted font).
    from web import deck_summary as ds  # noqa: PLC0415
    stext, scol = ds._delta(-3.4)
    assert stext == "-3.4%" and "−" not in stext and scol == ds.NEG, (stext, scol)
    print("  ok: ASCII signs everywhere; dash degrades by render-probe; summary sign fixed too")


def test_net_followers_row_and_average():
    """Refinement (5): each rolling row carries followers_net (the manual table's 'followers
    gained') from the same snapshot-diff chain as the Δ%: exact absolute nets, None (honest
    blank) where either anchor lacks a snapshot, an average over only the weeks that carry a
    net — and deliberately NOT in metric_keys (the comparison block is untouched)."""
    seed_ig(followers_from="2026-W16")   # W15 has no snapshot -> W15 + W16 nets degrade
    conn = db.get_connection()
    try:
        t = deck.compute_trends(conn, api, "instagram", "2026-W25", weeks=10)
    finally:
        conn.close()
    rows = {r["week"]: r for r in t["rows"]}
    assert rows["2026-W15"]["followers_net"] is None, "no snapshot either side -> None"
    assert rows["2026-W16"]["followers_net"] is None, "prior week (W15) has no snapshot -> None"
    assert rows["2026-W17"]["followers_net"] == 0, "constant 11.0M -> a REAL 0 net"
    assert t["average"]["followers_net"] == 0, t["average"]["followers_net"]
    assert "followers_net" not in t["metric_keys"], "comparison block must not grow a row"
    # renderer: the Net column draws signed/coloured/neutral correctly
    assert dt._fmt_net(22_282, "—") == ("+22,282", dt.POS)
    assert dt._fmt_net(-11_680, "—") == ("-11,680", dt.NEG)
    assert dt._fmt_net(0, "—") == ("0", dt.MUTED), "a real 0 net claims no direction"
    assert dt._fmt_net(None, "—") == ("—", dt.MUTED), "missing history -> honest neutral blank"
    assert dt.render_trends_table(t), "table with the Net +/- column renders"
    print("  ok: followers_net rides each row + average; blanks honest; comparison untouched")


def test_negative_zero_never_renders_as_green_up():
    """A decline smaller than the rounding step rounds to IEEE -0.0; unguarded, `pct >= 0`
    would draw it '+0.0%' in GREEN — a down week with an up sign. Guarded twice: compute_trends
    normalizes every pct with + 0.0 (no -0.0 in the JSON), and _fmt_wow renders any zero as an
    unsigned NEUTRAL '0.0%' (flat at this precision claims no direction)."""
    import math  # noqa: PLC0415
    # renderer layer: zero (either sign) is neutral, never signed/coloured
    assert dt._fmt_wow(-0.0) == ("0.0%", dt.MUTED), dt._fmt_wow(-0.0)
    assert dt._fmt_wow(0.0) == ("0.0%", dt.MUTED), dt._fmt_wow(0.0)
    # data layer: a real sub-rounding-step decline comes out of compute_trends as +0.0
    reset_db()
    conn = db.get_connection()
    for w, imp in (("2026-W23", 3_000_000), ("2026-W24", 2_999_999)):   # -0.00003% "decline"
        add_post(conn, f"NZ_{w}", "instagram", "INSTAGRAM_MEDIA", published=_midweek(w))
        add_metric(conn, f"NZ_{w}", impressions=imp, reach=imp, engagements=imp)
        add_profile_day(conn, _midweek(w)[:10], impressions=imp, engagements=imp)
    conn.commit()
    try:
        t = deck.compute_trends(conn, api, "instagram", "2026-W25", weeks=10)
    finally:
        conn.close()
    pct = {r["week"]: r for r in t["rows"]}["2026-W24"]["wow_pct"]["views"]
    assert pct == 0.0 and math.copysign(1.0, pct) == 1.0, f"must be +0.0, got {pct!r}"
    print("  ok: -0.0 normalized at the source AND rendered neutral (no green up-sign on a down week)")


def test_renderers_png_and_resolve():
    seed_ig()
    conn = db.get_connection()
    try:
        t = deck.compute_trends(conn, api, "instagram", "2026-W25", weeks=10)
    finally:
        conn.close()
    from PIL import Image  # noqa: PLC0415
    table = dt.render_trends_table(t)
    comp = dt.render_trends_comparison(t)
    for png in (table, comp):
        assert png and len(png) > 1000, "renderer must produce real PNG bytes"
        Image.open(io.BytesIO(png)).verify()   # valid PNG
    cards = dt.resolve_trend_cards(t)
    assert dt.TABLE_SLOT in cards and dt.COMPARISON_SLOT in cards, cards.keys()
    # honest degrade: a None metric (followers omitted) still renders without crashing
    t2 = dict(t, metric_keys=["views", "posts"], comparison={"views": {"delta": None, "pct": None},
              "posts": {"delta": 0, "pct": 0.0}})
    assert dt.render_trends_comparison(t2), "a None-Difference row renders (— cell), no crash"
    print("  ok: both panels render valid PNGs; resolve maps both slots; None degrades cleanly")


class FakeResp:
    def __init__(self, status=200, payload=None, text=""):
        self.status_code, self._p, self.text = status, payload or {}, text

    def json(self):
        return self._p


class FakeSession:
    """Records Drive/Slides calls; uploads return incrementing ids."""
    def __init__(self, fail_slots=()):
        self.calls: list = []
        self.deleted_files: list = []
        self.fail_slots = set(fail_slots)
        self._n = 0
        self._lock = threading.Lock()         # uploads now run concurrently -> unique ids safely

    def post(self, url, **kw):
        self.calls.append(("POST", url, kw))
        if "upload/drive" in url:
            with self._lock:
                self._n += 1
                n = self._n
            return FakeResp(200, {"id": f"tmp{n}"})
        if "/permissions" in url:
            return FakeResp(200, {"id": "perm"})
        if ":batchUpdate" in url:
            for r in kw["json"]["requests"]:
                if "replaceImage" in r and r["replaceImage"]["imageObjectId"] in self.fail_slots:
                    return FakeResp(500, text="replace boom")
            return FakeResp(200, {"replies": [{} for _ in kw["json"]["requests"]]})
        return FakeResp(200, {})

    def delete(self, url, **kw):
        self.deleted_files.append(url.rstrip("/").split("/")[-1])
        return FakeResp(204)

    def replaced(self):
        out = {}
        for m, u, kw in self.calls:
            if m == "POST" and ":batchUpdate" in u:
                for r in kw["json"]["requests"]:
                    if "replaceImage" in r:
                        out[r["replaceImage"]["imageObjectId"]] = r["replaceImage"]["url"]
        return out

    def text_ops(self):
        out = []
        for m, u, kw in self.calls:
            if m == "POST" and ":batchUpdate" in u:
                for r in kw["json"]["requests"]:
                    if "insertText" in r:
                        out.append((r["insertText"]["objectId"], r["insertText"]["text"]))
        return out


def _trends_fixture():
    seed_ig()
    conn = db.get_connection()
    try:
        return deck.compute_trends(conn, api, "instagram", "2026-W25", weeks=10)
    finally:
        conn.close()


def test_inject_trends_replaces_both_panels_and_week_range():
    t = _trends_fixture()
    s = FakeSession()
    res = dt.inject_trends(s, "COPY_9", t, "June 15th - 21st")
    rep = s.replaced()
    assert rep.get(dt.TABLE_SLOT, "").startswith("https://drive.google.com/"), rep
    assert rep.get(dt.COMPARISON_SLOT, "").startswith("https://drive.google.com/"), rep
    assert res["week_range_set"] is True
    assert (dt.WEEK_RANGE_SLOT, "June 15th - 21st") in s.text_ops(), s.text_ops()
    assert sorted(res["filled"]) == sorted([dt.TABLE_SLOT, dt.COMPARISON_SLOT]), res
    assert sorted(s.deleted_files) == ["tmp1", "tmp2"], f"both temps cleaned: {s.deleted_files}"
    print("  ok: inject replaceImages both panels + sets the week range; temps cleaned")


def test_inject_per_panel_degrade_and_temp_cleanup():
    # the comparison replaceImage 500s -> that panel is left (sample), the table still fills, and
    # BOTH uploaded temps are still cleaned up (no orphan).
    t = _trends_fixture()
    s = FakeSession(fail_slots=[dt.COMPARISON_SLOT])
    res = dt.inject_trends(s, "COPY_9", t, "June 15th - 21st")
    assert dt.TABLE_SLOT in res["filled"] and dt.COMPARISON_SLOT not in res["filled"], res
    assert sorted(s.deleted_files) == ["tmp1", "tmp2"], f"both temps cleaned even on failure: {s.deleted_files}"
    print("  ok: a failed panel is left (sample) while its sibling fills; temps always cleaned")


def test_inject_master_never_referenced():
    from web import deck_generate as dg  # noqa: PLC0415
    t = _trends_fixture()
    s = FakeSession()
    dt.inject_trends(s, "COPY_9", t, "June 15th - 21st")
    for _m, url, _kw in s.calls:
        assert dg.MASTER_TEMPLATE_ID not in url, f"master referenced: {url}"
    print("  ok: trends injection only touches the copy; master never referenced")


def test_render_failure_leaves_sample_and_sibling_fills():
    # a PIL/render EXCEPTION (not just None) must be caught: that slot is skipped (left as the
    # original sample, logged) while the sibling panel still fills, and no orphan temp is left.
    t = _trends_fixture()
    orig = dt.render_trends_table

    def boom(_t):
        raise RuntimeError("PIL boom")

    dt.render_trends_table = boom
    try:
        cards = dt.resolve_trend_cards(t)
        assert dt.TABLE_SLOT not in cards and dt.COMPARISON_SLOT in cards, list(cards)
        s = FakeSession()
        res = dt.inject_trends(s, "COPY_9", t, "June 15th - 21st")
        assert dt.TABLE_SLOT not in res["filled"], "a render-failed panel is left as the sample"
        assert dt.COMPARISON_SLOT in res["filled"], "the sibling panel still fills"
        assert s.deleted_files == ["tmp1"], f"only the rendered panel uploads + cleans: {s.deleted_files}"
    finally:
        dt.render_trends_table = orig
    print("  ok: a render exception leaves that slot as the sample (logged); sibling still fills")


def _cover_data_through(conn, week: str) -> None:
    """Push `data_through` (a GLOBAL max(published_at) over posts) out to `week`'s last day, so a
    finished week reads as SETTLED. seed_ig's newest post is mid-W25, and week_is_partial is true
    for "in progress OR not yet covered by data" — the second half is real and deliberate, so a
    fixture that wants a settled week has to cover it. Uses a FACEBOOK post: data_through is
    platform-agnostic, so this moves the coverage horizon without touching any IG count."""
    conn.execute(
        "INSERT INTO posts(post_id, platform, handle, handle_type, post_format, source, "
        "published_at) VALUES(?,?,?,?,?,?,?)",
        (f"P_COVER_{week}", "facebook", MAIN, "main", "FACEBOOK_VIDEO", "sprout",
         deck._week_bounds(week)[1] + "T12:00:00+00:00"),
    )
    conn.commit()


def test_current_week_row_never_enters_the_prior_average():
    """The selected week rides as its own table row, but the footer average stays the ten weeks
    PRIOR to it. That exclusion is the whole reason the This-Week-vs-average Difference means
    anything — if the current week ever leaked into `average`, the comparison would be measuring
    the week partly against itself."""
    seed_ig()
    conn = db.get_connection()
    try:
        _cover_data_through(conn, "2026-W25")
        t = deck.compute_trends(conn, api, "instagram", "2026-W25", weeks=10)
    finally:
        conn.close()
    assert [r["week"] for r in t["rows"]] == WEEKS[:-1], [r["week"] for r in t["rows"]]
    assert "2026-W25" not in [r["week"] for r in t["rows"]], "the selected week is NOT a rolling row"
    # The seed makes every prior week constant and the current week higher, so the average is
    # exactly the prior-week constant — proof by digits that the current week is excluded.
    assert t["average"]["views"] == 300_000, t["average"]["views"]
    assert t["average"]["reach"] == 200_000, t["average"]["reach"]
    assert t["current"]["views"] == 360_000 and t["current"]["reach"] == 260_000, t["current"]
    assert t["week_is_partial"] is False, "W25 is a settled week here"
    print("  ok: current week is its own row; the average is still the prior 10 (digits pinned)")


def test_one_value_one_label_on_both_panels():
    """The rolling table's footer and the comparison block's column header are the SAME number,
    so they must not carry two names. Two labels for one value on adjacent surfaces is the
    overloaded-word failure; this pins them to a single constant."""
    assert dt.AVG_LABEL == "Prior 10-Wk Avg", dt.AVG_LABEL
    seed_ig()
    conn = db.get_connection()
    try:
        t = deck.compute_trends(conn, api, "instagram", "2026-W25", weeks=10)
    finally:
        conn.close()
    base_table, base_comp = dt.render_trends_table(t), dt.render_trends_comparison(t)
    # Behavioural, not a source grep: repoint the shared constant and BOTH panels must move. If
    # either one ever re-hardcodes its own literal, its render stops tracking and this fails.
    original = dt.AVG_LABEL
    try:
        dt.AVG_LABEL = "ZZ Sentinel Label"
        assert dt.render_trends_table(t) != base_table, "the table footer must draw AVG_LABEL"
        assert dt.render_trends_comparison(t) != base_comp, \
            "the comparison header must draw the SAME AVG_LABEL"
    finally:
        dt.AVG_LABEL = original
    print(f"  ok: both panels label the average {dt.AVG_LABEL!r} from one shared constant")


def test_both_panels_read_the_same_current_week_source():
    """Byte-consistency across the two surfaces, proven structurally: the table's new row and the
    comparison's 'This Week' column read ONE dict (trends['current']) through ONE formatter, so a
    change to that source must move BOTH renders and neither can print a digit the other doesn't."""
    seed_ig()
    conn = db.get_connection()
    try:
        _cover_data_through(conn, "2026-W25")   # settled, so the table actually draws the row
        t = deck.compute_trends(conn, api, "instagram", "2026-W25", weeks=10)
    finally:
        conn.close()
    assert t["week_is_partial"] is False, "this test needs the current-week row present"
    base_table, base_comp = dt.render_trends_table(t), dt.render_trends_comparison(t)
    bumped = dict(t, current={**t["current"], "views": 999_111_222})
    assert dt.render_trends_table(bumped) != base_table, \
        "the table's current-week row must track trends['current']"
    assert dt.render_trends_comparison(bumped) != base_comp, \
        "the comparison's This Week column must track the SAME trends['current']"
    # ...and the formatter is shared, so the two surfaces cannot render one value two ways.
    for k in t["metric_keys"]:
        assert dt._fmt_metric(k, t["current"].get(k)) == dt._fmt_metric(k, t["comparison"][k]["current"]), k
    print("  ok: one source + one formatter feeds both panels (bump moves both renders)")


def _band_ink(png: bytes, n_prev: int, index: int) -> int:
    """OCR-free read of one horizontal band of the rolling table: the count of dark pixels in the
    strip at `index` (0 = header, 1..n_prev = week rows, n_prev+1 = the selected week's band,
    n_prev+2 = the average footer). Lets a test tell 'numbers', 'a sentence' and 'nothing' apart
    without depending on glyph shapes — and, critically, tell WHICH band it is looking at."""
    from PIL import Image  # noqa: PLC0415
    img = Image.open(io.BytesIO(png)).convert("L")
    W, H, pad = img.width, img.height, 10
    rowh = (H - 2 * pad) / (n_prev + 3)
    top = pad + rowh * index
    strip = img.crop((pad, int(top) + 3, W - pad, int(top + rowh) - 3))
    return sum(1 for px in strip.getdata() if px < 128)


def test_in_flight_week_withholds_numbers_but_states_the_absence():
    """Deck generation is NOT schedule-locked to post-close: the in-progress week stays selectable
    and generate never refuses it. A part-week row sitting beside ten settled weeks reads as a real
    decline however it is captioned, so an in-flight week's NUMBERS are withheld — which makes the
    presence of a figure mean 'final numbers'. But the absence is STATED, not silent: the band
    keeps its place and says what is missing and why, so the gap cannot be misread as a week with
    no activity. The comparison panel still carries the week as This Week."""
    seed_ig()
    conn = db.get_connection()
    try:
        _cover_data_through(conn, "2026-W25")
        # The week containing today is always in flight, whatever day the suite
        # runs — where "today" is the CODE'S OWN clock. compute_trends anchors
        # its week universe on deckmod.deck_today(); date.today()
        # is the machine's LOCAL calendar. Whenever the two dates differ (every
        # host has such a window daily, tz-dependent) AND that window straddles
        # the Sunday week seam, the local label is absent from the UTC-anchored
        # selector, the request silently falls back to a SETTLED default week,
        # and week_is_partial honestly reads False — a weekly flake measured
        # 2026-08-09 00:18-02:00 local, identical on an untouched main. Deriving
        # the expectation from the same clock the code reads makes this test
        # deterministic at every instant in every timezone.
        live = deck._week_label(deckmod.deck_today())
        t_live = deck.compute_trends(conn, api, "instagram", live, weeks=10)
        t_done = deck.compute_trends(conn, api, "instagram", "2026-W25", weeks=10)
    finally:
        conn.close()
    assert t_live["week_is_partial"] is True, f"{live} contains today — must flag partial"
    assert t_live["current_week"] == live, t_live["current_week"]
    assert t_done["week_is_partial"] is False, "a finished, fully-covered week is not partial"

    n_prev = len(t_live["rows"])
    band_i, footer_i = n_prev + 1, n_prev + 2
    live_png = dt.render_trends_table(t_live)
    closed_png = dt.render_trends_table(dict(t_live, week_is_partial=False))
    # 1. The numbers are genuinely withheld — the in-flight band is NOT the closed week's row.
    assert live_png and closed_png and live_png != closed_png, \
        "an in-flight week must not render the closed week's row"
    # 2. The FOOTER stays put. Pinned because an earlier cut keyed the footer offset off the
    #    (nulled) current week and dropped it onto the band, painting over the disclosure — a
    #    bug an ink-only assertion happily passed, because it was measuring the footer.
    assert _band_ink(live_png, n_prev, footer_i) > 0, "the average footer must still be drawn"
    assert abs(_band_ink(live_png, n_prev, footer_i)
               - _band_ink(closed_png, n_prev, footer_i)) < 50, \
        "the footer must occupy the SAME band in both states — it must not slide onto the band"
    # 3. The absence is DISCLOSED, not silent: the band carries a real line of text. A silent drop
    #    would leave it blank, which is exactly what this asserts against.
    live_band = _band_ink(live_png, n_prev, band_i)
    assert live_band > 200, f"the disclosure line must actually draw text (ink={live_band})"
    # 4. A settled render carries NO disclosure in that band — it carries the row instead, and the
    #    two must be visibly different (the note appears only in the in-flight case).
    assert _band_ink(closed_png, n_prev, band_i) != live_band, \
        "a settled week's band is its row, not a disclosure"
    # 5. The comparison panel is unaffected — the week still shows there as This Week.
    assert dt.render_trends_comparison(t_live), "the comparison block still renders in-flight"
    print(f"  ok: in-flight {live} withholds the numbers AND states the absence; settled is clean")


def test_week_boundary_post_lands_in_the_right_row():
    """ADVERSARIAL — the Sunday ET seam. Two posts share one UTC date (2026-06-21) but fall on
    DIFFERENT America/New_York calendar days: 03:30Z is Sat 23:30 ET (the closing week) and 04:30Z
    is Sun 00:30 ET (the week that opens). Under the v2 convention they must land in ADJACENT
    rows; a UTC-date slice would wrongly pile both into the newer week."""
    sat, sun = date(2026, 6, 20), date(2026, 6, 21)
    assert sat.weekday() == 5 and sun.weekday() == 6, "fixture days must be Sat/Sun"
    wk_sat, wk_sun = deck._week_label(sat), deck._week_label(sun)
    assert wk_sat != wk_sun, f"the seam must split weeks: {wk_sat} vs {wk_sun}"

    reset_db()
    conn = db.get_connection()
    add_post(conn, "P_SAT_2330ET", "instagram", "INSTAGRAM_MEDIA",
             published="2026-06-21T03:30:00+00:00")   # Sat 23:30 ET -> the CLOSING week
    add_post(conn, "P_SUN_0030ET", "instagram", "INSTAGRAM_MEDIA",
             published="2026-06-21T04:30:00+00:00")   # Sun 00:30 ET -> the week that OPENS
    for pid in ("P_SAT_2330ET", "P_SUN_0030ET"):
        add_metric(conn, pid, impressions=1_000, reach=900, engagements=100)
    conn.commit()
    try:
        t = deck.compute_trends(conn, api, "instagram", wk_sun, weeks=10)
    finally:
        conn.close()

    assert t["current_week"] == wk_sun, t["current_week"]
    newest_prior = t["rows"][-1]
    assert newest_prior["week"] == wk_sat, f"newest prior row must be {wk_sat}: {newest_prior['week']}"
    assert newest_prior["posts"] == 1, \
        f"the Sat 23:30 ET post belongs to {wk_sat}, not the new week: {newest_prior['posts']}"
    assert t["current"]["posts"] == 1, \
        f"the Sun 00:30 ET post belongs to {wk_sun}: {t['current']['posts']}"
    print(f"  ok: same UTC date, opposite sides of the ET seam -> {wk_sat} and {wk_sun} rows")


def main() -> int:
    tests = [
        test_rolling_table_average_and_clean_difference,
        test_followers_degrade_before_history,
        test_omits_unreported_metric_column,
        test_data_gap_metric_degrades_not_minus_100,
        test_trends_endpoint_and_bad_platform,
        test_rows_carry_wow_pct_honestly,
        test_ascii_signs_and_dash_render_safety,
        test_net_followers_row_and_average,
        test_negative_zero_never_renders_as_green_up,
        test_renderers_png_and_resolve,
        test_inject_trends_replaces_both_panels_and_week_range,
        test_inject_per_panel_degrade_and_temp_cleanup,
        test_inject_master_never_referenced,
        test_render_failure_leaves_sample_and_sibling_fills,
        test_current_week_row_never_enters_the_prior_average,
        test_one_value_one_label_on_both_panels,
        test_both_panels_read_the_same_current_week_source,
        test_in_flight_week_withholds_numbers_but_states_the_absence,
        test_week_boundary_post_lands_in_the_right_row,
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

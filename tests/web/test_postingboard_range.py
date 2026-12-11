"""Tests for /api/postingboard custom start/end ranges (web/registry.py).

Range mode: BOTH start and end (YYYY-MM-DD) replace the `weeks` scaffold — start
snaps DOWN to its containing Sun–Sat week's Sunday, end UP to its week's
Saturday (mid-week input expands to whole weeks), columns are every Sun–Sat week
of the snapped range newest first, and the 26-week cap keeps the 26 most recent
weeks with window.truncated saying so. Covers: mid-week snapping, exact column
derivation against web/deck.py's helpers, start>end self-correcting swap, 422s
(malformed date, impossible calendar date, one-sided params), truncation
honesty, weeks-mode behavior staying byte-identical in shape, and the person
drill-down accepting the same range. No pytest. Run directly:
    ./.venv/bin/python tests/web/test_postingboard_range.py
"""
from __future__ import annotations

import os
import sys
import tempfile
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

os.environ["ATTRIBUTION_DB_PATH"] = str(Path(tempfile.mkdtemp(prefix="board_range_")) / "t.db")
os.environ["USAGE_DB_PATH"] = str(Path(tempfile.mkdtemp(prefix="usage_iso_")) / "usage.db")
for var in ("SESSION_SECRET", "GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_SECRET",
            "GOOGLE_REDIRECT_URI", "RAILWAY_ENVIRONMENT"):
    os.environ.pop(var, None)

from fastapi.testclient import TestClient  # noqa: E402

from db import db  # noqa: E402
from web.api import app  # noqa: E402
from web.deck import _week_bounds, _week_label, _week_start  # noqa: E402

client = TestClient(app)

TODAY = datetime.now(timezone.utc).date()
WS = _week_start(TODAY)                     # current Sun-Sat week's Sunday
PREV = WS - timedelta(days=3)               # a day in the PREVIOUS week (Thursday)
CUR_LABEL = _week_label(TODAY)
PREV_LABEL = _week_label(PREV)


def _setup() -> None:
    db.init_db()
    conn = db.get_connection()
    try:
        for t in ("channel_ownership", "channels", "post_metrics", "posts", "people"):
            conn.execute(f"DELETE FROM {t}")
        conn.execute("INSERT INTO people (person_id, display_name, active) "
                     "VALUES ('alice', 'Alice', 1)")
        conn.execute("INSERT INTO channels (channel_id, display_name, platform, handle, kind) "
                     "VALUES ('tiktok:winners-win', 'Winners Win', 'tiktok', 'Winners Win', 'handle')")
        conn.execute("INSERT INTO channel_ownership (channel_id, person_id, effective_from) "
                     "VALUES ('tiktok:winners-win', 'alice', '2020-01-01')")
        for pid, day, impressions in (("p_prev", PREV, 10), ("p_cur", WS, 20)):
            conn.execute("INSERT INTO posts (post_id, platform, handle, source, "
                         "published_at, post_format) VALUES (?,?,?,?,?,?)",
                         (pid, "tiktok", "Winners Win", "sprout",
                          f"{day}T12:00:00Z", "TIKTOK_VIDEO"))
            conn.execute("INSERT INTO post_metrics (post_id, captured_at, source_system, "
                         "impressions, views) VALUES (?,?,?,?,?)",
                         (pid, f"{day}T13:00:00Z", "sprout", impressions, impressions))
        conn.commit()
    finally:
        conn.close()


def _get(**params):
    q = "&".join(f"{k}={v}" for k, v in params.items())
    r = client.get(f"/api/postingboard?{q}")
    assert r.status_code == 200, r.text
    return r.json()


def _expected_labels(s: date, e: date) -> list[str]:
    """Ground truth from the deck helpers: every Sun–Sat week label between the
    snapped bounds, newest first."""
    labels, sun = [], _week_start(e)
    while sun >= _week_start(s):
        labels.append(_week_label(sun))
        sun -= timedelta(days=7)
    return labels


def test_midweek_range_snaps_to_whole_weeks():
    """A Wednesday start and a Tuesday end expand OUTWARD to the containing
    Sun–Sat weeks, and the payload carries the resolved snapped bounds."""
    _setup()
    s = WS - timedelta(days=11)             # previous week's Wednesday
    e = WS + timedelta(days=2)              # current week's Tuesday
    out = _get(start=s.isoformat(), end=e.isoformat())
    assert out["ready"] is True
    w = out["window"]
    assert w["start"] == (WS - timedelta(days=14)).isoformat(), w   # snapped DOWN to Sunday
    assert w["end"] == (WS + timedelta(days=6)).isoformat(), w      # snapped UP to Saturday
    assert w["weeks"] == 3 and w["truncated"] is False, w
    assert w["requested_start"] == s.isoformat(), w
    assert w["requested_end"] == e.isoformat(), w
    assert len(out["weeks"]) == 3
    # the snapped range still aggregates rows exactly like weeks mode
    by = {r["person_id"]: r for r in out["rows"]}
    assert by["alice"]["weeks"][PREV_LABEL] == {"posts": 1, "impressions": 10, "reported": 1}
    assert by["alice"]["weeks"][CUR_LABEL] == {"posts": 1, "impressions": 20, "reported": 1}
    print("  ok: mid-week start/end snap outward to whole Sun-Sat weeks")


def test_columns_are_exactly_the_snapped_weeks_newest_first():
    """Fixed absolute range: the labels are precisely every Sun–Sat week of the
    snapped range, newest first, each with its own deck-derived bounds."""
    s, e = date(2026, 3, 4), date(2026, 4, 7)     # Wednesday .. Tuesday
    out = _get(start=s.isoformat(), end=e.isoformat())
    labels = [wm["label"] for wm in out["weeks"]]
    assert labels == _expected_labels(s, e), labels
    for wm in out["weeks"]:
        assert (wm["start"], wm["end"]) == _week_bounds(wm["label"]), wm
    assert out["window"]["start"] == out["weeks"][-1]["start"]
    assert out["window"]["end"] == out["weeks"][0]["end"]
    assert out["window"]["weeks"] == len(labels) == 6
    print("  ok: columns are exactly the snapped range's weeks, newest first")


def test_start_after_end_swaps():
    """start > end self-corrects by swapping — the same convention as the UI's
    setRangeCustom — so the reply is identical either way."""
    s, e = date(2026, 3, 4), date(2026, 4, 7)
    fwd = _get(start=s.isoformat(), end=e.isoformat())
    rev = _get(start=e.isoformat(), end=s.isoformat())
    assert rev["window"] == fwd["window"], rev["window"]
    assert rev["weeks"] == fwd["weeks"]
    assert rev["window"]["requested_start"] == s.isoformat()  # normalized post-swap
    print("  ok: start > end swaps (self-correcting)")


def test_bad_dates_and_one_sided_params_422():
    for q in ("start=2026-13-01&end=2026-04-01",      # month 13
              "start=notadate&end=2026-04-01",         # not a date at all
              "start=2026-02-01&end=2026-02-30",       # impossible calendar day
              "start=2026-03-04",                      # one-sided: start only
              "end=2026-04-07"):                       # one-sided: end only
        r = client.get(f"/api/postingboard?{q}")
        assert r.status_code == 422, (q, r.status_code, r.text)
        rp = client.get(f"/api/postingboard/alice?{q}")
        assert rp.status_code == 422, (q, rp.status_code, rp.text)
    print("  ok: malformed dates and one-sided start/end are 422s (both endpoints)")


def test_26_week_cap_keeps_most_recent_and_says_so():
    """A 30-week range serves only the 26 MOST RECENT weeks; window carries the
    truncation flag, the resolved served bounds, and the requested inputs."""
    e = WS + timedelta(days=3)                        # mid current week
    s = WS - timedelta(weeks=29, days=2)              # 30 snapped weeks total
    out = _get(start=s.isoformat(), end=e.isoformat())
    w = out["window"]
    assert w["truncated"] is True and w["weeks"] == 26, w
    assert len(out["weeks"]) == 26
    # newest column is the end's week; oldest served is 25 weeks before it
    assert out["weeks"][0]["label"] == CUR_LABEL
    assert w["end"] == (WS + timedelta(days=6)).isoformat(), w
    assert w["start"] == (WS - timedelta(weeks=25)).isoformat(), w
    # the requested (pre-truncation) range stays visible for the UI's honesty note
    assert w["requested_start"] == s.isoformat() and w["requested_end"] == e.isoformat(), w
    print("  ok: >26-week ranges keep the 26 most recent and flag truncated")


def test_weeks_mode_unchanged_when_no_range_given():
    """Without start/end, `weeks` behaves exactly as today: N most-recent weeks
    anchored at today's week, clamped 1..26 — window says truncated:false and
    carries no requested range."""
    out = _get(weeks=8)
    assert len(out["weeks"]) == 8
    assert out["weeks"][0]["label"] == CUR_LABEL
    w = out["window"]
    assert w["start"] == out["weeks"][-1]["start"] and w["end"] == out["weeks"][0]["end"]
    assert w == {**w, "weeks": 8, "truncated": False,
                 "requested_start": None, "requested_end": None}, w
    clamped = _get(weeks=99)
    assert len(clamped["weeks"]) == 26 and clamped["window"]["truncated"] is False
    print("  ok: weeks mode (no start/end) behaves exactly as before")


def test_person_drilldown_takes_the_same_range():
    """The drawer endpoint accepts the identical start/end and serves the same
    snapped scaffold + window, so its cells line up under the board's columns."""
    s = WS - timedelta(days=11)
    e = WS + timedelta(days=2)
    r = client.get(f"/api/postingboard/alice?start={s.isoformat()}&end={e.isoformat()}")
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["ready"] is True and d["person"]["person_id"] == "alice"
    board = _get(start=s.isoformat(), end=e.isoformat())
    assert d["window"] == board["window"], d["window"]
    assert [wm["label"] for wm in d["weeks"]] == [wm["label"] for wm in board["weeks"]]
    tk = {(h["platform"], h["handle"]): h for h in d["handles"]}[("tiktok", "Winners Win")]
    assert tk["weeks"][PREV_LABEL] == {"posts": 1, "impressions": 10, "reported": 1}, tk
    assert tk["weeks"][CUR_LABEL] == {"posts": 1, "impressions": 20, "reported": 1}, tk
    print("  ok: person drill-down honors the same snapped range")


def test_range_excludes_posts_outside_snapped_window():
    """A range ending BEFORE the current week must not leak current-week posts
    into the board (the SQL window is the snapped range, not 'recent')."""
    s = WS - timedelta(days=11)
    e = WS - timedelta(days=4)                        # previous week's Wednesday
    out = _get(start=s.isoformat(), end=e.isoformat())
    labels = [wm["label"] for wm in out["weeks"]]
    assert CUR_LABEL not in labels, labels
    by = {r["person_id"]: r for r in out["rows"]}
    assert by["alice"]["total_posts"] == 1, by["alice"]  # p_cur excluded
    assert by["alice"]["weeks"][PREV_LABEL]["posts"] == 1
    print("  ok: posts outside the snapped range never leak in")


def main() -> int:
    tests = [test_midweek_range_snaps_to_whole_weeks,
             test_columns_are_exactly_the_snapped_weeks_newest_first,
             test_start_after_end_swaps,
             test_bad_dates_and_one_sided_params_422,
             test_26_week_cap_keeps_most_recent_and_says_so,
             test_weeks_mode_unchanged_when_no_range_given,
             test_person_drilldown_takes_the_same_range,
             test_range_excludes_posts_outside_snapped_window]
    failed = 0
    for fn in tests:
        try:
            fn()
        except AssertionError as exc:
            failed += 1
            print(f"  FAIL: {fn.__name__}: {exc}")
        except Exception as exc:  # noqa: BLE001
            failed += 1
            print(f"  ERROR: {fn.__name__}: {type(exc).__name__}: {exc}")
    print("\n" + "=" * 52)
    print("ALL PASSED" if not failed else f"{failed} TEST(S) FAILED")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())

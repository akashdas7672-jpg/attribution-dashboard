"""FB deck assembly — offline tests on a synthetic DB.

What is protected here, in order of importance:
1. ABSENT means None — never "", "0", "—", "N/A", or a padded dict. This is the deck-level
   D3 defence: `_slot_date` and the long-tail tokens must yield None so the renderer deletes
   the object/slide instead of printing furniture that looks like a measurement.
2. Selection is deterministic and per-format (static top = #1 BSU + #1 TEXT; bottoms never
   duplicate tops; shortfall shortens the list).
3. Cross-module pins: FB_MAIN_HANDLES == web.api.FOUNDER_MAIN_HANDLES, and assembly's token
   keys == the render module's declared token registry — drift in either is a test failure,
   not a silent scope change or an unfilled box.
"""
from __future__ import annotations

import os
import sqlite3
import sys
import tempfile
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

os.environ.setdefault("ATTRIBUTION_DB_PATH",
                      os.path.join(tempfile.mkdtemp(), "test-fb-assembly.db"))

from db.db import register_week_day  # noqa: E402
from web import deck_facebook as fb  # noqa: E402

PLACEHOLDERISH = {"", "0", "-", "—", "N/A", "n/a", "None", "null", "TBD"}


def _conn() -> sqlite3.Connection:
    c = sqlite3.connect(":memory:")
    c.execute("""CREATE TABLE posts (post_id TEXT PRIMARY KEY, platform TEXT, handle TEXT,
                 content_category TEXT, published_at TEXT, permalink TEXT,
                 native_post_id TEXT)""")
    c.execute("""CREATE TABLE post_metrics (post_id TEXT, captured_at TEXT,
                 impressions INTEGER, views INTEGER, reach INTEGER,
                 likes INTEGER, shares INTEGER, comments INTEGER)""")
    register_week_day(c)
    return c


def _post(c, pid, cat, pub, impr, views=None, likes=10, shares=5,
          handle="Founder Prime", platform="facebook", captured="2026-07-28T00:00:00+00:00"):
    c.execute("INSERT INTO posts VALUES (?,?,?,?,?,?,?)",
              (pid, platform, handle, cat, pub, f"https://fb/{pid}", f"native_{pid}"))
    if impr is not None:
        c.execute("INSERT INTO post_metrics VALUES (?,?,?,?,?,?,?,?)",
                  (pid, captured, impr, views, impr // 2, likes, shares, 7))


# W30 = 2026-07-19 .. 2026-07-25
def test_selection_and_ordering(fails: list[str]) -> None:
    c = _conn()
    _post(c, "r1", "VIDEO", "2026-07-20T12:00:00+00:00", 900)
    _post(c, "r2", "VIDEO", "2026-07-20T13:00:00+00:00", 700)
    _post(c, "r3", "VIDEO", "2026-07-20T14:00:00+00:00", 500)
    _post(c, "r4", "VIDEO", "2026-07-20T15:00:00+00:00", 100)
    _post(c, "b1", "PHOTO", "2026-07-21T12:00:00+00:00", 800)
    _post(c, "b2", "PHOTO", "2026-07-21T13:00:00+00:00", 300)
    _post(c, "t1", "TEXT", "2026-07-22T12:00:00+00:00", 600)
    _post(c, "t2", "TEXT", "2026-07-22T13:00:00+00:00", 50)
    d = fb.build_fb_week(c, "2026-W30")
    p = d["performers"]
    if [x["post_id"] for x in p["video"]["top"]] != ["r1", "r2"]:
        fails.append(f"video top wrong: {[x['post_id'] for x in p['video']['top']]}")
    if [x["post_id"] for x in p["video"]["bottom"]] != ["r4"]:
        fails.append("video bottom should be the lowest unpicked reel")
    if [x["post_id"] for x in p["static"]["top"]] != ["b1", "t1"]:
        fails.append(f"static top must be #1 BSU then #1 TEXT: {[x['post_id'] for x in p['static']['top']]}")
    if [x["post_id"] for x in p["static"]["bottom"]] != ["t2"]:
        fails.append("static bottom should be lowest unpicked of BSU+TEXT")
    if d["counts"] != {"total": 8, "REELS": 4, "BSU": 2, "TEXT": 2}:
        fails.append(f"counts wrong: {d['counts']}")
    # tokens v2 + Tier 1a: the S05 line follows video top0; the S06 line follows the
    # LONG-TAIL post (docs/fb-tier1a-build-2026-08-04) — this fixture has no prior-week
    # posts, so no crossing, so b MUST be None (empty box), never top1's date.
    if not d["tokens"]["fb_post_a_line"]:
        fails.append("fb_post_a_line should be filled on a full week")
    if d["tokens"]["fb_post_b_line"] is not None:
        fails.append(f"fb_post_b_line must be None with no long-tail crossing, got "
                     f"{d['tokens']['fb_post_b_line']!r}")
    if d["tokens"]["fb_week_range"] != "July 19-25":
        fails.append(f"cover range must use the source format: {d['tokens']['fb_week_range']!r}")
    if d["tokens"]["fb_vs_week"] != "Vs. JULY 12-18":
        fails.append(f"vs-week must use the source format: {d['tokens']['fb_vs_week']!r}")


def test_absent_is_none_never_placeholder(fails: list[str]) -> None:
    c = _conn()
    # one lonely reel; no BSU, no TEXT, no prior posts -> no crossings possible
    _post(c, "r1", "VIDEO", "2026-07-20T12:00:00+00:00", 900)
    d = fb.build_fb_week(c, "2026-W30")
    p = d["performers"]
    if len(p["video"]["top"]) != 1 or p["video"]["bottom"] != []:
        fails.append("single reel must yield top=[r1], bottom=[] — bottom may not reuse the top pick")
    if p["static"]["top"] != [] or p["static"]["bottom"] != []:
        fails.append("empty static pools must yield EMPTY lists, not padded dicts")
    v = d["tokens"]["fb_post_b_line"]
    if v is not None:
        fails.append(f"fb_post_b_line must be None when nothing crossed long-tail, got {v!r}"
                     + (" — PLACEHOLDER DETECTED" if str(v) in PLACEHOLDERISH else ""))
    # zero crossings -> the absence flag holds (crossings are DATA now, not tokens)
    if d["absent"]["long_tail_slide"] is not True:
        fails.append("zero crossings must mark the long-tail absence flag")
    if d["crossings"]["cards"]:
        fails.append("no prior posts -> crossings must be empty")
    # and no token anywhere carries a placeholder-ish value
    for k, v in d["tokens"].items():
        if v is not None and str(v).strip() in PLACEHOLDERISH:
            fails.append(f"token {k} carries a placeholder-ish value {v!r}")
    # counts stay computed as payload DATA (no text home on the v2 deck): a real 0 is a 0
    if d["counts"]["BSU"] != 0:
        fails.append(f"BSU count should be 0 in this fixture, got {d['counts']}")


def test_crossings_and_scope(fails: list[str]) -> None:
    c = _conn()
    # published in lookback (Jul 10), before-window max 600K < 800K <= during-window max 900K
    _post(c, "old_b", "PHOTO", "2026-07-10T12:00:00+00:00", 600_000,
          captured="2026-07-18T00:00:00+00:00")
    c.execute("INSERT INTO post_metrics (post_id, captured_at, impressions, views, reach, likes, shares) VALUES (?,?,?,?,?,?,?)",
              ("old_b", "2026-07-24T00:00:00+00:00", 900_000, None, 1, 1, 1))
    # blind: published in lookback but first captured inside the window
    _post(c, "blind1", "VIDEO", "2026-07-12T12:00:00+00:00", 2_000_000,
          captured="2026-07-20T00:00:00+00:00")
    # FVVE and instagram must be out of scope entirely
    _post(c, "fvve", "PHOTO", "2026-07-21T12:00:00+00:00", 9_999_999,
          handle="FounderHQ Video Experience")
    _post(c, "ig", "PHOTO", "2026-07-21T12:00:00+00:00", 9_999_999, platform="instagram")
    d = fb.build_fb_week(c, "2026-W30")
    cr = d["crossings"]
    if len(cr["cards"]) != 1 or cr["cards"][0]["fmt"] != "BSU":
        fails.append(f"expected exactly the BSU crossing, got {cr['cards']}")
    if cr["blind"] != 1:
        fails.append(f"blind pool should be 1, got {cr['blind']}")
    if "800K" not in cr["cards"][0]["line"] or "during this week" not in cr["cards"][0]["line"]:
        fails.append(f"crossing line malformed: {cr['cards'][0]['line']!r}")
    if any("crossed" in (c0["line"]) and "9,999,999" in c0["line"] for c0 in cr["cards"]):
        fails.append("out-of-scope post leaked into crossings")
    if d["counts"]["total"] != 0:
        fails.append(f"W30 cohort must exclude FVVE + instagram, got {d['counts']}")
    # the caveat is no longer a token (crossings have no text home on the v2 deck) but the
    # helper still serves API consumers — its blind-count disclosure must hold
    if "1 older post" not in fb.fb_lt_caveat(cr["blind"]):
        fails.append(f"caveat must disclose the blind count: {fb.fb_lt_caveat(cr['blind'])!r}")


def test_cross_module_pins(fails: list[str]) -> None:
    from web import api  # noqa: PLC0415
    if set(fb.FB_MAIN_HANDLES) != set(api.FOUNDER_MAIN_HANDLES):
        fails.append("FB_MAIN_HANDLES drifted from web.api.FOUNDER_MAIN_HANDLES")
    from web import deck_facebook_render as fbr  # noqa: PLC0415
    c = _conn()
    d = fb.build_fb_week(c, "2026-W30")
    if set(d["tokens"].keys()) != set(fbr.TOKEN_NAMES):
        fails.append(f"assembly token keys != template token registry: "
                     f"{set(d['tokens']) ^ set(fbr.TOKEN_NAMES)}")
    if d["hit_rate"].get("basis_pending") is not True:
        fails.append("hit_rate must stay basis_pending until the owner decides")


def test_unclassified_fails_loud(fails: list[str]) -> None:
    """Review 2026-08-02: an unclassified post must take the build DOWN (clean error before
    any Drive write), never ship a format split that silently under-accounts."""
    c = _conn()
    _post(c, "r1", "VIDEO", "2026-07-20T12:00:00+00:00", 900)
    _post(c, "x1", "LINK", "2026-07-21T12:00:00+00:00", 500)
    try:
        fb.build_fb_week(c, "2026-W30")
    except ValueError as e:
        if "unclassified" not in str(e):
            fails.append(f"unclassified raise must say why: {e}")
    else:
        fails.append("an unclassified post must raise, not render")


def test_caveat_blind_sentence_only_when_blind(fails: list[str]) -> None:
    c = _conn()
    # crossing with a pre-window baseline; NO blind posts
    _post(c, "old_b", "PHOTO", "2026-07-10T12:00:00+00:00", 600_000,
          captured="2026-07-18T00:00:00+00:00")
    c.execute("INSERT INTO post_metrics (post_id, captured_at, impressions, views, reach, likes, shares) VALUES (?,?,?,?,?,?,?)",
              ("old_b", "2026-07-24T00:00:00+00:00", 900_000, None, 1, 1, 1))
    d = fb.build_fb_week(c, "2026-W30")
    if d["absent"]["long_tail_slide"] is not False:
        fails.append("a real crossing must clear the long-tail absence flag")
    cav = fb.fb_lt_caveat(d["crossings"]["blind"])
    if "older post" in cav:
        fails.append(f"blind=0 must omit the blind sentence, got {cav!r}")
    if "adjacent week" not in cav:
        fails.append("base caveat must always carry the boundary sentence")


def test_card_metrics_latest_not_peak(fails: list[str]) -> None:
    """Review 2026-08-02: card values are the LATEST non-NULL capture, not the all-time
    peak — a post whose likes DROPPED must card the current number. Crossing/hit scoring
    stays cumulative-max by design (once crossed, always crossed)."""
    c = _conn()
    _post(c, "r1", "VIDEO", "2026-07-20T12:00:00+00:00", 1_100_000, likes=10_500,
          captured="2026-07-22T00:00:00+00:00")
    c.execute("INSERT INTO post_metrics (post_id, captured_at, impressions, views, reach, likes, shares) VALUES (?,?,?,?,?,?,?)",
              ("r1", "2026-07-28T00:00:00+00:00", 1_050_000, None, 500_000, 10_420, 30))
    d = fb.build_fb_week(c, "2026-W30")
    top = d["performers"]["video"]["top"][0]
    if top["likes"] != 10_420 or top["impressions"] != 1_050_000:
        fails.append(f"card must carry the latest capture (10420/1050000), got "
                     f"{top['likes']}/{top['impressions']}")
    if d["hit_rate"]["A_all_impressions"]["hits"] != 1:
        fails.append("hit scoring must stay cumulative-max: 1.1M peak crossed 1M")


def test_week_math(fails: list[str]) -> None:
    if fb.fb_week_bounds("2026-W27") != (date(2026, 6, 28), date(2026, 7, 4)):
        fails.append("W27 bounds wrong")
    if fb.fb_week_bounds("2026-W30") != (date(2026, 7, 19), date(2026, 7, 25)):
        fails.append("W30 bounds wrong")
    if fb.fb_default_week(date(2026, 8, 2)) != "2026-W31":
        fails.append(f"default week for Sun Aug 2 should be 2026-W31, "
                     f"got {fb.fb_default_week(date(2026, 8, 2))}")


def main() -> int:
    fails: list[str] = []
    for t in (test_selection_and_ordering, test_absent_is_none_never_placeholder,
              test_crossings_and_scope, test_cross_module_pins,
              test_unclassified_fails_loud, test_caveat_blind_sentence_only_when_blind,
              test_card_metrics_latest_not_peak, test_week_math):
        t(fails)
    if fails:
        print("FAIL test_deck_facebook_assembly:")
        for f in fails:
            print("  -", f)
        return 1
    print("ok test_deck_facebook_assembly — selection, absence-as-None, scope, pins, week math")
    return 0


if __name__ == "__main__":
    sys.exit(main())

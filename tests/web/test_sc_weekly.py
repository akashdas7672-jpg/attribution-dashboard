"""Tests for /api/second-chances/weekly — chance rows over confirmed chains.

Pins (definitions locked by docs/sc-views-recon-2026-08-07):
  1. WEEK BUCKETING IS THE ET CALENDAR, Sun-Sat. A Sunday-02:00-UTC publish is
     Saturday evening in New York and belongs to the ENDING week — the exact
     phantom-week seam the deck's week convention v2 closed; this surface must
     never reopen it.
  2. FOUR OUTCOMES, NEVER COLLAPSED. A missing effective-views figure is
     unreported, NEVER a miss; a RECORDED ZERO is unreported too (zero-honesty)
     and counted in `zero`; a platform with no VIEWS_TARGETS entry is
     no_target, not a miss.
  3. SUMMARY == ROWS. Week totals are sums over the SAME rows the card filters
     consume — the strip can never disagree with the list it filters.
  4. Filters subset, never re-bucket. The trial bar applies per leg (chance
     rows included) via the same _instagram_trial_ids the card surface uses.

No network, no pytest. Run directly:
    ./.venv/bin/python tests/web/test_sc_weekly.py
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

_TMP = tempfile.mkdtemp(prefix="sc_weekly_test_")
os.environ["ATTRIBUTION_DB_PATH"] = str(Path(_TMP) / "test.db")

from db import db  # noqa: E402
from web import sc_weekly  # noqa: E402

AS_OF = "2026-08-08"        # a Saturday — the Aug 2-8 week is current + partial


def reset_db():
    path = Path(os.environ["ATTRIBUTION_DB_PATH"])
    for suffix in ("", "-wal", "-shm"):
        p = Path(str(path) + suffix)
        if p.exists():
            p.unlink()
    db.init_db()


def add_post(c, post_id, *, platform="instagram", published_at,
             views="unset", handle="FounderHQ"):
    """One main-handle video post; views: int | None (no metrics row) | 0."""
    c.execute("INSERT INTO content(content_id, origin, title) VALUES(?, 'sprout', ?)",
              ("sprout:" + post_id, "cap " + post_id))
    c.execute(
        "INSERT INTO posts(post_id, content_id, platform, handle, post_format, "
        "permalink, source, published_at) VALUES(?,?,?,?,?,?,?,?)",
        (post_id, "sprout:" + post_id, platform, handle,
         "INSTAGRAM_REEL" if platform == "instagram" else platform.upper() + "_VIDEO",
         f"https://x.test/{post_id}", "sprout", published_at))
    if views != "unset" and views is not None:
        c.execute(
            "INSERT INTO post_metrics(post_id, captured_at, source_system, views) "
            "VALUES(?, '2026-08-08T00:00:00Z', 'sprout', ?)", (post_id, views))


def confirm_pair(c, a, b):
    a, b = sorted((a, b))
    c.execute(
        "INSERT INTO moment_pairs(post_a, post_b, score, signals, provenance, "
        "decision, decided_by, decided_at, created_at) VALUES(?,?,NULL,NULL,"
        "'manual','confirmed','t@t','2026-08-01T00:00:00Z','2026-08-01T00:00:00Z')",
        (a, b))


def run(**kw):
    conn = db.get_connection()
    return sc_weekly.compute_weekly(conn, AS_OF, **kw)


def week_totals(out, ws):
    for w in out["weeks"]:
        if w["week_start"] == ws:
            return w["totals"]
    raise AssertionError(f"week {ws} not in payload")


# ------------------------------------------------ 1. ET week boundary
def test_sunday_utc_is_saturday_et_and_stays_in_the_ending_week():
    reset_db()
    conn = db.get_connection()
    c = conn.cursor()
    # original Monday Jul 13; retry published 2026-07-19T02:00:00Z = SATURDAY
    # Jul 18, 22:00 in New York -> ET day Jul 18 -> week starting Sun Jul 12.
    add_post(c, "orig1", published_at="2026-07-13T12:00:00Z", views=10)
    add_post(c, "retry1", published_at="2026-07-19T02:00:00Z", views=20)
    confirm_pair(c, "orig1", "retry1")
    conn.commit()
    out = run()
    assert len(out["rows"]) == 1, out["rows"]
    row = out["rows"][0]
    assert row["post_id"] == "retry1" and row["position"] == 2
    assert row["day"] == "2026-07-18", (
        f"ET day is {row['day']} — the UTC date prefix leaked back in"
    )
    assert row["week_start"] == "2026-07-12", (
        f"week is {row['week_start']} — a Saturday-night ET publish must not "
        "open the next week"
    )
    assert week_totals(out, "2026-07-12")["total"] == 1
    assert week_totals(out, "2026-07-19")["total"] == 0


def test_current_week_is_flagged_partial():
    reset_db()
    out = run()
    newest = out["weeks"][0]
    assert newest["week_start"] == "2026-08-02" and newest["partial"] is True
    assert all(not w["partial"] for w in out["weeks"][1:])


# ------------------------------------------------ 2. four-outcome integrity
def test_unreported_is_never_a_miss_and_zero_is_unreported():
    reset_db()
    conn = db.get_connection()
    c = conn.cursor()
    base = "2026-07-20T12:00:00Z"
    # chain of 5: retries with NO metrics row / recorded 0 / under / over target
    add_post(c, "a1", published_at="2026-07-19T12:00:00Z", views=5)
    add_post(c, "a2", published_at=base, views=None)              # no metrics row
    add_post(c, "a3", published_at="2026-07-21T12:00:00Z", views=0)   # recorded 0
    add_post(c, "a4", published_at="2026-07-22T12:00:00Z", views=999)  # miss (1M bar)
    add_post(c, "a5", published_at="2026-07-23T12:00:00Z", views=2_000_000)  # hit
    for x, y in (("a1", "a2"), ("a2", "a3"), ("a3", "a4"), ("a4", "a5")):
        confirm_pair(c, x, y)
    conn.commit()
    out = run()
    by_id = {r["post_id"]: r for r in out["rows"]}
    assert by_id["a2"]["outcome"] == "unreported" and by_id["a2"]["zero"] is False
    assert by_id["a3"]["outcome"] == "unreported" and by_id["a3"]["zero"] is True, (
        "a recorded 0 must be unreported (zero-honesty), never a performance"
    )
    assert by_id["a4"]["outcome"] == "miss"
    assert by_id["a5"]["outcome"] == "hit"
    t = week_totals(out, "2026-07-19")
    assert (t["total"], t["hit"], t["miss"], t["unreported"], t["zero"]) == (4, 1, 1, 2, 1)
    assert t["miss"] == 1, "an unreported metric leaked into the miss column"


def test_zero_on_a_no_target_platform_is_unreported_not_vs_prior():
    """Review #3: zero-honesty outranks target-absence — a recorded 0 must
    never reach the vs-prior form as a fake real figure."""
    reset_db()
    conn = db.get_connection()
    c = conn.cursor()
    add_post(c, "z1", platform="threads", published_at="2026-07-13T12:00:00Z", views=1000)
    add_post(c, "z2", platform="threads", published_at="2026-07-20T12:00:00Z", views=0)
    confirm_pair(c, "z1", "z2")
    conn.commit()
    out = run()
    row = out["rows"][0]
    assert row["outcome"] == "unreported" and row["zero"] is True, row
    assert row["stat_sentence"] == "recorded 0 — figure suspect", row["stat_sentence"]


def test_alltime_live_respects_the_liveness_probe():
    """Review #4: 'live' must not be a tautology — a probe-confirmed removed
    post is not live; unprobed posts count live (no fabricated deaths)."""
    reset_db()
    conn = db.get_connection()
    c = conn.cursor()
    add_post(c, "L1", published_at="2026-07-13T12:00:00Z", views=1)
    add_post(c, "L2", published_at="2026-07-20T12:00:00Z", views=2)
    confirm_pair(c, "L1", "L2")
    try:
        # the module's own runtime shape (second_chances.py:489)
        c.execute("CREATE TABLE IF NOT EXISTS media_liveness ("
                  "post_id TEXT PRIMARY KEY, status TEXT NOT NULL, "
                  "checked_at TEXT NOT NULL)")
        c.execute("INSERT INTO media_liveness(post_id, status, checked_at) "
                  "VALUES('L2','removed','2026-08-08T00:00:00Z')")
        conn.commit()
        out = run()
        assert out["alltime"] == {"chances": 1, "live": 0, "hits": 0}, out["alltime"]
    except Exception as e:  # noqa: BLE001 — schema drift on the probe table is a real signal
        raise AssertionError(f"liveness fixture failed: {e}") from e


def test_platform_without_target_is_no_target_not_miss():
    reset_db()
    conn = db.get_connection()
    c = conn.cursor()
    add_post(c, "b1", platform="threads", published_at="2026-07-20T12:00:00Z", views=5)
    add_post(c, "b2", platform="threads", published_at="2026-07-21T12:00:00Z", views=7)
    confirm_pair(c, "b1", "b2")
    conn.commit()
    out = run()
    assert out["rows"][0]["outcome"] == "no_target"
    t = week_totals(out, "2026-07-19")
    assert t["no_target"] == 1 and t["miss"] == 0


# ------------------------------------------------ 3. summary == rows identity
def test_week_totals_are_sums_of_the_same_rows_the_filters_consume():
    reset_db()
    conn = db.get_connection()
    c = conn.cursor()
    add_post(c, "c1", published_at="2026-07-13T12:00:00Z", views=1)
    add_post(c, "c2", published_at="2026-07-20T12:00:00Z", views=2)
    add_post(c, "c3", published_at="2026-07-27T12:00:00Z", views=3)
    add_post(c, "c4", platform="tiktok", published_at="2026-07-28T12:00:00Z", views=4)
    confirm_pair(c, "c1", "c2")
    confirm_pair(c, "c2", "c3")
    confirm_pair(c, "c3", "c4")
    conn.commit()
    out = run()
    assert sum(w["totals"]["total"] for w in out["weeks"]) == len(out["rows"])
    for w in out["weeks"]:
        assert w["totals"]["total"] == sum(
            b["total"] for b in w["positions"].values())
        assert w["totals"]["total"] == sum(
            1 for r in out["rows"] if r["week_start"] == w["week_start"])
    # every row's moment_id resolves to the shared component root
    roots = {r["moment_id"] for r in out["rows"]}
    assert roots == {"c1"}, roots  # lexicographic-min root, same as the cards


def test_a_malformed_published_at_degrades_and_never_500s():
    """Review finding #1: one bad row anywhere in any confirmed chain must
    skip, not take the whole strip down."""
    reset_db()
    conn = db.get_connection()
    c = conn.cursor()
    add_post(c, "m1", published_at="2026-07-13T12:00:00Z", views=1)
    add_post(c, "m2", published_at="2026-07-32T12:00:00Z", views=2)  # day 32
    add_post(c, "m3", published_at="2026-07-21T12:00:00Z", views=3)
    confirm_pair(c, "m1", "m2")
    confirm_pair(c, "m2", "m3")
    conn.commit()
    out = run()          # must not raise
    ids = [r["post_id"] for r in out["rows"]]
    assert "m2" not in ids, "the malformed row must skip, not bucket"
    assert "m3" in ids, "healthy rows in the same chain must survive"
    assert out["rows_filtered"] is False
    assert run(position=2)["rows_filtered"] is True


def test_filters_subset_and_compose():
    reset_db()
    conn = db.get_connection()
    c = conn.cursor()
    add_post(c, "d1", published_at="2026-07-13T12:00:00Z", views=1)
    add_post(c, "d2", published_at="2026-07-20T12:00:00Z", views=2)
    add_post(c, "d3", platform="tiktok", published_at="2026-07-21T12:00:00Z", views=3)
    confirm_pair(c, "d1", "d2")
    confirm_pair(c, "d2", "d3")
    conn.commit()
    full = run()
    assert len(full["rows"]) == 2
    assert [r["post_id"] for r in run(position=3)["rows"]] == ["d3"]
    assert [r["post_id"] for r in run(platform="instagram")["rows"]] == ["d2"]
    assert [r["post_id"] for r in run(outcome="miss")["rows"]] == ["d2", "d3"]
    assert run(position=2, platform="tiktok")["rows"] == []
    # filtering never invents rows in other weeks
    f = run(position=3)
    assert sum(w["totals"]["total"] for w in f["weeks"]) == 1


# --------------------------------------------- 4. redesign: alltime + sentences
def test_alltime_parity_with_rows_and_weeks():
    """The three surfaces (all-time bar, weekly table, rows) must agree on the
    same DB state — asserted, not eyeballed."""
    reset_db()
    conn = db.get_connection()
    c = conn.cursor()
    # in-window chain + an OLD chain outside the 8-week window
    add_post(c, "p1", published_at="2026-07-13T12:00:00Z", views=1)
    add_post(c, "p2", published_at="2026-07-20T12:00:00Z", views=2_000_000)  # hit
    add_post(c, "o1", published_at="2026-01-05T12:00:00Z", views=3)
    add_post(c, "o2", published_at="2026-01-12T12:00:00Z", views=4)
    confirm_pair(c, "p1", "p2")
    confirm_pair(c, "o1", "o2")
    conn.commit()
    out = run()
    assert out["alltime"] == {"chances": 2, "live": 2, "hits": 1}, out["alltime"]
    # weeks cover only the windowed slice; alltime covers everything
    assert sum(w["totals"]["total"] for w in out["weeks"]) == 1
    assert len(out["rows"]) == 1 and out["rows"][0]["post_id"] == "p2"
    # alltime is UNfiltered context — a filter narrows rows, never the bar
    f = run(outcome="miss")
    assert f["alltime"] == out["alltime"]
    assert f["rows"] == []


def test_stat_sentences_table():
    """Raw values -> rendered sentence, every branch, direction rule included."""
    T = sc_weekly.stat_sentence
    table = [
        # outcome, views, target, trial, prior -> sentence (ABSOLUTE numbers,
        # operator 2026-08-09; hits keep the multiple form — stated choice)
        ("miss", 910_000, 1_000_000, False, None, "910K of its 1M goal"),
        ("miss", 131_181, 1_000_000, False, None, "131K of its 1M goal"),
        ("miss", 18_231, 90_000, False, None, "18K of its 90K goal"),
        ("miss", 6_400, 1_000_000, False, None, "6.4K of its 1M goal"),
        ("miss", 400, 1_000_000, False, None, "400 of its 1M goal"),
        ("miss", 1_300_000, 2_000_000, False, None, "1.3M of its 2M goal"),
        # the just-under guard outranks compact display: >=99.5% never reads
        # as the goal reached (999,999 -> never "1M of 1M")
        ("miss", 999_999, 1_000_000, False, None, "just under its 1M goal"),
        ("miss", 995_000, 1_000_000, False, None, "just under its 1M goal"),
        ("miss", 994_000, 1_000_000, False, None, "994K of its 1M goal"),
        # review HIGH: the 90K target's rounding window is wider than the
        # ratio guard — display equality must also fire the just-under form
        ("miss", 89_549, 90_000, False, None, "just under its 90K goal"),
        ("miss", 89_449, 90_000, False, None, "89K of its 90K goal"),
        # _compact promotes 999.5K+ ("1.0M", never "1,000K")
        ("miss", 999_600, 2_000_000, False, None, "1.0M of its 2M goal"),
        ("hit", 640_000, 100_000, True, None, "6.4× its 100K trial bar — hit"),
        ("hit", 2_000_000, 1_000_000, False, None, "2.0× its 1M goal — hit"),
        ("hit", 1_010_000, 1_000_000, False, None, "hit its 1M goal"),
        ("hit", 900_000, 150_000, True, None, "6.0× its 150K trial bar — hit"),
        ("no_target", 3000, None, False, 1000, "3.0× what the last attempt got"),
        ("no_target", 1020, None, False, 1000, "about what the last attempt got"),
        ("no_target", 999, None, False, 1000, "just under what the last attempt got"),
        ("no_target", 40, None, False, 1000, "40 of the last attempt's 1.0K"),
        ("no_target", 41_000, None, False, 120_000, "41K of the last attempt's 120K"),
        # review #2: display collision in vs-prior falls back to EXACT figures
        ("no_target", 1_000_000, None, False, 1_049_999,
         "1,000,000 of the last attempt's 1,049,999"),
        ("no_target", 40, None, False, None, "no target for this platform"),
        ("unreported", None, 1_000_000, False, None, "— views not reported yet"),
        ("unreported", 0, 1_000_000, False, None, "recorded 0 — figure suspect"),
    ]
    for oc, v, tgt, trial, prior, want in table:
        got = T(oc, v, tgt, trial, prior)
        assert got == want, f"{(oc, v, tgt, trial, prior)} -> {got!r}, want {want!r}"
    # direction rule: a sub-1x multiplier must NEVER render
    for oc, v, tgt, trial, prior in [("no_target", 40, None, False, 1000),
                                     ("miss", 910_000, 1_000_000, False, None)]:
        assert "0." not in T(oc, v, tgt, trial, prior).split("×")[0] or "×" not in T(oc, v, tgt, trial, prior)


def test_rows_carry_origin_only_when_populated():
    reset_db()
    conn = db.get_connection()
    c = conn.cursor()
    add_post(c, "q1", published_at="2026-07-13T12:00:00Z", views=1)
    add_post(c, "q2", published_at="2026-07-20T12:00:00Z", views=2)
    confirm_pair(c, "q1", "q2")
    conn.commit()
    out = run()
    assert out["rows"][0]["origin"] is None, "no fabricated origin default"
    # a clickup content row with sc_origin, live-link-merged onto the retry post
    c.execute("INSERT INTO content(content_id, origin, sc_origin) "
              "VALUES('clickup:tk1','clickup','field')")
    c.execute("UPDATE posts SET content_id='clickup:tk1' WHERE post_id='q2'")
    conn.commit()
    out = run()
    assert out["rows"][0]["origin"] == "field"


def test_single_flat_rows_serve_their_vs_target_sentence():
    """Operator decision 2026-08-09 (PR #64 follow-up): single-chance moments
    render their vs-target sentence via the SAME served formatter. Flat rows
    are under-target by construction, so the miss branch is exact."""
    from datetime import date as _date
    from web import api, second_chances as scmod
    reset_db()
    conn = db.get_connection()
    c = conn.cursor()
    add_post(c, "s1", published_at="2026-06-20T12:00:00Z", views=910_000)
    conn.commit()
    conn.create_function("post_key", 1, api.post_key, deterministic=True)
    payload = scmod.compute(conn, _date(2026, 8, 8))
    rows = {r["post_id"]: r for r in payload["rows"]}
    assert rows["s1"]["stat_sentence"] == "910K of its 1M goal", rows["s1"]
    # the near-miss edge holds on the flat path too (the BLOCKER rule)
    c.execute("UPDATE post_metrics SET views = 999999 WHERE post_id='s1'")
    conn.commit()
    payload = scmod.compute(conn, _date(2026, 8, 8))
    rows = {r["post_id"]: r for r in payload["rows"]}
    assert rows["s1"]["stat_sentence"] == "just under its 1M goal", rows["s1"]


def test_floor_note_names_both_gates():
    """The note gates the counts on TWO things. With the queue at zero, the old
    copy ("recent weeks rise as pairs are confirmed") was false: nothing rises
    until the matcher — a manual one-off, not a cron — runs again and PROPOSES
    pairs. Served, never client-computed."""
    from web.sc_weekly import _floor_note

    note = _floor_note(0, "2026-07-30T14:13:30.325871+00:00")
    assert "0 pairs pending review" in note, note
    assert "last matched Jul 30" in note, note
    assert "next matcher run" in note, note
    assert "rise as pairs are confirmed" not in note, (
        "the misleading clause is back — with zero pending, confirmations "
        "cannot raise a week")
    assert "1 pair pending review" in _floor_note(1, "2026-07-30T00:00:00Z")
    assert "249 pairs pending review" in _floor_note(249, "2026-07-30T00:00:00Z")
    # degrades: an absent table must still yield one standing sentence
    for pending, last in ((None, "2026-07-30T00:00:00Z"), (0, None), (None, None)):
        d = _floor_note(pending, last)
        assert d.startswith("Counts include confirmed chains only.")
        assert d.endswith("next matcher run.") and "  " not in d, d


def main() -> int:
    tests = [
        test_sunday_utc_is_saturday_et_and_stays_in_the_ending_week,
        test_current_week_is_flagged_partial,
        test_unreported_is_never_a_miss_and_zero_is_unreported,
        test_platform_without_target_is_no_target_not_miss,
        test_week_totals_are_sums_of_the_same_rows_the_filters_consume,
        test_a_malformed_published_at_degrades_and_never_500s,
        test_filters_subset_and_compose,
        test_alltime_parity_with_rows_and_weeks,
        test_zero_on_a_no_target_platform_is_unreported_not_vs_prior,
        test_alltime_live_respects_the_liveness_probe,
        test_stat_sentences_table,
        test_rows_carry_origin_only_when_populated,
        test_single_flat_rows_serve_their_vs_target_sentence,
    ]
    failed = 0
    for fn in tests:
        try:
            fn()
            print(f"  PASS: {fn.__name__}")
        except AssertionError as exc:
            failed += 1
            print(f"  FAIL: {fn.__name__}: {exc}")
        except Exception as exc:  # noqa: BLE001
            failed += 1
            print(f"  ERROR: {fn.__name__}: {type(exc).__name__}: {exc}")
    print("ALL PASSED" if not failed else f"{failed} TEST(S) FAILED")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())

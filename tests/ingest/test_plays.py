"""Tests for ingest/plays.py (composer) + ingest/freshness.py (Grok gate).

Pins the properties the plays engine must not lose:
  1. EVIDENCE BAR ONLY — every Tier A/B match composes; abstains never do.
  2. STATUS DISCIPLINE — born-fading records aged_out; aging is evaluated only
     against days with a landed report (quiet day ages, missing upload doesn't);
     recomposition never clobbers a manual acted/dismissed or a freshness stamp.
  3. ASSET RANKING — watch-link is the primary path; ticket/Drive are bonus
     rungs; Tier A + Drive outranks Tier B archival at equal momentum.
  4. DRIVER NOTES are platform-matched snapshots or honestly absent.
  5. THE GROK GATE degrades (never blocks), respects the daily budget, and can
     structurally never originate a play.

No network, no pytest. Run directly:
    ./.venv/bin/python tests/ingest/test_plays.py
"""
from __future__ import annotations

import json
import os
import sqlite3
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

_TMP = tempfile.mkdtemp(prefix="plays_test_")
os.environ["ATTRIBUTION_DB_PATH"] = str(Path(_TMP) / "test.db")
os.environ.pop("PLAY_FRESHNESS_CHECK_ENABLED", None)

from ingest import freshness, plays  # noqa: E402

SCHEMA = (ROOT / "db" / "schema.sql").read_text(encoding="utf-8")


def _conn() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    return conn


def _seed_report(conn, report_date: str, items: list[dict]) -> None:
    conn.execute("INSERT OR REPLACE INTO trend_reports "
                 "(report_date, schema_version, quiet_day, briefs_count, trends_count) "
                 "VALUES (?, 1, 0, 0, ?)", (report_date, len(items)))
    for it in items:
        conn.execute(
            "INSERT OR REPLACE INTO trend_report_items "
            "(report_date, trend_id, kind, trend_name, platforms, why_now, momentum,"
            " evidence_links, raw) VALUES (?,?,?,?,?,?,?,?,?)",
            (report_date, it["id"], "trend", it.get("name", it["id"]),
             json.dumps(it.get("platforms", ["x"])), it.get("why_now"),
             it.get("momentum"), json.dumps(it.get("links", [])), "{}"))


def _seed_match(conn, report_date: str, trend_id: str, tier: str = "B",
                packaging: list | None = None) -> None:
    evidence = {
        "channel_material": [{"kind": "passage", "vid": "vid123",
                              "title": "Some FounderHQ Video", "upload_date": "20240101",
                              "year": "2024", "archival": True,
                              "watch_url": "https://www.youtube.com/watch?v=vid123&t=42s",
                              "excerpt": "…anchor here…", "anchor": trend_id,
                              "alias_of": None}],
        "published_packaging": packaging or [],
        "archival_only": True, "coverage_through": "2026-03-31",
    }
    conn.execute(
        "INSERT OR REPLACE INTO trend_corpus_matches "
        "(report_date, trend_id, tier, claim, anchors, evidence, abstain_reason,"
        " coverage_through, matched_at) VALUES (?,?,?,?,?,?,?,?,?)",
        (report_date, trend_id, tier, f'On Founder\'s channel, "{trend_id}" comes up.',
         "[]", json.dumps(evidence), None, "2026-03-31", "2026-07-14T00:00:00Z"))


TICKET_PKG = [{"content_id": "clickup:abc", "hook": "hook", "platform": None,
               "clickup_task_id": "abc", "clickup_url": "https://app.clickup.com/t/abc",
               "source_drive_url": None, "date": None, "has_ticket": True,
               "anchor": "x", "alias_of": None}]
DRIVE_PKG = [{"content_id": "clickup:xyz", "hook": "hook", "platform": None,
              "clickup_task_id": "xyz", "clickup_url": "https://app.clickup.com/t/xyz",
              "source_drive_url": "https://drive.google.com/file/d/FILE/view",
              "date": None, "has_ticket": True, "anchor": "x", "alias_of": None}]


# ------------------------------------------------------------- composition ---
def test_every_ab_match_composes_and_abstains_never_do():
    conn = _conn()
    _seed_report(conn, "2026-07-10", [
        {"id": "t-a", "momentum": "building"},
        {"id": "t-b", "momentum": "spiking"},
        {"id": "t-abstain", "momentum": "spiking"},
    ])
    _seed_match(conn, "2026-07-10", "t-a", "A")
    _seed_match(conn, "2026-07-10", "t-b", "B")
    conn.execute("INSERT INTO trend_corpus_matches (report_date, trend_id, tier,"
                 " abstain_reason) VALUES ('2026-07-10','t-abstain','abstain','no_anchor')")
    plays.compose(conn)
    got = {r["trend_id"]: r["status"] for r in conn.execute("SELECT * FROM plays")}
    assert got == {"t-a": "fresh", "t-b": "fresh"}, got
    print("  ok: A/B matches compose; abstains never do (the evidence bar is the filter)")


def test_asset_paths_watch_primary_bonus_rungs():
    conn = _conn()
    _seed_report(conn, "2026-07-10", [{"id": "t1", "momentum": "building"},
                                      {"id": "t2", "momentum": "building"}])
    _seed_match(conn, "2026-07-10", "t1", "B")                      # watch-link only
    _seed_match(conn, "2026-07-10", "t2", "B", packaging=DRIVE_PKG)  # + ticket + drive
    plays.compose(conn)
    p1 = conn.execute("SELECT * FROM plays WHERE trend_id='t1'").fetchone()
    p2 = conn.execute("SELECT * FROM plays WHERE trend_id='t2'").fetchone()
    assert p1["asset_watch_url"] and p1["asset_watch_url"].startswith("https://www.youtube.com/watch")
    assert p1["asset_clickup_url"] is None and p1["asset_drive_url"] is None
    assert p2["asset_drive_url"] and p2["asset_clickup_url"]
    assert p2["score"] > p1["score"], "bonus rungs must raise the score"
    print("  ok: watch-link is the primary asset path; ticket/Drive are bonus rungs")


def test_score_tier_a_drive_outranks_tier_b_archival():
    s_a_drive = plays.score_play("building", "A", has_ticket=True, has_drive=True)
    s_b_bare = plays.score_play("building", "B", has_ticket=False, has_drive=False)
    assert s_a_drive > s_b_bare, (s_a_drive, s_b_bare)
    # momentum ordering at fixed tier/assets
    assert (plays.score_play("spiking", "B", False, False)
            > plays.score_play("building", "B", False, False)
            > plays.score_play("sustained", "B", False, False)
            > plays.score_play("fading", "B", False, False))
    print("  ok: Tier A + Drive outranks Tier B; momentum orders the rest")


def test_unknown_momentum_is_conservative():
    assert plays.score_play("meteoric?!", "A", False, False) == plays.score_play(
        "sustained", "A", False, False), "unknown momentum ranks like sustained"
    assert "meteoric?!" not in plays.ACT_NOW_MOMENTUM
    print("  ok: unknown momentum values rank conservatively and are never act-now")


def test_born_fading_is_aged_out_and_recorded():
    conn = _conn()
    _seed_report(conn, "2026-07-10", [{"id": "wc", "momentum": "fading"}])
    _seed_match(conn, "2026-07-10", "wc", "A")
    plays.compose(conn)
    p = conn.execute("SELECT * FROM plays").fetchone()
    assert p["status"] == "aged_out" and p["status_reason"] == "born_fading", dict(p)
    assert p["momentum"] == "fading", "momentum-at-creation is recorded verbatim"
    print("  ok: a born-fading trend composes aged_out (recorded, not hidden)")


# ------------------------------------------------------------------ aging ---
def test_aging_dropped_off_feed_and_trend_fading():
    conn = _conn()
    _seed_report(conn, "2026-07-10", [{"id": "keeps", "momentum": "building"},
                                      {"id": "drops", "momentum": "building"},
                                      {"id": "fades", "momentum": "building"}])
    for t in ("keeps", "drops", "fades"):
        _seed_match(conn, "2026-07-10", t, "B")
    plays.compose(conn)
    # next day's report: 'keeps' still building, 'fades' now fading, 'drops' gone
    _seed_report(conn, "2026-07-11", [{"id": "keeps", "momentum": "building"},
                                      {"id": "fades", "momentum": "fading"}])
    plays.compose(conn)
    got = {r["trend_id"]: (r["status"], r["status_reason"])
           for r in conn.execute("SELECT * FROM plays WHERE report_date='2026-07-10'")}
    assert got["keeps"] == ("fresh", None), got
    assert got["drops"] == ("aged_out", "dropped_off_feed"), got
    assert got["fades"] == ("aged_out", "trend_fading"), got
    print("  ok: aging — dropped_off_feed / trend_fading recorded, survivors stay fresh")


def test_quiet_day_ages_but_missing_upload_does_not():
    conn = _conn()
    _seed_report(conn, "2026-07-10", [{"id": "t", "momentum": "building"}])
    _seed_match(conn, "2026-07-10", "t", "B")
    plays.compose(conn)
    assert conn.execute("SELECT status FROM plays").fetchone()[0] == "fresh"
    # missing upload: no new report row -> latest is still 07-10, play stays fresh
    plays.compose(conn)
    assert conn.execute("SELECT status FROM plays").fetchone()[0] == "fresh"
    # quiet day: a REPORT ROW lands with zero trends -> the trend dropped off
    conn.execute("INSERT INTO trend_reports (report_date, schema_version, quiet_day,"
                 " briefs_count, trends_count) VALUES ('2026-07-11', 1, 1, 0, 0)")
    plays.compose(conn)
    p = conn.execute("SELECT status, status_reason FROM plays").fetchone()
    assert (p["status"], p["status_reason"]) == ("aged_out", "dropped_off_feed"), dict(p)
    print("  ok: a quiet day ages plays out; a missing upload does not")


def test_recompose_never_resurrects_an_aged_out_play():
    """An aging-pass verdict is history. When a trend drops off the feed and
    later re-charts, the OLD play stays aged_out — the new report composes its
    own fresh play; the record of the first run's death is never rewritten."""
    conn = _conn()
    _seed_report(conn, "2026-07-10", [{"id": "t", "momentum": "building"}])
    _seed_match(conn, "2026-07-10", "t", "B")
    plays.compose(conn)
    # quiet day -> the 07-10 play ages out (dropped_off_feed)
    conn.execute("INSERT INTO trend_reports (report_date, schema_version, quiet_day,"
                 " briefs_count, trends_count) VALUES ('2026-07-11', 1, 1, 0, 0)")
    plays.compose(conn)
    # the trend RE-CHARTS on 07-12 with a new match
    _seed_report(conn, "2026-07-12", [{"id": "t", "momentum": "building"}])
    _seed_match(conn, "2026-07-12", "t", "B")
    plays.compose(conn)
    got = {r["report_date"]: (r["status"], r["status_reason"]) for r in
           conn.execute("SELECT * FROM plays WHERE trend_id='t'")}
    assert got["2026-07-10"] == ("aged_out", "dropped_off_feed"), got
    assert got["2026-07-12"] == ("fresh", None), got
    print("  ok: recompose never resurrects an aged-out play; the new day gets its own")


def test_manual_mark_follows_a_continuing_trend():
    """The brief renders the LATEST play per trend — so a manual acted/dismissed
    must follow the trend onto its next day's play, or the mark would silently
    vanish and the play would re-enter act-now un-acted."""
    conn = _conn()
    _seed_report(conn, "2026-07-10", [{"id": "t", "momentum": "spiking"}])
    _seed_match(conn, "2026-07-10", "t", "B")
    plays.compose(conn)
    conn.execute("UPDATE plays SET status='acted', status_reason='manual',"
                 " status_by='someone@agency.com', status_at='2026-07-10T18:00:00Z'")
    conn.commit()
    # the same continuing trend charts again the next day
    _seed_report(conn, "2026-07-11", [{"id": "t", "momentum": "spiking"}])
    _seed_match(conn, "2026-07-11", "t", "B")
    plays.compose(conn)
    new = conn.execute("SELECT * FROM plays WHERE report_date='2026-07-11'").fetchone()
    assert new["status"] == "acted" and new["status_by"] == "someone@agency.com", dict(new)
    print("  ok: a manual mark follows its continuing trend onto the next day's play")


def test_aging_runs_even_when_no_matches_exist():
    """run()'s aging duty must not be gated on composition volume: the day the
    matcher yields zero A/B rows, fresh plays whose trends left the feed still
    have to retire — otherwise the act-now strip freezes on stale plays."""
    conn = _conn()
    _seed_report(conn, "2026-07-10", [{"id": "t", "momentum": "building"}])
    _seed_match(conn, "2026-07-10", "t", "B")
    plays.compose(conn)
    # matcher re-runs and (rule change / re-audit) now yields ZERO A/B matches,
    # and a quiet day lands: compose with no matches must still age.
    conn.execute("DELETE FROM trend_corpus_matches")
    conn.execute("INSERT INTO trend_reports (report_date, schema_version, quiet_day,"
                 " briefs_count, trends_count) VALUES ('2026-07-11', 1, 1, 0, 0)")
    plays.compose(conn)
    p = conn.execute("SELECT status, status_reason FROM plays").fetchone()
    assert (p["status"], p["status_reason"]) == ("aged_out", "dropped_off_feed"), dict(p)
    print("  ok: the aging pass runs even when zero A/B matches exist")


def test_recompose_preserves_manual_status_and_freshness():
    conn = _conn()
    _seed_report(conn, "2026-07-10", [{"id": "t", "momentum": "building"}])
    _seed_match(conn, "2026-07-10", "t", "B")
    plays.compose(conn)
    conn.execute("UPDATE plays SET status='acted', status_reason='manual',"
                 " status_by='someone@agency.com', freshness='confirmed',"
                 " freshness_checked_at='2026-07-10T12:00:00Z',"
                 " freshness_evidence='{\"provisional\": true}'")
    conn.commit()
    plays.compose(conn)     # idempotent re-run
    p = conn.execute("SELECT * FROM plays").fetchone()
    assert p["status"] == "acted" and p["status_by"] == "someone@agency.com", dict(p)
    assert p["freshness"] == "confirmed" and p["freshness_evidence"], dict(p)
    print("  ok: recomposition preserves manual statuses and the freshness stamp")


# ---------------------------------------------------------------- drivers ---
def test_driver_note_platform_matched_or_honestly_absent():
    conn = _conn()
    _seed_report(conn, "2026-07-10", [
        {"id": "tk", "momentum": "building", "platforms": ["tiktok", "x"]},
        {"id": "xonly", "momentum": "building", "platforms": ["x"]},
    ])
    _seed_match(conn, "2026-07-10", "tk", "A")
    _seed_match(conn, "2026-07-10", "xonly", "B")
    payload = {"enabled": True, "anchor_date": "2026-07-14", "findings": [
        {"id": "tiktok.posting_hour.afternoon", "platform": "tiktok", "confidence": 2,
         "factor": 1.3, "suggestion": "Try scheduling a few more posts in the "
                                      "12:00–17:59 UTC window on TikTok next week."},
    ]}
    plays.compose(conn, drivers_payload=payload)
    tk = conn.execute("SELECT * FROM plays WHERE trend_id='tk'").fetchone()
    xo = conn.execute("SELECT * FROM plays WHERE trend_id='xonly'").fetchone()
    assert tk["driver_ref"] == "tiktok.posting_hour.afternoon" and tk["driver_note"]
    assert tk["driver_as_of"] == "2026-07-14", "snapshot carries its as-of date"
    assert xo["driver_ref"] is None and xo["driver_note"] is None, (
        "an X-only trend gets NO driver note while X has no findings")
    print("  ok: driver notes are platform-matched snapshots, or honestly absent")


# ----------------------------------------------------------- grok gate ------
def test_freshness_gate_off_by_default_and_degrades():
    conn = _conn()
    _seed_report(conn, "2026-07-10", [{"id": "t", "momentum": "spiking"}])
    _seed_match(conn, "2026-07-10", "t", "B")
    plays.compose(conn)
    out = freshness.check_plays(conn)
    assert out["checked"] == 0, out
    assert conn.execute("SELECT freshness FROM plays").fetchone()[0] == "unchecked"
    print("  ok: freshness gate is OFF by default; plays ship unchecked")


def test_freshness_budget_and_error_degradation():
    conn = _conn()
    _seed_report(conn, "2026-07-10",
                 [{"id": f"t{i}", "momentum": "spiking"} for i in range(3)])
    for i in range(3):
        _seed_match(conn, "2026-07-10", f"t{i}", "B")
    plays.compose(conn)

    os.environ["PLAY_FRESHNESS_CHECK_ENABLED"] = "1"
    os.environ["XAI_API_KEY"] = "test-key"
    calls = {"n": 0}

    def fake_ask(name, key):
        calls["n"] += 1
        if calls["n"] == 1:
            return "confirmed", "still rising", ["https://x.com/g/status/123"]
        raise RuntimeError("api down")

    real = freshness._ask_grok
    freshness._ask_grok = fake_ask
    try:
        out = freshness.check_plays(conn)
    finally:
        freshness._ask_grok = real
        os.environ.pop("PLAY_FRESHNESS_CHECK_ENABLED")
        os.environ.pop("XAI_API_KEY")

    assert out["checked"] == 1 and out["errors"] == 2, out
    states = sorted(r[0] for r in conn.execute("SELECT freshness FROM plays"))
    assert states == ["confirmed", "unchecked", "unchecked"], states
    logged = conn.execute(
        "SELECT COUNT(*), SUM(verdict IS NOT NULL), SUM(cost_usd) "
        "FROM play_freshness_calls").fetchone()
    assert logged[0] == 3 and logged[1] == 1, tuple(logged)  # every call logged
    ev = json.loads(conn.execute("SELECT freshness_evidence FROM plays "
                                 "WHERE freshness='confirmed'").fetchone()[0])
    assert ev["provisional"] is True and ev["examples"], ev
    print("  ok: every Grok call is logged with cost; errors degrade to unchecked")


def test_freshness_retries_errored_plays_from_the_table():
    """Eligibility is derived from the plays table, not from what the composer
    touched this pass — an errored (still-unchecked) play gets retried on the
    NEXT run while budget remains."""
    conn = _conn()
    _seed_report(conn, "2026-07-10", [{"id": "t", "momentum": "spiking"}])
    _seed_match(conn, "2026-07-10", "t", "B")
    plays.compose(conn)
    os.environ["PLAY_FRESHNESS_CHECK_ENABLED"] = "1"
    os.environ["XAI_API_KEY"] = "test-key"
    real = freshness._ask_grok
    try:
        freshness._ask_grok = lambda n, k: (_ for _ in ()).throw(RuntimeError("down"))
        freshness.check_plays(conn)     # errors; play stays unchecked
        freshness._ask_grok = lambda n, k: ("stale", "peaked yesterday", [])
        out = freshness.check_plays(conn)   # NO recompose in between
    finally:
        freshness._ask_grok = real
        os.environ.pop("PLAY_FRESHNESS_CHECK_ENABLED")
        os.environ.pop("XAI_API_KEY")
    assert out["checked"] == 1 and out["stale"] == 1, out
    assert conn.execute("SELECT freshness FROM plays").fetchone()[0] == "stale"
    print("  ok: errored plays are retried from the table on the next run")


def test_freshness_respects_daily_budget_cap():
    conn = _conn()
    ids = [{"id": f"t{i}", "momentum": "spiking"} for i in range(freshness.MAX_CALLS_PER_DAY + 2)]
    _seed_report(conn, "2026-07-10", ids)
    for it in ids:
        _seed_match(conn, "2026-07-10", it["id"], "B")
    plays.compose(conn)

    os.environ["PLAY_FRESHNESS_CHECK_ENABLED"] = "1"
    os.environ["XAI_API_KEY"] = "test-key"
    real = freshness._ask_grok
    freshness._ask_grok = lambda name, key: ("confirmed", "r", [])
    try:
        out = freshness.check_plays(conn)
    finally:
        freshness._ask_grok = real
        os.environ.pop("PLAY_FRESHNESS_CHECK_ENABLED")
        os.environ.pop("XAI_API_KEY")
    assert out["checked"] == freshness.MAX_CALLS_PER_DAY, out
    assert out["skipped"] == 2, out
    print(f"  ok: hard budget holds at {freshness.MAX_CALLS_PER_DAY} calls/day")


def test_grok_can_never_originate_a_play():
    """Structural: the freshness module contains no INSERT into plays — Grok can
    confirm, veto, or enrich an existing play, never create one."""
    src = (ROOT / "ingest" / "freshness.py").read_text(encoding="utf-8")
    import re
    inserts = re.findall(r"INSERT\s+(?:OR\s+\w+\s+)?INTO\s+(\w+)", src, re.I)
    assert inserts == ["play_freshness_calls"], inserts
    assert re.search(r"UPDATE\s+plays", src, re.I), "the gate updates existing plays only"
    print("  ok: structurally, Grok can never originate a play (log-table INSERT only)")


def main() -> int:
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    failed = 0
    print(f"running {len(tests)} plays-engine tests\n")
    for t in tests:
        try:
            t()
        except AssertionError as exc:
            failed += 1
            print(f"  FAIL: {t.__name__}: {exc}")
        except Exception as exc:  # noqa: BLE001
            failed += 1
            print(f"  ERROR: {t.__name__}: {type(exc).__name__}: {exc}")
    print("\n" + "=" * 50)
    print("ALL PASSED" if not failed else f"{failed} TEST(S) FAILED")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())

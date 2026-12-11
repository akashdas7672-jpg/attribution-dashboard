"""Tests for ingest/trend_report.py (Daily Trend Report JSON -> trend_reports/_items).

Proves the drop-dir ingest semantics against a temp DB: the real 2026-07-10
payload lands with all 9 trends verbatim, re-ingesting the same date REPLACES
that day's rows (supersede) while other days accumulate, a trend id recurring
across days builds momentum history, unknown schema_versions and malformed
payloads are refused/skipped honestly, and briefs are tolerated whether empty
or populated. No pytest. Run directly:
    ./.venv/bin/python tests/ingest/test_trend_report.py
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

_TMP = Path(tempfile.mkdtemp(prefix="trend_test_"))
DROP = _TMP / "drop"
DROP.mkdir()
os.environ["ATTRIBUTION_DB_PATH"] = str(_TMP / "t.db")
os.environ["TREND_REPORTS_DIR"] = str(DROP)

from db import db  # noqa: E402
from ingest import trend_report as tr  # noqa: E402

FIXTURE = ROOT / "tests" / "fixtures" / "trend_report_2026-07-10.json"
PAYLOAD = json.loads(FIXTURE.read_text(encoding="utf-8"))


def fresh_payload(**over) -> dict:
    obj = json.loads(FIXTURE.read_text(encoding="utf-8"))
    obj.update(over)
    return obj


def drop_write(name: str, obj) -> None:
    (DROP / name).write_text(json.dumps(obj, ensure_ascii=False), encoding="utf-8")


def wipe_drop() -> None:
    for f in DROP.glob("*"):
        f.unlink()


def q(sql: str, *params):
    conn = db.get_connection()
    try:
        return conn.execute(sql, params).fetchall()
    finally:
        conn.close()


def test_validator_accepts_the_real_payload():
    assert tr.validate_payload(PAYLOAD) == []


def test_validator_refuses_unknown_schema_version_without_guessing():
    for bad in (2, 0, "1", None, True):
        errs = tr.validate_payload(fresh_payload(schema_version=bad))
        assert len(errs) == 1 and "schema_version" in errs[0], (bad, errs)


def test_validator_catches_structural_problems():
    cases = [
        (fresh_payload(report_date="07/10/2026"), "report_date"),
        (fresh_payload(report_date="2026-02-30"), "calendar"),
        (fresh_payload(quiet_day="no"), "quiet_day"),
        (fresh_payload(briefs="none"), "briefs"),
        (fresh_payload(unmatched_trends={"a": 1}), "unmatched_trends"),
    ]
    dup = fresh_payload()
    dup["unmatched_trends"][1]["id"] = dup["unmatched_trends"][0]["id"]
    cases.append((dup, "twice"))
    noid = fresh_payload()
    del noid["unmatched_trends"][0]["id"]
    cases.append((noid, ".id"))
    badplat = fresh_payload()
    badplat["unmatched_trends"][0]["platforms"] = "tiktok"
    cases.append((badplat, "platforms"))
    for obj, needle in cases:
        errs = tr.validate_payload(obj)
        assert errs and any(needle in e for e in errs), (needle, errs)


def test_validator_tolerates_briefs_both_ways():
    assert tr.validate_payload(fresh_payload(briefs=[])) == []
    assert tr.validate_payload(fresh_payload(
        briefs=[{"id": "some-brief", "title": "a future brief", "anchor": {"quote": "x"}}])) == []


def test_ingest_lands_all_nine_trends_verbatim():
    wipe_drop()
    drop_write("trend_report_2026-07-10.json", PAYLOAD)
    assert tr.run(drop_dir=DROP) == 0
    reports = q("SELECT * FROM trend_reports")
    assert len(reports) == 1
    r = reports[0]
    assert (r["report_date"], r["schema_version"], r["quiet_day"],
            r["briefs_count"], r["trends_count"]) == ("2026-07-10", 1, 0, 0, 9)
    rows = q("SELECT * FROM trend_report_items WHERE kind='trend' ORDER BY trend_id")
    assert len(rows) == 9
    by_id = {row["trend_id"]: row for row in rows}
    wc = by_id["world-cup-soccer-2026"]
    assert wc["trend_name"] == "World Cup soccer (knockout stage)"
    assert json.loads(wc["platforms"]) == ["tiktok", "x"]
    assert wc["momentum"] == "fading"
    assert json.loads(wc["evidence_links"])[0] == "https://www.tiktok.com/tag/mexicovsengland"
    # raw survives round-trip with every original field
    assert json.loads(wc["raw"])["why_now"] == wc["why_now"]
    # unicode arrows in why_now survive (payload ships →)
    assert "→" in by_id["catinthehat-animation"]["why_now"]


def test_same_date_reingest_supersedes_not_duplicates():
    smaller = fresh_payload()
    smaller["unmatched_trends"] = smaller["unmatched_trends"][:3]
    smaller["unmatched_trends"][0]["momentum"] = "spiking"  # a same-day correction
    wipe_drop()
    drop_write("trend_report_2026-07-10.json", smaller)
    assert tr.run(drop_dir=DROP) == 0
    assert q("SELECT COUNT(*) c FROM trend_reports")[0]["c"] == 1
    rows = q("SELECT trend_id, momentum FROM trend_report_items WHERE report_date='2026-07-10'")
    assert len(rows) == 3, "the 9-trend day must be REPLACED by the 3-trend re-upload, not merged"
    assert dict(rows)["world-cup-soccer-2026"] == "spiking"
    # restore the full fixture for later tests
    wipe_drop()
    drop_write("trend_report_2026-07-10.json", PAYLOAD)
    assert tr.run(drop_dir=DROP) == 0
    assert q("SELECT COUNT(*) c FROM trend_report_items")[0]["c"] == 9


def test_continuing_trend_accumulates_momentum_history():
    nextday = fresh_payload(report_date="2026-07-11")
    cont = next(t for t in nextday["unmatched_trends"] if t["id"] == "world-cup-soccer-2026")
    cont["momentum"] = "fading"
    cont["why_now"] = "Fourth day; final is Sunday."
    nextday["unmatched_trends"] = [cont, {"id": "brand-new-thing", "trend_name": "Brand new",
                                          "platforms": ["tiktok"], "momentum": "spiking"}]
    drop_write("trend_report_2026-07-11.json", nextday)
    assert tr.run(drop_dir=DROP) == 0
    assert q("SELECT COUNT(*) c FROM trend_reports")[0]["c"] == 2, "days accumulate"
    hist = q("SELECT report_date, why_now FROM trend_report_items "
             "WHERE trend_id='world-cup-soccer-2026' ORDER BY report_date")
    assert [h["report_date"] for h in hist] == ["2026-07-10", "2026-07-11"], (
        "one row per day the trend charts — that IS the momentum history")
    assert hist[0]["why_now"] != hist[1]["why_now"]
    # optional fields really are optional (brand-new-thing has no why_now/evidence_links)
    nb = q("SELECT * FROM trend_report_items WHERE trend_id='brand-new-thing'")[0]
    assert nb["why_now"] is None and json.loads(nb["evidence_links"]) == []


def test_populated_briefs_are_stored_not_fatal():
    withbrief = fresh_payload(report_date="2026-07-12")
    withbrief["unmatched_trends"] = withbrief["unmatched_trends"][:1]
    withbrief["briefs"] = [{"id": "first-brief", "title": "someday", "anchor": {"q": "x"}},
                           {"weird": "no id at all"}]
    drop_write("trend_report_2026-07-12.json", withbrief)
    assert tr.run(drop_dir=DROP) == 0
    rows = q("SELECT trend_id, trend_name, raw FROM trend_report_items "
             "WHERE report_date='2026-07-12' AND kind='brief' ORDER BY trend_id")
    assert len(rows) == 2
    assert rows[1]["trend_id"] == "first-brief" and rows[1]["trend_name"] == "someday"
    assert rows[0]["trend_id"] == "brief-2", "an id-less brief gets a positional id, never dropped"
    assert json.loads(rows[1]["raw"])["anchor"] == {"q": "x"}
    assert q("SELECT briefs_count FROM trend_reports WHERE report_date='2026-07-12'")[0][0] == 2


def test_quiet_day_with_zero_trends_is_a_valid_report():
    quiet = {"schema_version": 1, "report_date": "2026-07-13", "quiet_day": True,
             "briefs": [], "unmatched_trends": []}
    assert tr.validate_payload(quiet) == []
    drop_write("trend_report_2026-07-13.json", quiet)
    assert tr.run(drop_dir=DROP) == 0
    r = q("SELECT quiet_day, trends_count FROM trend_reports WHERE report_date='2026-07-13'")[0]
    assert (r["quiet_day"], r["trends_count"]) == (1, 0)


def test_malformed_and_invalid_files_skip_gracefully():
    before = q("SELECT COUNT(*) c FROM trend_report_items")[0]["c"]
    (DROP / "junk.json").write_text("{not json", encoding="utf-8")
    drop_write("future.json", fresh_payload(schema_version=99, report_date="2026-08-01"))
    assert tr.run(drop_dir=DROP) == 0, "bad files warn + skip; the sweep itself never fails"
    assert q("SELECT COUNT(*) c FROM trend_report_items")[0]["c"] == before
    assert not q("SELECT 1 FROM trend_reports WHERE report_date='2026-08-01'")
    (DROP / "junk.json").unlink()
    (DROP / "future.json").unlink()


def test_missing_drop_dir_is_a_clean_noop():
    assert tr.run(drop_dir=_TMP / "nope") == 0


def main() -> int:
    db.init_db()
    tests = [
        test_validator_accepts_the_real_payload,
        test_validator_refuses_unknown_schema_version_without_guessing,
        test_validator_catches_structural_problems,
        test_validator_tolerates_briefs_both_ways,
        test_ingest_lands_all_nine_trends_verbatim,
        test_same_date_reingest_supersedes_not_duplicates,
        test_continuing_trend_accumulates_momentum_history,
        test_populated_briefs_are_stored_not_fatal,
        test_quiet_day_with_zero_trends_is_a_valid_report,
        test_malformed_and_invalid_files_skip_gracefully,
        test_missing_drop_dir_is_a_clean_noop,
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
    print("\n" + "=" * 52)
    print("ALL PASSED" if not failed else f"{failed} TEST(S) FAILED")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())

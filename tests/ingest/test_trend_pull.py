"""Tests for the daily Drive pull (ingest/trend_pull.py) + its alert() seam.

A fake Drive client (no network) drives the real Slice A machinery underneath
(mirror rows, adapter, scoped sweeps) against a temp DB. Proves: the happy
pull, pre-download idempotency (unchanged listing = zero downloads), the
alert() seam for auth failure / empty folder / newest-file refusal / >2-day
gap, the refused-file memo (no re-download spam on every tick), old-file
refusals staying log-only, is_due's schedule+staleness logic, and dry-run.
No pytest. Run directly:
    ./.venv/bin/python tests/ingest/test_trend_pull.py
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

_TMP = Path(tempfile.mkdtemp(prefix="trend_pull_test_"))
os.environ["ATTRIBUTION_DB_PATH"] = str(_TMP / "t.db")
os.environ["TREND_REPORTS_DIR"] = str(_TMP / "drop")
os.environ["TREND_MIRROR_DIR"] = str(_TMP / "mirror")
os.environ["TREND_THUMBS_DIR"] = str(_TMP / "thumbs")

from db import db  # noqa: E402
from ingest import trend_mirror as tm  # noqa: E402
from ingest import trend_pull as tp  # noqa: E402
from ingest.drive_folder import DriveAuthError, configured  # noqa: E402

# Pop the pipeline triple AFTER the imports: db.py runs load_dotenv() at import
# time, which would RESTORE anything popped earlier if a developer ever puts
# the minted values in .env — and then test_unconfigured would build a REAL
# client and this suite would hit Google from a unit test.
for v in ("GOOGLE_OAUTH_CLIENT_ID", "GOOGLE_OAUTH_CLIENT_SECRET",
          "GOOGLE_OAUTH_REFRESH_TOKEN"):
    os.environ.pop(v, None)

db.init_db()

SAMPLE = json.loads((ROOT / "pulse" / "report-2026-07-13.json").read_text(encoding="utf-8"))


def payload_for(date: str) -> bytes:
    obj = dict(SAMPLE)
    obj["report_date"] = date
    return json.dumps(obj, ensure_ascii=False).encode("utf-8")


class FakeClient:
    def __init__(self, files: list[dict], bodies: dict[str, bytes],
                 fail_auth: bool = False):
        self.files, self.bodies, self.fail_auth = files, bodies, fail_auth
        self.list_calls = 0
        self.download_calls: list[str] = []

    def list_folder(self, folder_id, name_contains=None):
        self.list_calls += 1
        if self.fail_auth:
            raise DriveAuthError("token refresh refused: invalid_grant")
        return list(self.files)

    def download(self, file_id):
        self.download_calls.append(file_id)
        return self.bodies[file_id]


ALERTS: list[tuple[str, str]] = []
_real_alert = tp.alert


def _capture_alert(reason, detail):
    ALERTS.append((reason, detail))
    _real_alert(reason, detail)


tp.alert = _capture_alert
NOW = datetime(2026, 7, 14, 14, 30, tzinfo=timezone.utc)  # past the pull window
fetch_none = lambda url: None  # noqa: E731 — thumbs offline in the suite


def _wipe():
    ALERTS.clear()
    tp._REFUSED_MEMO.clear()
    tp._QUIET_UNTIL = None
    conn = db.get_connection()
    try:
        for t in ("trend_report_items", "trend_reports", "trend_report_mirror"):
            conn.execute(f"DELETE FROM {t}")
        conn.commit()
    finally:
        conn.close()
    for f in (_TMP / "mirror").glob("*.json"):
        f.unlink()
    for f in (_TMP / "drop").glob("*.json"):
        f.unlink()


def test_unconfigured_is_a_clean_noop():
    assert not configured()
    assert tp.main([]) == 0  # CLI without creds: rc 0, nothing to do


def test_happy_pull_lands_both_days():
    _wipe()
    files = [
        {"id": "f13", "name": "report-2026-07-13.json", "modifiedTime": "t13"},
        {"id": "f14", "name": "report-2026-07-14.json", "modifiedTime": "t14"},
    ]
    client = FakeClient(files, {"f13": payload_for("2026-07-13"),
                                "f14": payload_for("2026-07-14")})
    out = tp.pull(client=client, now=NOW, fetch=fetch_none)
    assert not out["alerts"], out
    assert len(out["downloaded"]) == 2 and len(out["ingested"]) == 2
    assert not ALERTS
    conn = db.get_connection()
    try:
        n = conn.execute("SELECT COUNT(*) FROM trend_report_mirror").fetchone()[0]
        items = conn.execute("SELECT COUNT(*) FROM trend_report_items").fetchone()[0]
        assert n == 2 and items > 0, (n, items)
    finally:
        conn.close()

    # second run, unchanged listing: NOTHING downloaded (pre-download skip)
    out2 = tp.pull(client=client, now=NOW, fetch=fetch_none)
    assert not out2["alerts"] and out2["downloaded"] == [] and len(out2["skipped"]) == 2
    assert client.download_calls == ["f13", "f14"]  # no new downloads

    # a CHANGED file re-downloads (correction semantics)
    files[1]["modifiedTime"] = "t14b"
    out3 = tp.pull(client=client, now=NOW, fetch=fetch_none)
    assert out3["downloaded"] == ["report-2026-07-14.json"], out3


def test_auth_failure_alerts_and_keeps_serving():
    _wipe()
    out = tp.pull(client=FakeClient([], {}, fail_auth=True), now=NOW, fetch=fetch_none)
    assert out["alerts"] == ["drive-auth"]
    assert any(r == "drive-auth" and "re-mint" in d for r, d in ALERTS), ALERTS


def test_empty_folder_alerts():
    _wipe()
    out = tp.pull(client=FakeClient([], {}), now=NOW, fetch=fetch_none)
    assert out["alerts"] == ["drive-folder-empty"]


def test_newest_refusal_alerts_and_memoizes():
    _wipe()
    bad = json.dumps({"schema_version": 1, "report_date": "2026-07-14"}).encode()
    files = [
        {"id": "f13", "name": "report-2026-07-13.json", "modifiedTime": "t13"},
        {"id": "f14", "name": "report-2026-07-14.json", "modifiedTime": "t14"},
    ]
    client = FakeClient(files, {"f13": payload_for("2026-07-13"), "f14": bad})
    out = tp.pull(client=client, now=NOW, fetch=fetch_none)
    assert "mirror-refused" in out["alerts"]
    assert len(out["refused"]) == 1 and len(out["ingested"]) == 1  # 7/13 still landed

    # next tick: the refused version is memoized — no re-download, no re-alert
    ALERTS.clear()
    out2 = tp.pull(client=client, now=NOW, fetch=fetch_none)
    assert client.download_calls.count("f14") == 1, client.download_calls
    assert not ALERTS and not out2["alerts"], (ALERTS, out2)
    assert any("refused earlier" in s for s in out2["skipped"]), out2["skipped"]

    # a NEW version of the same file re-attempts
    files[1]["modifiedTime"] = "t14b"
    client.bodies["f14"] = payload_for("2026-07-14")
    out3 = tp.pull(client=client, now=NOW, fetch=fetch_none)
    assert not out3["alerts"] and any(i["report_date"] == "2026-07-14" for i in out3["ingested"])


def test_newest_file_unknown_schema_version_alerts_with_the_real_reason():
    # test_newest_refusal_alerts_and_memoizes (above) proves the alert path
    # fires for a malformed-envelope refusal. A too-high schema_version is a
    # DIFFERENT refusal reason (validate_mirror short-circuits on it before
    # ever reaching the envelope/section checks) — prove it drives the same
    # alert path end-to-end, through pull() itself, not just validate_mirror
    # or ingest_bytes in isolation. Pinned to max(KNOWN_MIRROR_VERSIONS) + 1
    # so this test never needs updating when the ceiling moves again.
    _wipe()
    too_new = max(tm.KNOWN_MIRROR_VERSIONS) + 1
    obj = json.loads(payload_for("2026-07-14"))
    obj["schema_version"] = too_new
    files = [{"id": "f14", "name": "report-2026-07-14.json", "modifiedTime": "t14"}]
    client = FakeClient(files, {"f14": json.dumps(obj).encode("utf-8")})
    out = tp.pull(client=client, now=NOW, fetch=fetch_none)
    assert "mirror-refused" in out["alerts"], out
    assert out["refused"] and out["refused"][0].get("refused_version") == too_new
    assert any(reason == "mirror-refused" and "new schema_version" in detail
               for reason, detail in ALERTS), ALERTS
    conn = db.get_connection()
    try:
        assert conn.execute(
            "SELECT COUNT(*) FROM trend_report_mirror").fetchone()[0] == 0  # never stored
    finally:
        conn.close()


def test_old_file_refusal_is_log_only():
    _wipe()
    bad_old = json.dumps({"nonsense": True}).encode()
    files = [
        {"id": "f13", "name": "report-2026-07-13.json", "modifiedTime": "t13"},
        {"id": "f14", "name": "report-2026-07-14.json", "modifiedTime": "t14"},
    ]
    client = FakeClient(files, {"f13": bad_old, "f14": payload_for("2026-07-14")})
    out = tp.pull(client=client, now=NOW, fetch=fetch_none)
    assert not out["alerts"], out  # an OLD day's refusal never alerts
    assert len(out["refused"]) == 1 and not ALERTS


def test_gap_over_two_days_alerts():
    _wipe()
    files = [{"id": "f10", "name": "report-2026-07-10.json", "modifiedTime": "t10"}]
    client = FakeClient(files, {"f10": payload_for("2026-07-10")})
    out = tp.pull(client=client, now=NOW, fetch=fetch_none)  # newest is 4 days old
    assert "report-gap" in out["alerts"], out
    # ...but the file itself still ingests (keep serving whatever exists)
    assert len(out["ingested"]) == 1


def _seed_mirror_day(conn, date: str) -> None:
    conn.execute(
        "INSERT INTO trend_report_mirror (report_date, schema_version, payload,"
        " quiet_day, payload_hash, ingested_at) VALUES (?,1,'{}',0,'h','now')", (date,))
    conn.commit()


def test_is_due_respects_schedule_store_and_catchup():
    _wipe()
    before = datetime(2026, 7, 14, 13, 30, tzinfo=timezone.utc)   # before 13:45
    after = datetime(2026, 7, 14, 13, 50, tzinfo=timezone.utc)
    # EMPTY store = catch-up: due at ANY hour (files may be waiting in the folder)
    assert tp.is_due(now=before)
    conn = db.get_connection()
    try:
        _seed_mirror_day(conn, "2026-07-13")   # yesterday landed (store starts here —
        assert not tp.is_due(now=before)       # pre-genesis days are not "gaps")
        assert tp.is_due(now=after)            # past pull time, today absent
        _seed_mirror_day(conn, "2026-07-14")
        assert not tp.is_due(now=after)        # today landed -> not due
        conn.execute("DELETE FROM trend_report_mirror")
        conn.commit()
        # CATCH-UP: newest is 2+ days old -> due even before the pull window
        # (the banner calls this stale at any hour; the cron must agree)
        _seed_mirror_day(conn, "2026-07-12")
        assert tp.is_due(now=before)
    finally:
        conn.execute("DELETE FROM trend_report_mirror")
        conn.commit()
        conn.close()


def test_is_due_sees_recent_interior_gap():
    # The 2026-07-19/20 incident: today's report ingested, but a PRIOR day
    # inside the GAP_ALERT_DAYS lookback arrived late upstream and is missing.
    # MAX(report_date) alone is blind to it — is_due must fire at any hour so
    # the next tick's pull sweeps the late backfill in.
    _wipe()
    before = datetime(2026, 7, 14, 9, 0, tzinfo=timezone.utc)   # well before 13:45
    conn = db.get_connection()
    try:
        _seed_mirror_day(conn, "2026-07-12")
        _seed_mirror_day(conn, "2026-07-14")   # today landed, 07-13 missing
        assert tp.is_due(now=before)           # interior gap -> due at any hour
        _seed_mirror_day(conn, "2026-07-13")
        assert not tp.is_due(now=before)       # gap healed -> quiet morning again
        # a gap OLDER than the store's own first day is not a gap: store that
        # begins mid-week must not demand pulls for days it never covered
        conn.execute("DELETE FROM trend_report_mirror WHERE report_date = '2026-07-12'")
        conn.commit()
        # store = {07-13, 07-14}; 07-12 is pre-genesis -> not due
        assert not tp.is_due(now=before)
    finally:
        conn.execute("DELETE FROM trend_report_mirror")
        conn.commit()
        conn.close()


def test_quiet_period_paces_the_scheduler_not_manual_pulls():
    # Outage-day pacing: an unproductive pull (everything current, nothing
    # new upstream) arms the quiet period so ticks stop re-running the chain
    # every 30 minutes; a productive pull clears it. Manual pulls are never
    # gated (the quiet period lives in is_due, which only the scheduler asks).
    _wipe()
    after = datetime(2026, 7, 14, 14, 0, tzinfo=timezone.utc)
    files = [{"id": "f13", "name": "report-2026-07-13.json", "modifiedTime": "t13"}]
    client = FakeClient(files, {"f13": payload_for("2026-07-13")})
    out = tp.pull(client=client, now=after, fetch=fetch_none)   # ingests 7/13
    assert out["ingested"] and tp._QUIET_UNTIL is None          # productive -> no gate

    out2 = tp.pull(client=client, now=after, fetch=fetch_none)  # all-current now
    assert out2["skipped"] and not out2["ingested"]
    assert tp._QUIET_UNTIL is not None                          # armed
    assert not tp.is_due(now=after)                             # scheduler stays quiet…
    later = datetime(2026, 7, 14, 16, 1, tzinfo=timezone.utc)
    assert tp.is_due(now=later)                                 # …until it lapses

    # manual pulls ignore the gate, and a productive one clears it
    files.append({"id": "f14", "name": "report-2026-07-14.json", "modifiedTime": "t14"})
    client.bodies["f14"] = payload_for("2026-07-14")
    out3 = tp.pull(client=client, now=after, fetch=fetch_none)
    assert out3["ingested"] and tp._QUIET_UNTIL is None


def test_quiet_period_never_crosses_the_daily_pull_window():
    # The 2026-07-20 miss: an unproductive CATCH-UP pull at 12:59 armed the
    # full 2h quiet window and swallowed the 13:45 daily pull — the report
    # published at 13:28 sat unpulled until a redeploy reset the process.
    # Quiet armed BEFORE the window must lapse AT the window.
    _wipe()
    morning = datetime(2026, 7, 14, 12, 59, tzinfo=timezone.utc)
    files = [{"id": "f13", "name": "report-2026-07-13.json", "modifiedTime": "t13"}]
    client = FakeClient(files, {"f13": payload_for("2026-07-13")})
    tp.pull(client=client, now=morning, fetch=fetch_none)        # ingests 7/13
    out = tp.pull(client=client, now=morning, fetch=fetch_none)  # all-current -> arms quiet
    assert not out["ingested"] and tp._QUIET_UNTIL is not None
    assert tp._QUIET_UNTIL == datetime(2026, 7, 14, 13, 45, tzinfo=timezone.utc)
    assert not tp.is_due(now=datetime(2026, 7, 14, 13, 30, tzinfo=timezone.utc))
    # at/after the window the gate is gone and today's report is due
    assert tp.is_due(now=datetime(2026, 7, 14, 13, 46, tzinfo=timezone.utc))

    # armed AFTER the window: full pacing (cap is tomorrow's window, far away)
    afternoon = datetime(2026, 7, 14, 14, 13, tzinfo=timezone.utc)
    out2 = tp.pull(client=client, now=afternoon, fetch=fetch_none)
    assert not out2["ingested"]
    assert tp._QUIET_UNTIL == afternoon + timedelta(seconds=tp.QUIET_AFTER_EMPTY_S)


def test_oversized_listing_refused_without_download():
    _wipe()
    files = [{"id": "fbig", "name": "report-2026-07-14.json", "modifiedTime": "t",
              "size": str(tp.DOWNLOAD_MAX_BYTES + 1)}]
    client = FakeClient(files, {"fbig": b"never fetched"})
    out = tp.pull(client=client, now=NOW, fetch=fetch_none)
    assert client.download_calls == []          # never buffered into memory
    assert "mirror-refused" in out["alerts"]
    assert out["refused"] and "exceeds the" in out["refused"][0]["errors"][0]


def test_duplicate_names_use_newest_and_stay_idempotent():
    _wipe()
    files = [
        {"id": "fA", "name": "report-2026-07-14.json", "modifiedTime": "t1"},
        {"id": "fB", "name": "report-2026-07-14.json", "modifiedTime": "t2"},  # newer twin
    ]
    client = FakeClient(files, {"fA": payload_for("2026-07-14"),
                                "fB": payload_for("2026-07-14")})
    out = tp.pull(client=client, now=NOW, fetch=fetch_none)
    assert client.download_calls == ["fB"], client.download_calls  # newest twin only
    assert len(out["ingested"]) == 1
    out2 = tp.pull(client=client, now=NOW, fetch=fetch_none)
    assert out2["downloaded"] == [] and len(out2["skipped"]) == 1  # no eternal re-ingest


def test_refused_correction_never_clobbers_the_good_mirror_file():
    _wipe()
    files = [{"id": "f14", "name": "report-2026-07-14.json", "modifiedTime": "t1"}]
    client = FakeClient(files, {"f14": payload_for("2026-07-14")})
    out = tp.pull(client=client, now=NOW, fetch=fetch_none)
    assert len(out["ingested"]) == 1
    good_on_disk = (_TMP / "mirror" / "report-2026-07-14.json").read_bytes()
    assert json.loads(good_on_disk)["report_date"] == "2026-07-14"

    # upstream re-writes the same file with a BAD envelope (the real 7/16 case)
    files[0]["modifiedTime"] = "t2"
    client.bodies["f14"] = json.dumps({"nonsense": True}).encode()
    out2 = tp.pull(client=client, now=NOW, fetch=fetch_none)
    assert out2["refused"], out2
    # the on-disk mirror still holds the LAST GOOD bytes — the DB-rebuild
    # source of truth is never clobbered by a refused correction
    assert (_TMP / "mirror" / "report-2026-07-14.json").read_bytes() == good_on_disk


def test_dry_run_writes_nothing():
    _wipe()
    files = [{"id": "f14", "name": "report-2026-07-14.json", "modifiedTime": "t14"}]
    client = FakeClient(files, {"f14": payload_for("2026-07-14")})
    out = tp.pull(client=client, now=NOW, dry_run=True, fetch=fetch_none)
    assert not out["alerts"] and client.download_calls == []
    assert not list((_TMP / "mirror").glob("*.json"))
    conn = db.get_connection()
    try:
        assert conn.execute("SELECT COUNT(*) FROM trend_report_mirror").fetchone()[0] == 0
    finally:
        conn.close()


def main() -> int:
    tests = [
        test_unconfigured_is_a_clean_noop,
        test_happy_pull_lands_both_days,
        test_auth_failure_alerts_and_keeps_serving,
        test_empty_folder_alerts,
        test_newest_refusal_alerts_and_memoizes,
        test_newest_file_unknown_schema_version_alerts_with_the_real_reason,
        test_old_file_refusal_is_log_only,
        test_gap_over_two_days_alerts,
        test_is_due_respects_schedule_store_and_catchup,
        test_is_due_sees_recent_interior_gap,
        test_quiet_period_paces_the_scheduler_not_manual_pulls,
        test_quiet_period_never_crosses_the_daily_pull_window,
        test_oversized_listing_refused_without_download,
        test_duplicate_names_use_newest_and_stay_idempotent,
        test_refused_correction_never_clobbers_the_good_mirror_file,
        test_dry_run_writes_nothing,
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

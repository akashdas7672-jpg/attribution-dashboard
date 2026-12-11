"""Tests for the weekly transcript sweep (ingest/transcript_sweep.py).

A fake Drive client (no network) drives the REAL import gate underneath
(check_manifest -> validate -> apply_import -> write_shard) against a temp
index dir. Proves: the happy sweep (shard + sidecars land, coverage advances),
idempotency (second sweep sees no candidates), SHA-before-parse refusal + the
refused-version memo, manifest-shape refusal, auth/empty-folder/gap alerts,
half-pair patience, oversized-listing refusal without download, dry-run
writing nothing, is_due/expected_drop_date schedule logic, and
pending_git_shards. No pytest. Run directly:
    ./.venv/bin/python tests/ingest/test_transcript_sweep.py
"""
from __future__ import annotations

import gzip
import hashlib
import json
import os
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

_TMP = Path(tempfile.mkdtemp(prefix="transcript_sweep_test_"))
os.environ["TITLE_INDEX_DIR"] = str(_TMP / "index")
os.environ["TRANSCRIPT_DROPS_DIR"] = str(_TMP / "drops")

from ingest import transcript_sweep as ts  # noqa: E402
from ingest.drive_folder import DriveAuthError  # noqa: E402
from matcher.trend_corpus import index_store  # noqa: E402

FAILURES = []


def check(name, got, want):
    if got != want:
        FAILURES.append(f"{name}: got {got!r}, want {want!r}")


def check_true(name, cond, note=""):
    if not cond:
        FAILURES.append(f"{name}: {note}")


# --------------------------------------------------------------------------- #
# Fixtures
# --------------------------------------------------------------------------- #
CHANNEL = "UCctXZhXmG-kf3tlIXgVZUlw"
BASE_COVERAGE = "2026-07-06"


def reset_index() -> Path:
    """Fresh index dir with a one-video base shard at BASE_COVERAGE."""
    d = Path(os.environ["TITLE_INDEX_DIR"])
    if d.is_dir():
        for p in d.iterdir():
            p.unlink()
    d.mkdir(parents=True, exist_ok=True)
    with gzip.open(d / "videos.jsonl.gz", "wt", encoding="utf-8") as f:
        f.write(json.dumps(["basevid0001", "Base", "20260101"]) + "\n")
    with gzip.open(d / "passages.jsonl.gz", "wt", encoding="utf-8") as f:
        f.write(json.dumps(["basevid0001", 5, "a base passage of sufficient words"]) + "\n")
    (d / "index_meta.json").write_text(json.dumps({
        "index_version": 2, "coverage_through": BASE_COVERAGE,
        "videos": 1, "passages": 1,
        "shards": {"": {"coverage_through": BASE_COVERAGE,
                        "videos": 1, "passages": 1}}}) + "\n")
    index_store.reset_cache()
    return d


def make_record(vid: str, upload_date: str) -> dict:
    words = [f"word{i}alpha word{i}bravo word{i}charlie" for i in range(14)]
    transcript = " ".join(words) + " closing."
    second_word_off = transcript.index("word4alpha")
    return {"id": vid, "title": f"Video {vid} title", "duration_sec": 90,
            "upload_date": upload_date, "views": 5,
            "url": f"https://www.youtube.com/watch?v={vid}",
            "transcript": transcript,
            "ts": [[0, 0.0], [second_word_off, 12.5]],
            "channel_id": CHANNEL}


def make_drop(date: str, records: list, start: str, sha_override: str = None):
    """(files, bodies) for FakeClient: a manifest + jsonl pair for `date`."""
    body = "".join(json.dumps(r) + "\n" for r in records).encode("utf-8")
    manifest = {
        "schema_version": 1, "run_date": date,
        "date_range": {"start": start, "end": date},
        "channels": [{"channel_id": CHANNEL, "channel_name": "FounderHQ"}],
        "video_count": len(records), "skips": [], "inventory_errors": [],
        "output_sha256": sha_override or hashlib.sha256(body).hexdigest(),
    }
    m_body = json.dumps(manifest).encode("utf-8")
    files = [
        {"id": f"m-{date}", "name": f"manifest-{date}.json",
         "modifiedTime": f"{date}T11:00:00Z", "size": str(len(m_body))},
        {"id": f"j-{date}", "name": f"transcripts-{date}.jsonl",
         "modifiedTime": f"{date}T11:00:00Z", "size": str(len(body))},
    ]
    return files, {f"m-{date}": m_body, f"j-{date}": body}


class FakeClient:
    def __init__(self, files, bodies, fail_auth=False):
        self.files, self.bodies, self.fail_auth = files, bodies, fail_auth
        self.list_calls = 0
        self.download_calls = []

    def list_folder(self, folder_id, name_contains=None):
        self.list_calls += 1
        if self.fail_auth:
            raise DriveAuthError("refresh token dead")
        return list(self.files)

    def download(self, file_id):
        self.download_calls.append(file_id)
        return self.bodies[file_id]


ALERTS = []
_real_alert = ts.alert


def _capture(reason, detail):
    ALERTS.append(reason)
    _real_alert(reason, detail)


ts.alert = _capture

TUESDAY = datetime(2026, 7, 14, 15, 0, tzinfo=timezone.utc)   # after Mon 7/13 drop


def _wipe():
    ALERTS.clear()
    ts._REFUSED_MEMO.clear()
    ts._QUIET_UNTIL = None
    reset_index()
    drops = Path(os.environ["TRANSCRIPT_DROPS_DIR"])
    if drops.is_dir():
        for p in drops.iterdir():
            p.unlink()


# --------------------------------------------------------------------------- #
# Schedule logic
# --------------------------------------------------------------------------- #
def test_expected_drop_date_and_is_due():
    _wipe()
    check("Tue after drop-time -> this Monday",
          ts.expected_drop_date(TUESDAY), "2026-07-13")
    early_monday = datetime(2026, 7, 13, 9, 0, tzinfo=timezone.utc)
    check("Monday BEFORE expected-by -> last Monday",
          ts.expected_drop_date(early_monday), "2026-07-06")
    late_monday = datetime(2026, 7, 13, 13, 30, tzinfo=timezone.utc)
    check("Monday after expected-by -> today",
          ts.expected_drop_date(late_monday), "2026-07-13")
    check_true("due when coverage behind the expected drop", ts.is_due(TUESDAY),
               f"coverage {BASE_COVERAGE} < expected 2026-07-13 must be due")
    check_true("NOT due when coverage reaches the expected drop",
               not ts.is_due(early_monday),
               "coverage 2026-07-06 == expected 2026-07-06 -> no-op")


# --------------------------------------------------------------------------- #
# The happy sweep
# --------------------------------------------------------------------------- #
def test_happy_sweep_lands_shard_and_advances_coverage():
    _wipe()
    recs = [make_record("newvid00001", "20260710"),
            make_record("newvid00002", "20260712")]
    files, bodies = make_drop("2026-07-13", recs, start="2026-07-07")
    client = FakeClient(files, bodies)
    out = ts.sweep(client=client, now=TUESDAY)
    check("no alerts", out["alerts"], [])
    check("one import", len(out["imported"]), 1)
    check("imported key", out["imported"][0]["key"], "20260713")
    check("imported videos", out["imported"][0]["videos"], 2)
    d = Path(os.environ["TITLE_INDEX_DIR"])
    check_true("shard pair on disk", (d / "videos-20260713.jsonl.gz").is_file()
               and (d / "passages-20260713.jsonl.gz").is_file())
    check_true("sidecars on disk", (d / "channels-20260713.json").is_file()
               and (d / "skips-20260713.json").is_file())
    check("coverage advanced", index_store.coverage_through(d), "2026-07-13")
    check("health clean", index_store.shard_health(d), [])
    drops = Path(os.environ["TRANSCRIPT_DROPS_DIR"])
    check_true("drop mirrored", (drops / "transcripts-2026-07-13.jsonl").is_file()
               and (drops / "manifest-2026-07-13.json").is_file())
    meta = json.loads((d / "index_meta.json").read_text())
    check("provenance source", meta["shards"]["20260713"].get("source"),
          "drive-backfill")

    # Second sweep: coverage caught up -> no candidates, nothing downloaded.
    before = list(client.download_calls)
    out2 = ts.sweep(client=client, now=TUESDAY)
    check("second sweep: no candidates", out2["candidates"], [])
    check("second sweep: no new downloads", client.download_calls, before)
    check_true("not due after import", not ts.is_due(TUESDAY))


# --------------------------------------------------------------------------- #
# Refusals + the memo
# --------------------------------------------------------------------------- #
def test_sha_mismatch_refuses_alerts_and_memoizes():
    _wipe()
    files, bodies = make_drop("2026-07-13", [make_record("newvid00003", "20260710")],
                              start="2026-07-07", sha_override="0" * 64)
    client = FakeClient(files, bodies)
    out = ts.sweep(client=client, now=TUESDAY)
    check("refused once", len(out["refused"]), 1)
    check_true("drop-refused alerted", "drop-refused" in ALERTS)
    check_true("nothing imported", not out["imported"])
    check("coverage unchanged", index_store.coverage_through(), BASE_COVERAGE)
    drops = Path(os.environ["TRANSCRIPT_DROPS_DIR"])
    check_true("refused drop NOT mirrored",
               not (drops / "transcripts-2026-07-13.jsonl").exists())
    n = len(client.download_calls)
    ts._QUIET_UNTIL = None
    out2 = ts.sweep(client=client, now=TUESDAY)
    check("memo: no re-download of the refused version", len(client.download_calls), n)
    check_true("memo: skip is named", any("refused earlier" in s for s in out2["skipped"]))
    # A FIXED re-upload (same file ids, NEW modifiedTime, correct sha) re-attempts.
    good_files, good_bodies = make_drop("2026-07-13",
                                        [make_record("newvid00003", "20260710")],
                                        start="2026-07-07")
    for f in good_files:
        f["modifiedTime"] = "2026-07-13T12:00:00Z"
    ts._QUIET_UNTIL = None
    out3 = ts.sweep(client=FakeClient(good_files, good_bodies), now=TUESDAY)
    check("fixed re-upload imports", len(out3["imported"]), 1)


def test_manifest_shape_refusal():
    _wipe()
    files, bodies = make_drop("2026-07-13", [make_record("newvid00004", "20260710")],
                              start="2026-07-07")
    m = json.loads(bodies["m-2026-07-13"])
    m["skips"] = ["barestring"]
    bodies["m-2026-07-13"] = json.dumps(m).encode()
    client = FakeClient(files, bodies)
    out = ts.sweep(client=client, now=TUESDAY)
    check("refused", len(out["refused"]), 1)
    check_true("alerted", "drop-refused" in ALERTS)
    check("manifest-first: jsonl never downloaded on manifest refusal",
          client.download_calls, ["m-2026-07-13"])


def test_manifest_first_means_no_jsonl_download_on_manifest_refusal():
    _wipe()
    files, bodies = make_drop("2026-07-13", [make_record("newvid00005", "20260710")],
                              start="2026-07-07")
    m = json.loads(bodies["m-2026-07-13"])
    del m["output_sha256"]
    bodies["m-2026-07-13"] = json.dumps(m).encode()
    client = FakeClient(files, bodies)
    ts.sweep(client=client, now=TUESDAY)
    check("only the manifest was downloaded", client.download_calls, ["m-2026-07-13"])


# --------------------------------------------------------------------------- #
# Alert seam: auth, empty, gap
# --------------------------------------------------------------------------- #
def test_auth_failure_alerts_and_returns():
    _wipe()
    out = ts.sweep(client=FakeClient([], {}, fail_auth=True), now=TUESDAY)
    check("auth alert", out["alerts"], ["drive-auth"])


def test_empty_folder_alerts():
    _wipe()
    out = ts.sweep(client=FakeClient([], {}), now=TUESDAY)
    check("empty-folder alert", out["alerts"], ["drive-folder-empty"])


def test_gap_alert_when_drop_pipeline_stalls():
    _wipe()
    files, bodies = make_drop("2026-06-29", [make_record("oldvid00001", "20260628")],
                              start="2026-06-23")
    out = ts.sweep(client=FakeClient(files, bodies), now=TUESDAY)
    check_true("drop-gap alerted (newest complete drop 15 days old, coverage behind)",
               "drop-gap" in out["alerts"], f"alerts: {out['alerts']}")


def test_half_pair_waits_without_alert():
    _wipe()
    files, bodies = make_drop("2026-07-13", [make_record("newvid00006", "20260710")],
                              start="2026-07-07")
    only_manifest = [f for f in files if f["name"].startswith("manifest-")]
    out = ts.sweep(client=FakeClient(only_manifest, bodies), now=TUESDAY)
    check("no candidates from a half pair", out["candidates"], [])
    check("no alerts (Larry may be mid-upload)", out["alerts"], [])
    check("fresh half recorded", out["fresh_halves"], ["2026-07-13"])
    check_true("fresh half -> SHORT quiet, not until next Monday",
               ts._QUIET_UNTIL is not None and
               ts._QUIET_UNTIL <= TUESDAY + timedelta(seconds=ts.QUIET_UNSETTLED_S),
               f"quiet until {ts._QUIET_UNTIL}")


def test_settled_folder_quiets_until_next_expected_drop():
    # A drop stamped BEFORE the following Monday (e.g. Friday-run) must not keep
    # the scheduler re-running the whole chain every 2h all week.
    _wipe()
    files, bodies = make_drop("2026-07-06", [make_record("newvid00010", "20260703")],
                              start="2026-07-01")
    out = ts.sweep(client=FakeClient(files, bodies), now=TUESDAY)   # <= coverage
    check("settled: no candidates", out["candidates"], [])
    check("settled: no alerts", out["alerts"], [])
    check("settled: quiet until the NEXT expected drop",
          ts._QUIET_UNTIL, ts.next_expected_after(TUESDAY))


def test_all_known_drop_advances_coverage_without_a_shard():
    _wipe()
    # The drop's only record is already in the base shard (a laptop fetch banked
    # it while its coverage stamp trailed). The gate passes; nothing to import;
    # the honest stamp must still advance or the sweep loops forever.
    rec = make_record("basevid0001", "20260710")
    files, bodies = make_drop("2026-07-13", [rec], start="2026-07-07")
    client = FakeClient(files, bodies)
    out = ts.sweep(client=client, now=TUESDAY)
    check("advanced, not imported", (out["advanced"], out["imported"]),
          (["2026-07-13"], []))
    check("no alerts", out["alerts"], [])
    check("coverage advanced without a shard", index_store.coverage_through(),
          "2026-07-13")
    d = Path(os.environ["TITLE_INDEX_DIR"])
    check_true("no shard files written", not (d / "videos-20260713.jsonl.gz").exists())
    drops = Path(os.environ["TRANSCRIPT_DROPS_DIR"])
    check_true("drop still mirrored", (drops / "manifest-2026-07-13.json").is_file())
    check_true("not due afterwards", not ts.is_due(TUESDAY))


def test_compact_run_date_is_refused_not_absorbed():
    _wipe()
    files, bodies = make_drop("2026-07-13", [make_record("newvid00011", "20260710")],
                              start="2026-07-07")
    m = json.loads(bodies["m-2026-07-13"])
    m["run_date"] = "20260713"          # compact: would brick every ISO comparison
    bodies["m-2026-07-13"] = json.dumps(m).encode()
    out = ts.sweep(client=FakeClient(files, bodies), now=TUESDAY)
    check("refused", len(out["refused"]), 1)
    check_true("named as ISO violation",
               any("ISO" in e for e in out["refused"][0]["errors"]),
               f"errors: {out['refused'][0]['errors']}")
    check("coverage untouched", index_store.coverage_through(), BASE_COVERAGE)


def test_post_commit_inconsistency_is_alerted_not_memoized_as_refusal():
    _wipe()
    d = Path(os.environ["TITLE_INDEX_DIR"])
    # A stale HALF pair from an old crashed import sits in the index dir: the
    # import itself succeeds, then shard_health names the old half — the shard
    # IS live, so this must NOT read as a drop refusal.
    import gzip as _gz
    with _gz.open(d / "videos-20260601.jsonl.gz", "wt", encoding="utf-8") as f:
        f.write(json.dumps(["stalehalf01", "x", "20260601"]) + "\n")
    files, bodies = make_drop("2026-07-13", [make_record("newvid00012", "20260710")],
                              start="2026-07-07")
    out = ts.sweep(client=FakeClient(files, bodies), now=TUESDAY)
    check_true("import-inconsistent alerted", "import-inconsistent" in out["alerts"],
               f"alerts: {out['alerts']}")
    check("NOT recorded as refused", out["refused"], [])
    check_true("shard IS live", (d / "videos-20260713.jsonl.gz").is_file())
    drops = Path(os.environ["TRANSCRIPT_DROPS_DIR"])
    check_true("drop mirrored anyway (it IS ingested)",
               (drops / "transcripts-2026-07-13.jsonl").is_file())
    check_true("drop version NOT memoized as refused",
               "j-2026-07-13" not in ts._REFUSED_MEMO)


def test_systemexit_from_import_machinery_is_contained():
    _wipe()
    d = Path(os.environ["TITLE_INDEX_DIR"])
    # Occupied shard key (e.g. a previous partial state): write_shard's
    # assert_shard_free refuses via SystemExit — which must NOT escape sweep()
    # (it would pass syncjob's `except Exception` and wedge the sync forever).
    import gzip as _gz
    for name in ("videos-20260713.jsonl.gz", "passages-20260713.jsonl.gz"):
        with _gz.open(d / name, "wt", encoding="utf-8") as f:
            f.write(json.dumps(["occupier01", "x", "20260712"]
                               if name.startswith("videos") else
                               ["occupier01", 1, "occupying passage"]) + "\n")
    files, bodies = make_drop("2026-07-13", [make_record("newvid00013", "20260710")],
                              start="2026-07-07")
    try:
        out = ts.sweep(client=FakeClient(files, bodies), now=TUESDAY)
    except BaseException as exc:  # noqa: BLE001
        FAILURES.append(f"SystemExit containment: sweep raised {exc!r}")
        return
    check_true("index-state alerted", "index-state" in out["alerts"],
               f"alerts: {out['alerts']}")
    check("nothing imported", out["imported"], [])


# --------------------------------------------------------------------------- #
# Caps + dry-run
# --------------------------------------------------------------------------- #
def test_oversized_listing_refused_without_download():
    _wipe()
    files, bodies = make_drop("2026-07-13", [make_record("newvid00007", "20260710")],
                              start="2026-07-07")
    for f in files:
        if f["name"].endswith(".jsonl"):
            f["size"] = str(10 ** 9)
    client = FakeClient(files, bodies)
    out = ts.sweep(client=client, now=TUESDAY)
    check("refused", len(out["refused"]), 1)
    check("nothing downloaded", client.download_calls, [])


def test_dry_run_writes_nothing():
    _wipe()
    files, bodies = make_drop("2026-07-13", [make_record("newvid00008", "20260710")],
                              start="2026-07-07")
    client = FakeClient(files, bodies)
    out = ts.sweep(client=client, dry_run=True, now=TUESDAY)
    check("candidates seen", out["candidates"], ["2026-07-13"])
    check("nothing downloaded", client.download_calls, [])
    check("coverage unchanged", index_store.coverage_through(), BASE_COVERAGE)
    check_true("dry-run does not arm the quiet period", ts._QUIET_UNTIL is None)


def test_pending_git_shards_names_volume_only_keys():
    _wipe()
    files, bodies = make_drop("2026-07-13", [make_record("newvid00009", "20260710")],
                              start="2026-07-07")
    ts.sweep(client=FakeClient(files, bodies), now=TUESDAY)
    check("swept shard is pending git", ts.pending_git_shards(), ["20260713"])
    status = ts.sweep_status()
    check("status carries coverage", status["coverage_through"], "2026-07-13")
    check("status carries pending", status["pending_git_shards"], ["20260713"])


def main() -> int:
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
    if FAILURES:
        print(f"FAIL ({len(FAILURES)}):")
        for f in FAILURES:
            print("  -", f)
        return 1
    print("OK — sweep: schedule, happy path + idempotency, SHA/manifest refusals + "
          "memo, alert seam, caps, dry-run, pending-git status")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

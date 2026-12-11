"""Ticket-side video duration from Drive — and the NULL-is-not-zero contract.

The signal only helps if three things hold, so all three are pinned here:

  * Drive returns `durationMillis` as a STRING. Read naively, the matcher gets a
    `str`, `duration_bonus` degrades it to 0.0, and the signal looks wired while
    never firing. Converted once, at the boundary.
  * A missing / zero / unparseable duration is None — NO EVIDENCE — never 0.0.
    Two unknown-duration clips must not read as a perfect length match.
  * A ticket with no video is STAMPED as probed. Without that, a JPEG asset is
    re-probed every run forever and the pass never converges.

No network — `drive.resolve_file_meta` is monkeypatched. No pytest.

    python3 tests/ingest/test_drive_durations.py
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

_TMP = tempfile.mkdtemp(prefix="drive_dur_test_")
os.environ["ATTRIBUTION_DB_PATH"] = str(Path(_TMP) / "test.db")
os.environ["DRIVE_DURATIONS_ENABLED"] = "1"

from db import db  # noqa: E402
from ingest import drive, drive_durations as dd  # noqa: E402
from web import duration as duration_rule  # noqa: E402

FAILED = 0


def check(name, got, want):
    global FAILED
    ok = got == want
    if not ok:
        FAILED += 1
    print(f"  {'ok' if ok else 'FAIL'}: {name}" + ("" if ok else f" — got {got!r}, want {want!r}"))


print("the boundary conversion — Drive hands us a STRING:")
check("a real duration becomes float SECONDS", duration_rule.from_millis("42137"), 42.137)
check("...and an int works too", duration_rule.from_millis(42137), 42.137)
check("absent is None", duration_rule.from_millis(None), None)
check("empty is None", duration_rule.from_millis(""), None)
check("ZERO is None, not 0.0 — a real clip is never zero seconds, so a zero is\n"
      "        Drive saying it does not know. 0.0 would make two unknown clips look\n"
      "        like a perfect length match",
      duration_rule.from_millis("0"), None)
check("negative is None", duration_rule.from_millis(-5), None)
check("garbage is None, not an exception", duration_rule.from_millis("about a minute"), None)
check("the request actually ASKS for the field",
      "videoMediaMetadata(durationMillis" in drive.DRIVE_FIELDS, True)
check("a blank result carries the key, so consumers never KeyError",
      "duration_secs" in drive._blank_result(None, configured=False), True)
check("...and it is None there", drive._blank_result(None, configured=False)["duration_secs"], None)


# ── fixture ────────────────────────────────────────────────────────────────
db.init_db()
c = db.get_connection()
# Real Drive ids are >=10 chars (ingest/drive._DRIVE_ID_RE) — a short fake id
# silently extracts as None, which is itself worth knowing.
ID_VID = "1AAAAAAAAAAAAAAAAAAAAAAAAAAAVID"
ID_IMG = "1BBBBBBBBBBBBBBBBBBBBBBBBBBBIMG"
ID_ERR = "1CCCCCCCCCCCCCCCCCCCCCCCCCCCERR"
ROWS = [
    ("vid1", f"https://drive.google.com/file/d/{ID_VID}/view"),   # a video
    ("img1", f"https://drive.google.com/file/d/{ID_IMG}/view"),   # a still — no duration
    ("err1", f"https://drive.google.com/file/d/{ID_ERR}/view"),   # Drive errors
    ("none1", None),                                             # no Drive link at all
    ("other", "https://dropbox.com/x"),                          # not Drive
]
for cid, url in ROWS:
    c.execute("INSERT INTO content(content_id, origin, source_drive_url, date_done) "
              "VALUES(?,'clickup',?,'2026-05-20')", (cid, url))
# A ticket whose asset is a BARE FILE ID with no url — the population the
# URL-only query could never see, and the reason duration was present on 1 of
# 1,224 tickets on production.
c.execute("INSERT INTO content(content_id, origin, primary_asset_file_id, date_done) "
          "VALUES('fid1','clickup',?,'2026-05-20')", (ID_VID,))
c.commit()

FAKE = {
    ID_VID: {"duration_secs": 42.137, "error": None},
    ID_IMG: {"duration_secs": None, "error": None},
    ID_ERR: {"duration_secs": None, "error": "Drive lookup failed: boom"},
}


# The pass probes BY FILE ID now, not by URL: a ticket's asset is just as often a
# bare id in primary_asset_file_id / source_drive_file_id, and the old URL-only
# query never saw those at all.
def fake_by_id(file_id, timeout=20):
    hit = FAKE.get(file_id)
    if hit is None:
        return {"secs": None, "mime": None, "error": "http_404"}
    return {"secs": hit["duration_secs"], "mime": hit.get("mime"),
            "error": hit["error"]}


def fake_resolve(url, timeout=20):
    fid = drive.extract_file_id(url)
    base = drive._blank_result(url, configured=True)
    base.update(FAKE.get(fid, {}))
    return base


drive.resolve_file_meta = fake_resolve
dd.drive.resolve_file_meta = fake_resolve
drive.get_file_duration_secs = fake_by_id
dd.drive.get_file_duration_secs = fake_by_id
dd.drive.drive_available = lambda: True
dd.REQUEST_DELAY_S = 0

print()
print("selection — only Drive-linked tickets, only unprobed ones:")
todo = {r["content_id"] for r in dd.pending(c)}
check("Drive-linked tickets are queued", todo, {"vid1", "img1", "err1", "fid1"})
# `fid1` has NO url — only a primary_asset_file_id. The URL-only query could not
# see it, which is the coverage hole this widening closes.
check("a BARE FILE ID ticket is queued too", "fid1" in todo, True)
check("a ticket with no Drive link is not", "none1" in todo, False)
check("a non-Drive URL is not", "other" in todo, False)
c.close()

print()
print("a dry run touches nothing:")
before = dd.run(dry_run=True)
check("it reports the backlog size", before["pending"], 4)
check("...and probes nothing", before["probed"], 0)
c = db.get_connection()
check("...and writes nothing",
      c.execute("SELECT COUNT(*) FROM content WHERE drive_probed_at IS NOT NULL").fetchone()[0], 0)
c.close()

print()
print("the real pass:")
stats = dd.run()
check("all four probed", stats["probed"], 4)
check("two carried a duration", stats["with_duration"], 2)   # vid1 by url, fid1 by id
check("one did not", stats["no_duration"], 1)
check("one errored", stats["errors"], 1)

c = db.get_connection()
got = {r[0]: (r[1], r[2]) for r in c.execute(
    "SELECT content_id, drive_duration_secs, drive_probed_at FROM content")}
check("the video's runtime landed as seconds", got["vid1"][0], 42.137)
check("the still has NULL duration — no evidence, not zero", got["img1"][0], None)
check("...but IS stamped, so a JPEG is never re-probed forever",
      got["img1"][1] is not None, True)
check("the ERRORED ticket is NOT stamped — a transient Drive failure must not\n"
      "        exclude a real video from the next pass",
      got["err1"][1], None)
check("a ticket with no Drive link was never touched", got["none1"], (None, None))

print()
print("convergence — a second pass only retries what deserves retrying:")
todo2 = {r["content_id"] for r in dd.pending(c)}
check("the still is skipped (stamped, inside the recheck window)", "img1" in todo2, False)
check("the video is skipped (it has a duration)", "vid1" in todo2, False)
check("the error IS retried", todo2, {"err1"})
c.close()

print()
print("gating:")
os.environ.pop("DRIVE_DURATIONS_ENABLED", None)
check("unset -> disabled", dd.enabled(), False)
check("...and a real run is a no-op with a stated reason",
      dd.run()["skipped"], "DRIVE_DURATIONS_ENABLED is not set")
check("but a DRY run is never blocked — measuring the backlog is how you decide",
      dd.run(dry_run=True)["skipped"], None)
os.environ["DRIVE_DURATIONS_ENABLED"] = "1"
dd.drive.drive_available = lambda: False
check("an unconfigured Drive is a clean skip, not a failed source",
      dd.run()["skipped"], "Drive is not configured")

print()
print("FAILED" if FAILED else "PASS", f"({FAILED} failure(s))" if FAILED else "")
sys.exit(1 if FAILED else 0)

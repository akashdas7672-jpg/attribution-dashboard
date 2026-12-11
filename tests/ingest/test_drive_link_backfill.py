"""The Drive-link backfill must only ever FILL a gap, never change an answer.

It writes to content.source_drive_url for tickets whose link is already in
ClickUp but was never stored (web/syncjob.py runs the ingest with
skip_drive_resolve=True). That makes it a write path over human-visible data, so
the properties that matter are not "does it work" but "what can it damage":

  * a ticket that ALREADY has a link must be untouched — including one a human
    corrected by hand;
  * text-format tickets are out of scope by default (no creative by design);
  * a checkpoint from a DIFFERENT config must not be inherited, or a resume
    silently reports work it never did under these parameters;
  * one failing task must not abort the run.

No network, no pytest.

    ./.venv/bin/python tests/ingest/test_drive_link_backfill.py
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

TMP = Path(tempfile.mkdtemp(prefix="dlbf_"))
os.environ["ATTRIBUTION_DB_PATH"] = str(TMP / "t.db")
os.environ["USAGE_DB_PATH"] = str(TMP / "usage.db")
os.environ["CLICKUP_API_TOKEN"] = "fake-token"

from db import db  # noqa: E402
from ingest import clickup  # noqa: E402
from ingest import drive_link_backfill as BF  # noqa: E402

FAILED = 0
CP = str(TMP / "cp.json")


def check(name, got, want):
    global FAILED
    ok = got == want
    if not ok:
        FAILED += 1
    print(f"  {'ok' if ok else 'FAIL'}: {name}" + ("" if ok else f" — got {got!r}, want {want!r}"))


class FakeClient:
    def __init__(self, *a, **k):
        self.calls = []

    def get_task(self, tid):
        self.calls.append(tid)
        if tid == "BOOM":
            raise RuntimeError("clickup exploded")
        return {"id": tid}


RESOLVED = {
    "T_RTP": ("https://drive.google.com/file/d/RTP/view", "field"),
    "T_NULL": ("https://drive.google.com/file/d/AAA/view", "field"),
    "T_HAS": ("https://drive.google.com/file/d/NEW/view", "field"),
    "T_TEXT": ("https://drive.google.com/file/d/TXT/view", "field"),
    "T_NONE": (None, None),
    "BOOM": (None, None),
}
clickup.ClickUpClient = FakeClient  # noqa: S3827
clickup.resolve_drive_link = lambda task, client: RESOLVED[task["id"]]

db.init_db()
c = db.get_connection()


def ticket(cid, tid, fmt="reel", url=None, status="complete", platform="instagram"):
    c.execute(
        "INSERT INTO content(content_id, origin, pipeline, clickup_status, title, "
        "title_format, platform, date_done, clickup_task_id, source_drive_url) "
        "VALUES(?,'clickup','main',?,?,?,?,'2026-06-01',?,?)",
        (cid, status, cid, fmt, platform, tid, url))


def link_a_post(cid):
    """A human-confirmed post on the ticket — makes it finished work."""
    c.execute(
        "INSERT INTO posts(post_id, content_id, platform, permalink, source) "
        "VALUES(?,?, 'instagram', ?, 'clickup')",
        (f"p_{cid}", cid, f"https://instagram.com/p/{cid}/"))


HUMAN = "https://drive.google.com/file/d/HUMAN_CORRECTED/view"
ticket("c_null", "T_NULL")
ticket("c_has", "T_HAS", url=HUMAN)
ticket("c_text", "T_TEXT", fmt="text")
ticket("c_none", "T_NONE")
ticket("c_boom", "BOOM")
# OUT OF SCOPE, and each for a different reason (operator, 2026-10-01): the
# population is complete + ready to post, UNLINKED only.
ticket("c_wip", "T_NULL", status="in progress")
ticket("c_linked", "T_NULL")
link_a_post("c_linked")
ticket("c_rtp", "T_RTP", status="ready to post")
c.commit()

print("the backfill fills gaps and refuses to overwrite")
out = BF.run(scope="corpus", chunk_size=2, checkpoint=CP, resume=False)
get = lambda cid: c.execute(  # noqa: E731
    "SELECT source_drive_url, drive_link_source FROM content WHERE content_id=?",
    (cid,)).fetchone()

check("the NULL ticket was filled", get("c_null")[0],
      "https://drive.google.com/file/d/AAA/view")
check("...and its provenance recorded", get("c_null")[1], "field")
check("A HUMAN'S LINK IS NOT OVERWRITTEN", get("c_has")[0], HUMAN)
# Defence in depth, and worth pinning separately: the ticket with a link is not
# merely spared by the guarded UPDATE, it is never SELECTED as a target at all,
# so the backfill does not even spend a ClickUp call looking at it.
check("...because it was never a target", out["targets"], 4)

print("the population is the matcher's own: complete + ready to post, UNLINKED")
check("an in-progress ticket is out of scope", get("c_wip")[0], None)
check("A TICKET A HUMAN ALREADY LINKED IS NEVER TOUCHED", get("c_linked")[0], None)
check("a ready-to-post ticket IS in scope", get("c_rtp")[0],
      "https://drive.google.com/file/d/RTP/view")
check("a ticket with no link in ClickUp stays NULL", get("c_none")[0], None)
check("text-format tickets are out of scope", get("c_text")[0], None)

print("the run is honest about what it did")
check("written counts only real fills", out["written"], 2)
check("nothing reached the UPDATE guard — the query already excluded it",
      out["skipped_nonnull"], 0)
check("no-link tickets counted", out["no_link"], 1)
check("a failing task is counted, not fatal", out["errors"], 1)
check("provenance tallied", out["by_source"], {"field": 2})

print("a config change must not inherit a checkpoint")
out2 = BF.run(scope="corpus", chunk_size=2, checkpoint=CP, resume=True)
check("same config resumes and redoes nothing", out2["written"], 2)
out3 = BF.run(scope="corpus", chunk_size=7, checkpoint=CP, resume=True)
# Only c_none and c_boom are still NULL by now, so a clean start means measuring
# BOTH of them again rather than inheriting the previous config's "done" set.
check("a different chunk_size starts clean", out3["measured_total"], 2)

print("dry run writes nothing")
c.execute("UPDATE content SET source_drive_url=NULL WHERE content_id='c_null'")
c.commit()
BF.run(scope="corpus", chunk_size=2, checkpoint=str(TMP / "cp2.json"),
       resume=False, dry_run=True)
check("dry run left the DB alone", get("c_null")[0], None)

print("FAIL" if FAILED else "PASS")
sys.exit(1 if FAILED else 0)

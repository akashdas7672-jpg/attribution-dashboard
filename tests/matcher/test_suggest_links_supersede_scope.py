"""A run may only retire a belief it actually re-evaluated.

On 2026-09-30 a bounded real pass — `run(dry_run=False, limit=100)` over a due
set of roughly 944 tickets — superseded 207 pending rows across 59 tickets it
NEVER SCORED. Six of them carried p_approve at or above tau (0.950, 0.949,
0.937, 0.924, 0.894) and were the strongest items in the review queue.
Re-scanning one immediately afterwards returned admitted=25, best p_approve
0.9391: the matcher believed it the whole time and had simply never been asked.

The cause was that `stale` swept EVERY pending row in the table:

    fresh = {r["suggestion_id"] for r in rows} | keep_ids
    stale = [every pending suggestion_id not in fresh]

`keep_ids` protects only tickets skipped as FRESH. `limit` truncates `orphans`
AFTER that, so due-but-truncated tickets fell through both — as would every
ticket outside a scope-restricted run (statuses=("complete",) while `ready to
post` rows sit pending).

"Not re-proposed" and "not looked at" are different things, and the whole gap
between them was being marked as a belief the matcher had abandoned.

Pinned here:
  * a limited run leaves untouched tickets' pending rows ALONE;
  * a scope-restricted run does not reach out-of-scope tickets' rows;
  * a ticket the run DID score, which no longer proposes a post, still has that
    row superseded — the feature itself must keep working;
  * human decisions are never touched, at any limit.

No network (A.I.R. is stubbed), no pytest.

    .venv/bin/python tests/matcher/test_suggest_links_supersede_scope.py
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

os.environ["ATTRIBUTION_DB_PATH"] = str(Path(tempfile.mkdtemp(prefix="sugg_scope_")) / "t.db")
os.environ["SUGGEST_LINKS_ENABLED"] = "1"

from db import db  # noqa: E402
import datetime as _dtmod  # noqa: E402
from matcher import suggest_links as SL  # noqa: E402
from tests.matcher import fake_air  # noqa: E402

fake_air.install()
FAILED = 0


def check(name, got, want):
    global FAILED
    ok = got == want
    if not ok:
        FAILED += 1
    print(f"  {'ok' if ok else 'FAIL'}: {name}" + ("" if ok else f" — got {got!r}, want {want!r}"))


db.init_db()
c = db.get_connection()


def ticket(cid, status="complete", hook=None, date_done="2026-05-20"):
    hook = hook or f"a distinctive hook for {cid} that the matcher can read"
    c.execute(
        "INSERT INTO content(content_id, origin, pipeline, clickup_status, title, title_hook, "
        "platform, title_format, date_done, went_live_at) "
        "VALUES(?,'clickup','main',?,?,?,'instagram','reel',?,?)",
        (cid, status, hook, hook, date_done, date_done + "T14:00:00+00:00"))


# A proposal must be FRESH relative to the day the test runs, never a fixed date.
# This was '2026-09-24T00:00:00Z', which was inside RESCORE_AFTER_DAYS (7) when it
# was written and fell outside it on 2026-10-01 -- at which point every fixture row
# read as stale, nothing was "skipped as fresh", and the two freshness assertions
# below failed for good. A hardcoded timestamp in a window-relative test is a
# dormant time bomb: it does not fail when it is wrong, it fails on a calendar date.
_FRESHLY_PROPOSED = (
    _dtmod.datetime.now(_dtmod.timezone.utc) - _dtmod.timedelta(days=1)
).isoformat().replace("+00:00", "Z")


def pending(cid, post_id, score=0.91, band="suggested", status="pending"):
    c.execute(
        "INSERT INTO link_suggestions(suggestion_id, content_id, post_id, permalink, score, band, "
        "rank, status, proposed_at) VALUES(?,?,?,?,?,?,0,?,?)",
        (f"{cid}::{post_id}", cid, post_id, f"https://instagram.com/p/{post_id}/",
         score, band, status, _FRESHLY_PROPOSED))


def status_of(cid):
    return sorted(r[0] for r in c.execute(
        "SELECT status FROM link_suggestions WHERE content_id = ?", (cid,)))


# Two in-scope tickets with existing pending proposals, and one out-of-scope.
for i in range(6):
    ticket(f"c_{i}")
    pending(f"c_{i}", f"air:IG:p{i}")
ticket("rtp_1", status="ready to post")
pending("rtp_1", "air:IG:prtp")
c.commit()

before_total = c.execute("SELECT COUNT(*) FROM link_suggestions WHERE status='pending'").fetchone()[0]
check("setup: 7 pending rows", before_total, 7)

print("a LIMITED run must not retire tickets it never scored")
SL.run(dry_run=False, statuses=("complete",), limit=1)
survivors = c.execute(
    "SELECT COUNT(*) FROM link_suggestions WHERE status='pending'").fetchone()[0]
superseded = c.execute(
    "SELECT COUNT(*) FROM link_suggestions WHERE status='superseded'").fetchone()[0]
# At most the ONE ticket the limit allowed can have been retired.
check("at most 1 ticket's rows retired by a limit=1 run", superseded <= 1, True)
check("the other tickets keep their proposals", survivors >= 6, True)

print("the production shape: DUE-but-truncated tickets keep their proposals")
# The 2026-09-30 incident exactly: many tickets are DUE (so keep_ids does not
# protect them), `limit` scores only a few, and the rest must survive. A recent
# date_done is what made them due in production too.
import datetime as _d
_rec = (_d.date.today() - _d.timedelta(days=3)).isoformat()
for i in range(4):
    cid = f"due_{i}"
    ticket(cid, date_done=_rec)
    pending(cid, f"air:IG:d{i}", score=0.95)
c.commit()
due_before = c.execute("SELECT COUNT(*) FROM link_suggestions WHERE content_id LIKE 'due_%' "
                       "AND status='pending'").fetchone()[0]
SL.run(dry_run=False, statuses=("complete",), limit=1)
due_after = c.execute("SELECT COUNT(*) FROM link_suggestions WHERE content_id LIKE 'due_%' "
                      "AND status='pending'").fetchone()[0]
# limit=1 can legitimately retire at most one ticket's rows; the rest are untouched.
check("4 due tickets, limit=1 -> at most 1 retired",
      due_before - due_after <= 1, True)
check("...so the rest keep their above-tau proposals", due_after >= 3, True)

print("a SCOPE-restricted run must not reach out-of-scope tickets")
check("the `ready to post` ticket's row is untouched", status_of("rtp_1"), ["pending"])

print("human decisions are never touched")
c.execute("UPDATE link_suggestions SET status='affirmed' WHERE content_id='c_5'")
c.commit()
SL.run(dry_run=False, statuses=("complete",), limit=2)
check("an affirmed row stays affirmed", status_of("c_5"), ["affirmed"])

print("the feature still works: a SCORED ticket that loses its post is retired")
# c_0 is first in content_id order, so a limit=1 run reaches exactly it — but it
# must be DUE, not skipped as fresh, or the fix (correctly) spares it. A recent
# date_done makes it due regardless of proposal age, which is the same path a
# real freshly-completed ticket takes.
import datetime as _dt
_recent = (_dt.date.today() - _dt.timedelta(days=2)).isoformat()
c.execute("UPDATE content SET date_done=?, went_live_at=? WHERE content_id='c_0'",
          (_recent, _recent + "T14:00:00+00:00"))
c.execute("UPDATE link_suggestions SET status='pending' WHERE content_id='c_0'")
c.execute("INSERT INTO link_suggestions(suggestion_id, content_id, post_id, permalink, score, "
          "band, rank, status, proposed_at) VALUES('c_0::ghost','c_0','air:IG:ghost',"
          "'https://instagram.com/p/ghost/',0.99,'suggested',0,'pending','2026-09-24T00:00:00Z')")
c.commit()
SL.run(dry_run=False, statuses=("complete",), limit=1)
ghost = c.execute(
    "SELECT status FROM link_suggestions WHERE suggestion_id='c_0::ghost'").fetchone()[0]
check("a scored ticket's unproposed row IS superseded", ghost, "superseded")

print("force bypasses the freshness gate without weakening the supersede scope")
# The freshness gate only applies to REAL runs — a dry run scores whatever it is
# asked for, because measuring must never be throttled. So the comparison has to
# be made on real runs.
normal = SL.run(dry_run=False, statuses=("complete",))
forced = SL.run(dry_run=False, statuses=("complete",), force=True)
check("a normal run skips fresh tickets", normal["tickets_skipped_fresh"] > 0, True)
check("force skips none", forced.get("tickets_skipped_fresh", 0), 0)
check("force therefore scores more tickets", forced["tickets"] > normal["tickets"], True)
check("force is recorded in the stats", forced.get("force"), True)

# force + limit must STILL protect tickets beyond the limit — the two features
# interact, and this is the combination a resumable full rescore uses.
before = c.execute("SELECT COUNT(*) FROM link_suggestions WHERE status='pending'").fetchone()[0]
SL.run(dry_run=False, statuses=("complete",), limit=1, force=True)
after = c.execute("SELECT COUNT(*) FROM link_suggestions WHERE status='pending'").fetchone()[0]
check("force+limit retires at most the scored ticket", before - after <= 1, True)

print("cohort targeting")
# require_asset must score ONLY tickets carrying a Drive asset. Scoring is one
# A.I.R. corpus match per ticket, so aiming it at the cohort the visual signal
# applies to is the difference between ten minutes and an hour.
ticket("asset_1", date_done=_recent)
c.execute("UPDATE content SET primary_asset_file_id='1AAAA' WHERE content_id='asset_1'")
c.commit()
st_all  = SL.run(dry_run=True, statuses=("complete",))
st_asst = SL.run(dry_run=True, statuses=("complete",), require_asset=True)
check("require_asset scores fewer tickets", st_asst["tickets"] < st_all["tickets"], True)
check("require_asset scores at least the asset-bearing one", st_asst["tickets"] >= 1, True)
check("targeting is recorded in stats", st_asst["targeted"]["require_asset"], True)
st_ids = SL.run(dry_run=True, statuses=("complete",), content_ids={"asset_1"})
check("content_ids scores exactly that set", st_ids["tickets"], 1)

print("chunked runs bank progress and resume")
import tempfile, json as _json, os as _os
cp = _os.path.join(tempfile.mkdtemp(prefix="sl_cp_"), "progress.json")
# Enough tickets to span several chunks.
for i in range(9):
    ticket("chunk_%d" % i, date_done=_recent)
c.commit()
r1 = SL.run_chunked(chunk_size=3, force=True, resume=True, checkpoint=cp)
check("ran in multiple chunks", r1["chunks"] > 1, True)
check("checkpoint file written", _os.path.isfile(cp), True)
done1 = set(_json.load(open(cp))["done"])
check("checkpoint records what was done", len(done1) == r1["done_total"], True)

# A second run with the same checkpoint must skip everything already done.
r2 = SL.run_chunked(chunk_size=3, force=True, resume=True, checkpoint=cp)
check("resume skips completed tickets", r2["remaining_at_start"], 0)
check("...so it runs no chunks", r2["chunks"], 0)
check("resume reports what it inherited", r2["resumed_from"] > 0, True)

# no-resume starts over.
r3 = SL.run_chunked(chunk_size=3, force=True, resume=False, checkpoint=cp)
check("no-resume re-scores from scratch", r3["remaining_at_start"] > 0, True)

# A checkpoint is only valid for the config that produced it. Resuming a
# require_asset=True checkpoint with require_asset=False would mark tickets done
# that this configuration never scored — the same not-looked-at-vs-not-proposed
# confusion in a different costume.
r4 = SL.run_chunked(chunk_size=3, force=True, require_asset=True,
                    resume=True, checkpoint=cp)
check("a config mismatch does NOT inherit the checkpoint", r4["resumed_from"], 0)
check("...and says why", bool(r4["checkpoint_note"]), True)
check("config is recorded on the result", r4["config"]["require_asset"], True)

# Same config resumes normally.
r5 = SL.run_chunked(chunk_size=3, force=True, require_asset=True,
                    resume=True, checkpoint=cp)
check("matching config DOES resume", r5["resumed_from"] > 0 or r5["in_scope"] == 0, True)
check("checkpoint write failures are counted", r5["checkpoint_write_failures"], 0)

print("FAIL" if FAILED else "PASS")
sys.exit(1 if FAILED else 0)

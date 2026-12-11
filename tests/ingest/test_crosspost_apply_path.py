"""The cross-post APPLY path must work on the shape plan() actually returns.

THE BUG THIS PINS. plan() used to sort candidates into `human`/`machine` tiers
by how their lineage was formed, and run() read p["human"]. When plan() was
retargeted at UNLINKED FB tickets it began returning a single `candidates` list
— and run() still asked for a key that no longer existed. The dry run returns
before touching it, so the break was invisible until the first --apply, which
is the worst possible moment to discover it.

There are no tiers now, deliberately: the lineage is CANDIDATE GENERATION and
A.I.R.'s p_approve is the judgement. Tiering by lineage origin would be a second
confidence number, which this system does not have.

The dry run is also pinned, because "it didn't crash" is exactly what the dry
run said while the apply path was broken.

No network, no pytest.

    ./.venv/bin/python tests/ingest/test_crosspost_apply_path.py
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

TMP = Path(tempfile.mkdtemp(prefix="xpost_apply_"))
os.environ["ATTRIBUTION_DB_PATH"] = str(TMP / "t.db")
os.environ["USAGE_DB_PATH"] = str(TMP / "usage.db")

from db import db  # noqa: E402
from ingest import crosspost_backfill as CB  # noqa: E402

FAILED = 0


def check(name, got, want):
    global FAILED
    ok = got == want
    if not ok:
        FAILED += 1
    print(f"  {'ok' if ok else 'FAIL'}: {name}" + ("" if ok else f" — got {got!r}, want {want!r}"))


db.init_db()
c = db.get_connection()
c.execute(
    "INSERT INTO content(content_id, origin, pipeline, clickup_status, title, title_hook, "
    "platform, date_done, clickup_task_id) "
    "VALUES('t_fb','clickup','main','complete','A ticket','a hook','facebook',"
    "'2026-06-08','TASK7')")
c.commit()

CAND = {
    "content_id": "t_fb",
    "permalink": "https://www.facebook.com/reel/777",
    "platform": "facebook", "lineage_id": 9, "lineage_source": "manual_merge",
    "lineage_confidence": 1.0,
    "anchor_permalink": "https://www.instagram.com/p/ANCHOR/",
    "delta_seconds": 3600, "native_post_id": "777", "caption": "a caption",
    "handle": "founderhq", "post_type": "reel", "thumbnail_url": "https://t/7.jpg",
    "published_at": "2026-06-08T12:00:00+00:00",
}

PLANNED = {"since": "2026-01-01", "candidates": [dict(CAND)], "candidate_pairs": 1,
           "ig_anchors": 1, "fb_leads": 1, "unlinked_fb_tickets": 1}
CB.plan = lambda since="2026-01-01": dict(PLANNED, candidates=[dict(CAND)])
# A.I.R. scoring stands in: the pair carries p_approve, as every queue row does.
CB.score_pairs_for_review = lambda items, conn: [
    dict(i, p_approve=0.93, tau=0.8, breakdown_air={"unified": 0.9}) for i in items]

print("a dry run reports without writing")
dry = CB.run(apply=False)
check("apply flag echoed", dry["apply"], False)
check("nothing queued", dry.get("queued_for_review"), None)
check("no suggestion rows exist yet",
      c.execute("SELECT COUNT(*) FROM link_suggestions").fetchone()[0], 0)

print("THE APPLY PATH READS plan()'s ACTUAL SHAPE — this KeyError'd before")
out = CB.run(apply=True)
check("it did not raise", out["apply"], True)
check("the candidate was scored", out["scored_by_air"], 1)
check("none dropped for want of a score", out["dropped_unscored"], 0)
check("it was queued for human review", out["queued_for_review"], 1)

row = c.execute("SELECT content_id, status, band, score FROM link_suggestions").fetchone()
check("a PENDING row, not an attribution", (row[0], row[1]), ("t_fb", "pending"))
check("ranked by A.I.R.'s calibrated p_approve", row[3], 0.93)
check("band is A.I.R.'s own cut of it", row[2], "suggested")

print("tiers are gone on purpose — lineage generates, A.I.R. judges")
check("run() takes no required tier", "tier" in CB.run.__code__.co_varnames, True)
out2 = CB.run(apply=False, tier="human")   # back-compat arg must be inert
check("a legacy tier arg changes nothing", out2["apply"], False)

print("FAIL" if FAILED else "PASS")
sys.exit(1 if FAILED else 0)

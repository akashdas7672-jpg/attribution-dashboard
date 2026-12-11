"""A crosspost suggestion must RENDER, not just exist.

`web/suggestions._candidate()` builds what the Suggested tab shows from
`breakdown["post"]` — caption, platform, handle, published_at, post_type,
thumbnail_url — falling back to a `posts` join on `post_id`.

Crosspost rows carry a SYNTHETIC post_id ("crosspost:<post_key>") because the
sibling is A.I.R.'s post and has no local `posts` row. So the fallback resolves
to NULL for every field. Without a `post` block in the breakdown the card
renders BLANK: no caption, no platform, no date, no image — present in the
queue and useless to a reviewer.

That is the failure this pins. It is not hypothetical: the module was merged
without the block and would have shipped exactly that.

No network, no pytest.

    ./.venv/bin/python tests/web/test_crosspost_rows_render.py
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

os.environ["ATTRIBUTION_DB_PATH"] = str(Path(tempfile.mkdtemp(prefix="xpost_ui_")) / "t.db")
os.environ["USAGE_DB_PATH"] = str(Path(tempfile.mkdtemp(prefix="usage_iso_")) / "usage.db")
os.environ["CLICKUP_API_TOKEN"] = ""
os.environ["CLICKUP_WORKSPACE_ID"] = ""
for _v in ("SESSION_SECRET", "GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_SECRET",
           "GOOGLE_REDIRECT_URI", "RAILWAY_ENVIRONMENT", "WRITE_ENABLED"):
    os.environ.pop(_v, None)

from fastapi.testclient import TestClient  # noqa: E402

from db import db  # noqa: E402
from ingest import crosspost_backfill as CB  # noqa: E402
from web.api import app  # noqa: E402

client = TestClient(app)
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
    "VALUES('t_x','clickup','main','complete','A ticket','a hook','instagram',"
    "'2026-06-08','TASK1')")
c.commit()

# Exactly what the module writes: the sibling, scored as a pair.
item = {
    "content_id": "t_x",
    "permalink": "https://www.threads.com/@founderhq/post/ABC123",
    "platform": "threads",
    "lineage_id": 34944,
    "lineage_source": "manual_merge",
    "lineage_confidence": 1.0,
    "anchor_permalink": "https://www.instagram.com/p/DFakeFak043/",
    "delta_seconds": 42,
    "native_post_id": "998877",
    "caption": "Looking back fucks with your neck",
    "handle": "founderhq",
    "post_type": "text",
    "thumbnail_url": "https://air-thumbs.agency.app/TH/998877.jpg",
    "published_at": "2026-06-08T12:46:00+00:00",
    "p_approve": 0.91,
    "tau": 0.8,
    "breakdown_air": {"unified": 0.88},
}
written = CB.emit_suggestions([item], c)
check("one row written", written, 1)

r = client.get("/api/suggestions/queue?view=pending")
check("queue 200", r.status_code, 200)
groups = r.json().get("groups") or []
check("the ticket appears in the queue", len(groups), 1)
cand = groups[0]["candidates"][0]

print("the card is not blank")
check("caption renders", cand["caption"], "Looking back fucks with your neck")
check("platform renders", cand["platform"], "threads")
check("handle renders", cand["handle"], "founderhq")
check("published_at renders", bool(cand["published_at"]), True)
check("thumbnail renders", cand["thumbnail"],
      "https://air-thumbs.agency.app/TH/998877.jpg")

print("ranking uses A.I.R.'s calibrated p_approve, on the shared scale")
check("score is the pair's p_approve", cand["score"], 0.91)
check("band is A.I.R.'s own cut of it", cand["band"], "suggested")

print("provenance is visible to a reviewer, without masquerading as the score")
# The breakdown lives on the PER-TICKET detail, not the queue list (2026-10-04:
# the list ships each ticket's best candidate without its breakdown — 22.9% of a
# 3,113 KB payload). The display fields checked above are still on the list, so
# the first card renders with no second round-trip; the provenance below is what
# the detail adds.
_det = client.get(f"/api/suggestions/ticket/{groups[0]['content_id']}")
check("detail 200", _det.status_code, 200)
_dc = _det.json()["group"]["candidates"][0]
check("detail is the same candidate", _dc["suggestion_id"], cand["suggestion_id"])
bd = _dc["breakdown"]
check("lineage id is carried", bd["lineage_id"], 34944)
check("lineage source is carried", bd["lineage_source"], "manual_merge")
check("the anchor post is named", bd["anchor_permalink"],
      "https://www.instagram.com/p/DFakeFak043/")
check("the publish gap is shown", bd["delta_seconds"], 42)
check("lineage confidence is context, not the score",
      (bd["lineage_confidence"], cand["score"]), (1.0, 0.91))

print("FAIL" if FAILED else "PASS")
sys.exit(1 if FAILED else 0)

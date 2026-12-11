"""The ticket side of a suggestion must give a reviewer something to decide on.

THE BUG THIS PINS (2026-10-01, seen in production). The Suggested tab asked
"Do these show the same creative?" and rendered, on the ticket side, a dashed
empty box reading "The ticket points at a folder — open in Drive" — with no
image, no caption, no date, and NO LINK. The words "open in Drive" were plain
text: TicketAssetFoot returns null for mode === "folder" on the premise that a
bundle grid below owns the folder's link, and the Suggested tab never rendered
one. So the one affordance the message named did not exist.

Tickets point at a FOLDER far more often than at a single file, so this was the
common case, not an edge case, and the pane was undecidable: a reviewer was
shown a published post and asked to compare it against nothing.

Two halves, both checked here:
  1. the API carries the ticket's own words and links (title, hook, ClickUp URL,
     date, platform) on every group -- it always did, and the pane ignored them;
  2. the pane actually renders them, plus the folder's first thumbnailed child
     as the hero frame and a real Drive anchor.

No network, no pytest.

    ./.venv/bin/python tests/web/test_suggestion_ticket_side_renders.py
"""
from __future__ import annotations

import os
import re
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

os.environ["ATTRIBUTION_DB_PATH"] = str(Path(tempfile.mkdtemp(prefix="sug_ticket_")) / "t.db")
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
# A folder-asset ticket, the shape the pane could not render.
c.execute(
    "INSERT INTO content(content_id, origin, pipeline, clickup_status, title, title_hook, "
    "platform, date_done, clickup_task_id, clickup_url, title_format, source_drive_url) "
    "VALUES('t_f','clickup','main','complete','[FB Reel] Words matter | June - 2026',"
    "'Words matter','facebook','2026-06-23','TASK9',"
    "'https://app.clickup.com/t/85t5711p7','reel',"
    "'https://drive.google.com/drive/folders/1kTbDA9er')")
c.commit()

CB.emit_suggestions([{
    "content_id": "t_f",
    "permalink": "https://www.facebook.com/reel/123",
    "platform": "facebook", "lineage_id": 1, "lineage_source": "manual_merge",
    "lineage_confidence": 1.0, "anchor_permalink": "https://www.instagram.com/p/X/",
    "delta_seconds": 10, "native_post_id": "123", "caption": "Words matter #founderhq",
    "handle": "founderhq", "post_type": "reel", "thumbnail_url": "https://t/1.jpg",
    "published_at": "2026-06-21T12:00:00+00:00", "p_approve": 0.99, "tau": 0.8,
    "breakdown_air": {"unified": 0.9},
}], c)

print("1. the API carries the ticket's own words and links")
r = client.get("/api/suggestions/queue?view=pending")
check("queue 200", r.status_code, 200)
g = (r.json().get("groups") or [{}])[0]
check("title", g.get("title"), "[FB Reel] Words matter | June - 2026")
check("hook (the comparable text)", g.get("title_hook"), "Words matter")
check("ClickUp URL", g.get("clickup_url"), "https://app.clickup.com/t/85t5711p7")
check("date", g.get("date_done"), "2026-06-23")
check("platform", g.get("platform"), "facebook")
check("format", g.get("title_format"), "reel")

print("2. a folder asset resolves to a bundle the pane can hero off")
a = client.get("/api/review/asset/t_f")
check("asset 200", a.status_code, 200)
body = a.json()
check("the ticket's Drive URL is always returned", bool(body.get("url")), True)

print("3. the pane renders them — the regression that shipped")
src = (ROOT / "web/ui-next/screens-suggestions.jsx").read_text()
sug = src[src.index("function SugCompare"):src.index("function SuggestionsPanel")]
check("hero falls back to the folder's child", "folderHero" in sug, True)
check("the folder's files are rendered", "TicketBundle" in sug, True)
check("the ticket is openable in ClickUp", "cur.clickup_url" in sug, True)
check("a REAL Drive anchor, not the word 'Drive' in prose",
      bool(re.search(r'href=\{url\}', sug)), True)
check("the ticket's text is shown", "title_hook" in sug, True)
# The date/platform/format line moved OUT of SugCompare into the shared
# sugTicketMeta builder (2026-10-04), so that the ticket side and the post side
# compose the same element list and cannot drift apart. Follow the indirection
# rather than the old literal: the pane must render the meta, and the builder
# must read the ticket's date.
check("the pane renders the ticket's meta line", "sugTicketMeta(" in sug, True)
_builder = src[src.index("const sugTicketMeta"):src.index("const sugPostMeta")]
check("...and that builder reads the ticket's date", "cur.date_done" in _builder, True)
check("...and its platform", "cur.platform" in _builder, True)
# Strip comments first: the string is allowed to survive in the comment that
# documents the bug, and must NOT survive as something the pane renders.
code = re.sub(r"/\*.*?\*/", "", sug, flags=re.S)
code = re.sub(r"^\s*//.*$", "", code, flags=re.M)
check("the dead-end string is no longer rendered",
      "The ticket points at a folder" in code, False)

# The review tab must still export what this tab now consumes.
rev = (ROOT / "web/ui-next/screens-review.jsx").read_text()
check("TicketBundle is exported", "TicketBundle," in rev.split("Object.assign(window,")[1], True)
check("folderHero is exported", "folderHero" in rev.split("Object.assign(window,")[1], True)

print("FAIL" if FAILED else "PASS")
sys.exit(1 if FAILED else 0)

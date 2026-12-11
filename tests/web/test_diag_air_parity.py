"""/api/diag/air-parity — per-editor totals under three metric-source modes, by the product's
own editor matcher. The report that gates deleting the Sprout/Kliper post writers.

    ./.venv/bin/python tests/web/test_diag_air_parity.py
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))
os.environ["ATTRIBUTION_DB_PATH"] = str(Path(tempfile.mkdtemp(prefix="parity_")) / "t.db")
for _v in ("SESSION_SECRET", "GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_SECRET", "GOOGLE_REDIRECT_URI", "RAILWAY_ENVIRONMENT"):
    os.environ.pop(_v, None)

from fastapi.testclient import TestClient  # noqa: E402

from db import db  # noqa: E402
from web.api import app, latest_metrics_cte  # noqa: E402
from web.post_key import post_key  # noqa: E402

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
URL = "https://www.instagram.com/p/PFVHFW68656/"
c.execute("INSERT INTO people(person_id, display_name) VALUES('ed1','Editor One')")
c.execute("INSERT INTO content(content_id, origin, pipeline, clickup_status, title, clickup_task_id, permalink_missing) "
          "VALUES('t1','clickup','main','complete','a ticket','TASK1',0)")
c.execute("INSERT INTO credits(content_id, person_id, role, source) VALUES('t1','ed1','editor','clickup')")
# the ticket's Live Link row (source clickup) and the metric-bearing Sprout row, joined by post_key
c.execute("INSERT INTO posts(post_id, content_id, platform, permalink, post_key, source, published_at) "
          "VALUES('instagram:clk1','t1','instagram',?,?,'clickup','2026-06-01T00:00:00+00:00')", (URL, post_key(URL)))
c.execute("INSERT INTO content(content_id, origin, title, pipeline) VALUES('post:s1','sprout','a ticket','alt')")
c.execute("INSERT INTO posts(post_id, content_id, platform, handle, post_format, permalink, post_key, source, published_at) "
          "VALUES('instagram:sprout1','post:s1','instagram','founderhq','INSTAGRAM_REEL',?,?,'sprout','2026-06-01T00:00:00+00:00')",
          (URL, post_key(URL)))
c.execute("INSERT INTO post_metrics(post_id, captured_at, source_system, views) VALUES('instagram:sprout1','2026-06-10T00:00:00+00:00','sprout',1000)")
c.execute("INSERT INTO post_metrics(post_id, captured_at, source_system, views) VALUES('instagram:sprout1','2026-06-10T00:00:00+00:00','air',1700)")
c.execute("INSERT INTO post_metrics(post_id, captured_at, source_system, views) VALUES('instagram:sprout1','2026-06-09T00:00:00+00:00','air_daily',1600)")
# a second linked post A.I.R. does NOT hold: Sprout metrics only -> the coverage gap, named
URL2 = "https://www.instagram.com/p/UCDZHDCII02/"
c.execute("INSERT INTO content(content_id, origin, pipeline, clickup_status, title, clickup_task_id, permalink_missing) "
          "VALUES('t2','clickup','main','complete','another','TASK2',0)")
c.execute("INSERT INTO credits(content_id, person_id, role, source) VALUES('t2','ed1','editor','clickup')")
c.execute("INSERT INTO posts(post_id, content_id, platform, permalink, post_key, source, published_at) "
          "VALUES('instagram:clk2','t2','instagram',?,?,'clickup','2026-06-02T00:00:00+00:00')", (URL2, post_key(URL2)))
c.execute("INSERT INTO content(content_id, origin, title, pipeline) VALUES('post:s2','sprout','another','alt')")
c.execute("INSERT INTO posts(post_id, content_id, platform, handle, post_format, permalink, post_key, source, published_at) "
          "VALUES('instagram:sprout2','post:s2','instagram','founderhq','INSTAGRAM_REEL',?,?,'sprout','2026-06-02T00:00:00+00:00')",
          (URL2, post_key(URL2)))
c.execute("INSERT INTO post_metrics(post_id, captured_at, source_system, views) VALUES('instagram:sprout2','2026-06-10T00:00:00+00:00','sprout',300)")
c.commit(); c.close()

r = client.get("/api/diag/air-parity").json()
check("read-only, three modes", (r["READ_ONLY"].startswith("measures"), sorted(r["modes"])), (True, ["air_only", "current", "without_air"]))
ed = r["editors"][0]
check("the editor's views under each mode: Sprout only 1000+300; A.I.R. only 1700 (the current-\n"
      "        state capture, not the older daily row; the uncovered post contributes nothing);\n"
      "        current = MAX across sources per post = 1700+300",
      ed["views"], {"current": 2000, "air_only": 1700, "without_air": 1300})
check("...and the delta A.I.R. vs without", ed["views_delta_air_vs_without"], 400)
check("coverage: 2 linked posts, 1 with A.I.R. metrics, and the gap is NAMED",
      (r["coverage"]["linked_posts_today"], r["coverage"]["with_air_metrics"], r["coverage"]["without_air_metrics"],
       [(u["post_id"], u["platform"], u["permalink"]) for u in r["coverage"]["uncovered"]]),
      (2, 1, 1, [("instagram:sprout2", "instagram", URL2)]))
check("the metric sources are inventoried", [x["source_system"] for x in r["metric_sources"]], ["air", "air_daily", "sprout"])
check("the CTE builder quotes literal source names and takes include OR exclude",
      ("source_system IN ('air', 'air_daily')" in latest_metrics_cte(sources=("air", "air_daily")),
       "NOT IN ('air', 'air_daily')" in latest_metrics_cte(exclude=("air", "air_daily")),
       "WHERE" in latest_metrics_cte()), (True, True, False))

print()
print("FAILED" if FAILED else "PASS", f"({FAILED} failure(s))" if FAILED else "")
sys.exit(1 if FAILED else 0)

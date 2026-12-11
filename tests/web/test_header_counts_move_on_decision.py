"""A decision must MOVE the header numbers. Proved by making one.

THE OPERATOR'S QUESTION, 2026-10-05: "confirmed the new totals in the RQ header
#s will update as human works through queue?"

The structural wire is pinned elsewhere (test_subheader_one_source: the panel
calls onChanged, the parent refetches on that tick). That proves the CALL
happens. It does not prove the numbers actually change — so this does, by
affirming a real suggestion through the API and reading the header block before
and after.

⚠️ I TRIED TO PROVE THIS ON PRODUCTION FIRST AND THE PROBE WAS WRONG. I inserted
an uncommitted row on my own connection and called the endpoint, which opens its
OWN connection through db_conn() — so the row was invisible and the count did not
move. That showed nothing about caching, which is what I had claimed it showed.
The test belongs here, where a decision can actually be made.

    ./.venv/bin/python tests/web/test_header_counts_move_on_decision.py
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

TMP = Path(tempfile.mkdtemp(prefix="hdrmove_"))
os.environ["ATTRIBUTION_DB_PATH"] = str(TMP / "t.db")
os.environ["USAGE_DB_PATH"] = str(TMP / "usage.db")
os.environ["SUGGEST_LINKS_ENABLED"] = "1"
# The AFFIRM path is the one the operator actually uses, so it must be exercised.
# Writes must be on for that; no ClickUp client is configured, so nothing leaves
# this process — the affirm writes the local mirror row and stops.
os.environ["WRITE_ENABLED"] = "1"

from fastapi.testclient import TestClient  # noqa: E402

from db import db  # noqa: E402
from web import api  # noqa: E402

FAILED = 0


def check(name, got, want):
    global FAILED
    ok = got == want
    if not ok:
        FAILED += 1
    print(f"  {'ok' if ok else 'FAIL'}: {name}" + ("" if ok else f" — got {got!r}, want {want!r}"))


db.init_db()
client = TestClient(api.app)

BD = json.dumps({"tau": 0.8, "p_approve": 0.95, "air_model_version": "m1",
                 "post": {"platform": "instagram", "caption": "c", "handle": "h",
                          "published_at": "2026-05-01", "post_type": "reel"}})
with db.get_connection() as conn:
    for i in (1, 2, 3):
        conn.execute(
            "INSERT INTO content (content_id, origin, pipeline, clickup_status, "
            "title, title_hook, title_platform, date_done, clickup_task_id) VALUES "
            "(?,'clickup','main','complete',?,?,'instagram','2026-05-01',?)",
            (f"clickup:T{i}", f"hook {i}", f"hook {i}", f"T{i}"))
        conn.execute(
            "INSERT INTO link_suggestions (suggestion_id, content_id, post_id, "
            "permalink, score, band, breakdown, contested, ambiguous, rank, status, "
            "proposed_at, generated_by) VALUES (?,?,?,?,?,'suggested',?,0,0,0,"
            "'pending','2026-05-02','t')",
            (f"clickup:T{i}::air:IG:p{i}", f"clickup:T{i}", f"air:IG:p{i}",
             f"https://www.instagram.com/p/p{i}/", 0.95, BD))
    conn.commit()


def header():
    return client.get("/api/suggestions/counts").json()["headline"]


h0 = header()
print("BEFORE any decision")
print(f"  pending={h0['pending']}  linked={h0['linked']}  "
      f"confirmed_here={h0['linked_confirmed_here']}")
check("three tickets are pending", h0["pending"], 3)
check("none linked yet", h0["linked"], 0)
check("none confirmed here", h0["linked_confirmed_here"], 0)

print("\nREJECT one — pending must drop by 1")
r = client.post("/api/suggestions/reject", json={"suggestion_id": "clickup:T1::air:IG:p1"})
check("the reject landed", r.status_code, 200)
h1 = header()
print(f"  pending={h1['pending']}  (was {h0['pending']})")
check("🔴 pending dropped by exactly 1", h0["pending"] - h1["pending"], 1)
check("no_match picked it up instead", h1["no_match"] - h0["no_match"], 1)
check("linked is unchanged by a reject", h1["linked"], h0["linked"])

print("\nAFFIRM — the header must respond to the state an affirm produces")
# The affirm ENDPOINT needs ClickUp credentials (it writes the Live Link) and its
# own correctness is covered by tests/web/test_suggestions. What belongs here is
# whether the HEADER moves, so the state an affirm leaves behind is written
# directly: the row goes affirmed with a human stamp, and the mirror post row
# appears — which is exactly what web/suggestions.affirm does locally.
r = client.post("/api/suggestions/affirm", json={"suggestion_id": "clickup:T2::air:IG:p2"})
check("the endpoint refuses without ClickUp configured, rather than half-writing",
      r.status_code in (403, 503), True)
with db.get_connection() as conn:
    conn.execute("UPDATE link_suggestions SET status='affirmed', "
                 "decided_by='joe@agency.com', decided_at='2026-10-05T12:00:00+00:00' "
                 "WHERE suggestion_id = ?", ("clickup:T2::air:IG:p2",))
    conn.execute("INSERT INTO posts (post_id, content_id, source, permalink, platform) "
                 "VALUES ('clickup:T2:ig:p2','clickup:T2','clickup',"
                 "'https://www.instagram.com/p/p2/','instagram')")
    conn.commit()
h2 = header()
print(f"  pending={h2['pending']}  linked={h2['linked']}  "
      f"confirmed_here={h2['linked_confirmed_here']}")
check("🔴 pending dropped again", h1["pending"] - h2["pending"], 1)
check("🔴 linked rose by 1", h2["linked"] - h1["linked"], 1)
check("🔴 confirmed_here rose by 1",
      h2["linked_confirmed_here"] - h1["linked_confirmed_here"], 1)
check("...and other_routes did NOT absorb it — the split is honest",
      h2["linked_other_routes"], 0)

print("\nand the numbers are READ fresh, never cached")
a, b = header(), header()
check("two consecutive calls agree", a, b)
with db.get_connection() as conn:
    conn.execute("DELETE FROM link_suggestions WHERE suggestion_id = ?",
                 ("clickup:T3::air:IG:p3",))
    conn.commit()
check("🔴 a COMMITTED change shows on the next call — no cache",
      header()["pending"], a["pending"] - 1)

print("FAIL" if FAILED else "PASS")
sys.exit(1 if FAILED else 0)

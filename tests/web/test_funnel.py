"""/api/review/funnel (web/funnel.py) — the canonical attribution funnel.

The Review Queue used to show four rows of numbers from two engines over four
denominators, and none of them reconciled. This endpoint replaces them, so the
property worth pinning is not any single count — it is that the counts CANNOT
disagree:

  * every open ticket lands in exactly one stage, and the stages sum to the
    population (the endpoint itself raises if they ever do not);
  * stage is decided by RANKED evidence — A.I.R. first, the legacy text cascade
    only where A.I.R. has not scored — never by merging two scores;
  * a linked ticket leaves the funnel entirely;
  * decisions already made are reported as history, never as a stage;
  * ?stage=X returns exactly the tickets that stage counted, so a rendered list
    can never outrun its own chip.

No network, no pytest.

    ./.venv/bin/python tests/web/test_funnel.py
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

os.environ["ATTRIBUTION_DB_PATH"] = str(Path(tempfile.mkdtemp(prefix="funnel_api_")) / "t.db")
os.environ["USAGE_DB_PATH"] = str(Path(tempfile.mkdtemp(prefix="usage_iso_")) / "usage.db")
os.environ["CLICKUP_API_TOKEN"] = ""
os.environ["CLICKUP_WORKSPACE_ID"] = ""
for _v in ("SESSION_SECRET", "GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_SECRET",
           "GOOGLE_REDIRECT_URI", "RAILWAY_ENVIRONMENT", "WRITE_ENABLED"):
    os.environ.pop(_v, None)

from fastapi.testclient import TestClient  # noqa: E402

from db import db  # noqa: E402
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

# match_proposals is NOT in db/schema.sql — the cascade script creates it. The
# funnel must work with it and without it (it is absent on a fresh deployment,
# and absent again once the cascade is retired), so both are exercised here.
c.execute("CREATE TABLE IF NOT EXISTS match_proposals ("
          " orphan_content_id TEXT, candidate_media_id TEXT, decision TEXT,"
          " accepted_at TEXT, accepted_by_user TEXT)")


def ticket(cid, status="complete", hook="a hook the matcher can read", origin="clickup",
           pipeline="main"):
    c.execute(
        "INSERT INTO content(content_id, origin, pipeline, clickup_status, title, title_hook, "
        "platform, date_done) VALUES(?,?,?,?,?,?, 'instagram','2026-05-20')",
        (cid, origin, pipeline, status, cid, hook))


def suggestion(cid, band, status="pending"):
    c.execute(
        "INSERT INTO link_suggestions(suggestion_id, content_id, post_id, permalink, score, band, "
        "rank, status, proposed_at) VALUES(?,?,?,?,?,?,0,?, '2026-09-29T00:00:00Z')",
        (f"{cid}::p", cid, f"air:IG:{cid}", f"https://instagram.com/p/{cid}/",
         0.99 if band == "suggested" else 0.40, band, status))


def cascade(cid, decision="match", accepted=None):
    c.execute(
        "INSERT INTO match_proposals(orphan_content_id, candidate_media_id, decision, accepted_at) "
        "VALUES(?,?,?,?)", (cid, f"cand_{cid}", decision, accepted))


def linked(cid):
    c.execute("INSERT INTO posts(post_id, content_id, platform, permalink, source) "
              "VALUES(?,?, 'instagram', ?, 'clickup')",
              (f"post_{cid}", cid, f"https://instagram.com/p/{cid}/"))


# ── the population ──────────────────────────────────────────────────────────
ticket("t_ready")      ; suggestion("t_ready", "suggested")
ticket("t_look")       ; suggestion("t_look", "review")
ticket("t_text")       ; cascade("t_text")
ticket("t_none")
ticket("t_unscorable", hook="")
ticket("t_rtp", status="ready to post")
# Out of the funnel, each for a different reason.
ticket("t_linked")     ; linked("t_linked")
ticket("t_draft", status="in progress")
ticket("t_notclickup", origin="drive")
ticket("t_notmain", pipeline="side")
c.commit()

print("funnel")
r = client.get("/api/review/funnel")
check("200", r.status_code, 200)
d = r.json()
st = d["by_stage"]

# The whole point: the parts sum to the whole, by construction.
check("stages sum to open_total", sum(st.values()), d["open_total"])
check("open_total counts only in-scope unlinked tickets", d["open_total"], 6)

check("A.I.R. above bar -> ready", st["ready"], 1)
check("A.I.R. below bar -> look", st["look"], 1)
check("cascade-only -> text_only", st["text_only"], 1)
check("no hook -> unscorable", st["unscorable"], 1)
check("scorable, nothing admitted -> none", st["none"], 2)   # t_none + t_rtp

check("a linked ticket leaves the funnel", d["resolved"], 1)
check("out-of-scope status is not in the funnel",
      "in progress" in (d["by_status"] or {}), False)
check("ready to post IS in the funnel", "ready to post" in d["by_status"], True)

# ── ranking, not merging ────────────────────────────────────────────────────
print("ranked evidence")
suggestion("t_text", "suggested")     # A.I.R. now has an opinion on the cascade's ticket
c.commit()
st2 = client.get("/api/review/funnel").json()["by_stage"]
check("A.I.R. outranks the cascade", st2["ready"], 2)
check("...and the cascade stage empties", st2["text_only"], 0)
check("total is unchanged by re-ranking",
      sum(st2.values()), client.get("/api/review/funnel").json()["open_total"])

# ── decisions are history, not a stage ──────────────────────────────────────
print("decided is not a stage")
ticket("t_done"); cascade("t_done", accepted="2026-09-01T00:00:00Z"); linked("t_done")
c.commit()
d3 = client.get("/api/review/funnel").json()
check("a human accept is counted as decided", d3["decided"]["confirmed"], 1)
check("...and does not appear in any stage",
      sum(d3["by_stage"].values()), d3["open_total"])

# ── membership matches the count ────────────────────────────────────────────
print("stage membership")
d4 = client.get("/api/review/funnel?stage=ready").json()
check("stage_ids length == the stage's count", len(d4["stage_ids"]), d4["by_stage"]["ready"])
check("stage echoed back", d4["stage"], "ready")
check("membership is the right tickets", sorted(d4["stage_ids"]), ["t_ready", "t_text"])
check("no stage asked -> no ids", client.get("/api/review/funnel").json()["stage_ids"], None)
check("unknown stage is refused", client.get("/api/review/funnel?stage=bogus").status_code, 422)

# ── the cascade's eventual deletion must be a no-op here ────────────────────
print("cascade absent (the post-retirement world)")
c.execute("DROP TABLE match_proposals")
c.commit()
r5 = client.get("/api/review/funnel")
check("still 200 with no cascade table", r5.status_code, 200)
d5 = r5.json()
check("still reconciles", sum(d5["by_stage"].values()), d5["open_total"])
check("text_only is empty, not an error", d5["by_stage"]["text_only"], 0)
check("the cascade's ticket falls through to an A.I.R. stage", d5["by_stage"]["ready"], 2)
check("confirmed reads 0 rather than raising", d5["decided"]["confirmed"], 0)

print("FAIL" if FAILED else "PASS")
sys.exit(1 if FAILED else 0)

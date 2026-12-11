"""Tests for scripts/run_title_orphans.py — the text-tier cascade runner.

Covers the ownership triage (visual-owned skipped, stamped skipped, own
unstamped rows refreshed, stale text rows cleaned), the additive insert shape
(review.py-readable columns + lazy method/text_score/rationale), the PK dedupe,
dry-run writing nothing, and end-to-end queue + accept-plan readability via the
real web app over the runner's output.

No network. Run: ./.venv/bin/python tests/scripts/test_run_title_orphans.py
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

os.environ["ATTRIBUTION_DB_PATH"] = str(Path(tempfile.mkdtemp(prefix="titlerun_")) / "t.db")
os.environ["CLICKUP_API_TOKEN"] = ""
os.environ["CLICKUP_WORKSPACE_ID"] = ""
os.environ.pop("WRITE_ENABLED", None)
os.environ["USAGE_DB_PATH"] = str(Path(tempfile.mkdtemp(prefix="usage_iso_")) / "usage.db")
os.environ["REVIEW_MEDIA_DIR"] = tempfile.mkdtemp(prefix="review_media_")
for var in ("SESSION_SECRET", "GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_SECRET",
            "GOOGLE_REDIRECT_URI", "RAILWAY_ENVIRONMENT", "REVIEW_FIXTURE_DIR"):
    os.environ.pop(var, None)

from db import db                          # noqa: E402
from scripts.run_title_orphans import run  # noqa: E402

FAILURES = []


def check(name, got, want):
    if got != want:
        FAILURES.append(f"{name}: got {got!r}, want {want!r}")


db.init_db()
conn = db.get_connection()
MAIN = "Founder Pr-I-Me"


def _content(cid, **kw):
    cols = {"content_id": cid, "pipeline": "main", "origin": "clickup",
            "clickup_status": "complete", **kw}
    conn.execute(f"INSERT INTO content ({','.join(cols)}) "
                 f"VALUES ({','.join(':'+k for k in cols)})", cols)


def _post(pid, **kw):
    cols = {"post_id": pid, "source": "sprout", "handle_type": "alt", **kw}
    conn.execute(f"INSERT INTO posts ({','.join(cols)}) "
                 f"VALUES ({','.join(':'+k for k in cols)})", cols)


def _sc(cid, caption):
    conn.execute("INSERT INTO content (content_id, title, pipeline, origin) "
                 "VALUES (?, ?, 'alt', 'sprout')", (cid, caption))


# Orphans:
#  o_new      -> verbatim caption match (title_exact) — the accept-path case
#  o_abstain  -> below-threshold, shortlist lands as ranked abstain
#  o_visual   -> pre-existing VISUAL proposal rows — must be skipped untouched
#  o_stamped  -> pre-existing TEXT rows carrying an accept stamp — never touched
_content("o_new", title="[IG] Reel - never bet against hunger | June - 2026",
         title_hook="never bet against hunger", platform="instagram",
         title_platform="instagram", title_format="reel",
         date_done="2026-06-10", title_month="2026-06",
         clickup_task_id="86task1", clickup_url="https://app.clickup.com/t/86task1")
# mildly similar to BOTH captions (0.30-0.72 band) -> ranked shortlist abstain
_content("o_abstain", title="[IG] Reel - never bet on trading cards | June - 2026",
         title_hook="never bet on trading cards", platform="instagram",
         title_platform="instagram", title_format="reel",
         date_done="2026-06-10", title_month="2026-06")
_content("o_visual", title="[IG] Reel - visually owned | June - 2026",
         title_hook="visually owned", platform="instagram",
         title_platform="instagram", title_format="reel",
         date_done="2026-06-10", title_month="2026-06")
_content("o_stamped", title="[IG] Reel - already accepted | June - 2026",
         title_hook="already accepted", platform="instagram",
         title_platform="instagram", title_format="reel",
         date_done="2026-06-10", title_month="2026-06")
# fn-round2 additions: visual ABSTAIN cases are no longer walls —
#  o_vtake -> text finds a verbatim caption (c3): TAKEOVER replaces the visual case
#  o_vaug  -> text only shortlists (c2 band): AUGMENT rows land at rank 100+
_content("o_vtake", title="[IG] Reel - words matter more than you think | June - 2026",
         title_hook="words matter more than you think", platform="instagram",
         title_platform="instagram", title_format="reel",
         date_done="2026-06-10", title_month="2026-06",
         clickup_task_id="86task2", clickup_url="https://app.clickup.com/t/86task2")
_content("o_vaug", title="[IG] Reel - never bet on trading cards | June - 2026",
         title_hook="never bet on trading cards", platform="instagram",
         title_platform="instagram", title_format="reel",
         date_done="2026-06-10", title_month="2026-06")

_sc("sprout:c1", "Never bet against hunger. #founderhq")
_post("instagram:c1", platform="instagram", handle=MAIN, post_format="INSTAGRAM_REEL",
      published_at="2026-06-12T10:00:00Z", permalink="https://www.instagram.com/reel/C1/",
      native_post_id="9001", content_id="sprout:c1")
_sc("sprout:c2", "Some entirely different caption about trading cards")
_post("instagram:c2", platform="instagram", handle=MAIN, post_format="INSTAGRAM_REEL",
      published_at="2026-06-13T10:00:00Z", permalink="https://www.instagram.com/reel/C2/",
      native_post_id="9002", content_id="sprout:c2")
_sc("sprout:c3", "Words matter more than you think. #founderhq")
_post("instagram:c3", platform="instagram", handle=MAIN, post_format="INSTAGRAM_REEL",
      published_at="2026-06-14T10:00:00Z", permalink="https://www.instagram.com/reel/C3/",
      native_post_id="9003", content_id="sprout:c3")
conn.commit()

# Pre-existing rows: one visual case, one stamped text case.
from scripts.run_title_orphans import ensure_schema  # noqa: E402
ensure_schema(conn)
VIS = ("o_visual", "igmed:555", "instagram:c2", 0, 4, 0.9, None, 0, 0, "match",
       "phash", "high", None, "igmed:555", "[IG] Reel - visually owned", "video",
       None, None, "https://www.instagram.com/reel/C2/", "2026-06-13T10:00:00Z",
       "INSTAGRAM_REEL", 10, "2026-06-20T00:00:00+00:00", None, None, None)
STAMPED = ("o_stamped", "9002", "instagram:c2", 0, None, None, None, 0, 0, "match",
           "title_exact", "high", None, "9002", "[IG] Reel - already accepted", "video",
           None, None, "https://www.instagram.com/reel/C2/", "2026-06-13T10:00:00Z",
           "INSTAGRAM_REEL", 0, "2026-06-20T00:00:00+00:00", "text", 0.99, "old rationale")
cols26 = ("orphan_content_id,candidate_media_id,candidate_post_id,rank,phash_distance,"
          "cosine,hook_hit,emb_top1,corroborated,decision,accepted_by,confidence,"
          "abstain_reason,matched_candidate_id,orphan_title,orphan_asset_type,"
          "orphan_image,candidate_image,candidate_permalink,candidate_published_at,"
          "candidate_format,tau,generated_at,method,text_score,rationale")
conn.execute(f"INSERT INTO match_proposals ({cols26}) VALUES ({','.join('?'*26)})", VIS)
conn.execute(f"INSERT INTO match_proposals ({cols26}) VALUES ({','.join('?'*26)})", STAMPED)
# two visual ABSTAIN cases (rank 0 abstain, no accept stamp)
for oid, media in (("o_vtake", "igmed:777"), ("o_vaug", "igmed:888")):
    conn.execute(
        f"INSERT INTO match_proposals ({cols26}) VALUES ({','.join('?'*26)})",
        (oid, media, "instagram:c2", 0, 20, 0.55, None, 0, 0, "abstain",
         None, None, "no_confident_layer", None, f"[IG] Reel - {oid}", "video",
         None, None, "https://www.instagram.com/reel/C2/", "2026-06-13T10:00:00Z",
         "INSTAGRAM_REEL", 10, "2026-06-20T00:00:00+00:00", None, None, None))
# ensure_schema owns the stamp columns now (review finding: triage reads
# accepted_at, which writethrough only ALTERs on the first human accept — a
# fresh table crashed the default dry-run). No manual ALTER needed.
check("ensure_schema created stamp columns",
      {"accepted_by_user", "accepted_at"}
      <= {r[1] for r in conn.execute("PRAGMA table_info(match_proposals)")}, True)
conn.execute("UPDATE match_proposals SET accepted_at='2026-06-21T00:00:00+00:00', "
             "accepted_by_user='someone@agency.com' WHERE orphan_content_id='o_stamped'")
conn.commit()
conn.close()

# ---------------- dry-run writes nothing ----------------
run(apply=False)
conn = db.get_connection()
check("dry-run row count unchanged",
      conn.execute("SELECT COUNT(*) FROM match_proposals").fetchone()[0], 4)
conn.close()

# ---------------- apply ----------------
run(apply=True, no_backup=True)
conn = db.get_connection()

rows = conn.execute("SELECT * FROM match_proposals WHERE orphan_content_id='o_new' "
                    "ORDER BY rank").fetchall()
check("o_new decided", len(rows) > 0, True)
head = dict(rows[0])
check("o_new tier", (head["decision"], head["accepted_by"], head["confidence"]),
      ("match", "title_exact", "high"))
check("o_new winner media id", head["matched_candidate_id"], "9001")
check("o_new candidate_post_id is the sprout post", head["candidate_post_id"], "instagram:c1")
check("o_new method", head["method"], "text")
check("o_new rationale present", bool(head["rationale"]), True)
check("o_new text_score", head["text_score"] is not None and head["text_score"] >= 0.93, True)

ab = conn.execute("SELECT * FROM match_proposals WHERE orphan_content_id='o_abstain' "
                  "ORDER BY rank").fetchall()
check("o_abstain rows are ranked abstains",
      all(r["decision"] == "abstain" for r in ab) and len(ab) >= 1, True)
check("o_abstain reason", ab[0]["abstain_reason"], "below_threshold")

vis = conn.execute("SELECT * FROM match_proposals WHERE orphan_content_id='o_visual'").fetchall()
check("visual case untouched", (len(vis), vis[0]["accepted_by"], vis[0]["method"]),
      (1, "phash", None))
st = conn.execute("SELECT * FROM match_proposals WHERE orphan_content_id='o_stamped'").fetchall()
check("stamped case untouched", (len(st), st[0]["rationale"]), (1, "old rationale"))

# ---------------- fn-round2: visual-abstain takeover + augment --------------
tk = conn.execute("SELECT * FROM match_proposals WHERE orphan_content_id='o_vtake' "
                  "ORDER BY rank").fetchall()
check("takeover head is a text match",
      (tk[0]["decision"], tk[0]["accepted_by"], tk[0]["method"], tk[0]["rank"]),
      ("match", "title_exact", "text", 0))
check("takeover winner is the verbatim-caption candidate",
      tk[0]["matched_candidate_id"], "9003")
check("takeover removed the visual rows",
      any(r["candidate_media_id"] == "igmed:777" for r in tk), False)

ag = conn.execute("SELECT * FROM match_proposals WHERE orphan_content_id='o_vaug' "
                  "ORDER BY rank").fetchall()
check("augment keeps the visual head",
      (ag[0]["decision"], ag[0]["abstain_reason"], ag[0]["method"], ag[0]["rank"]),
      ("abstain", "no_confident_layer", None, 0))
aug_rows = [r for r in ag if r["method"] == "text"]
check("augment rows landed at rank >= 100",
      bool(aug_rows) and all(r["rank"] >= 100 for r in aug_rows), True)
check("augment rows are abstain suggestions",
      all(r["decision"] == "abstain" for r in aug_rows), True)

# ---------------- refresh: text rows re-decide; stamps still respected ------
run(apply=True, no_backup=True)
conn2 = db.get_connection()
again = conn2.execute("SELECT COUNT(*) FROM match_proposals WHERE orphan_content_id='o_new'"
                      ).fetchone()[0]
check("refresh is idempotent (no dup rows)", again, len(rows))
again_aug = conn2.execute("SELECT COUNT(*) FROM match_proposals "
                          "WHERE orphan_content_id='o_vaug'").fetchone()[0]
check("augment refresh is idempotent", again_aug, len(ag))
again_tk = conn2.execute("SELECT COUNT(*) FROM match_proposals "
                         "WHERE orphan_content_id='o_vtake'").fetchone()[0]
check("takeover refresh is idempotent", again_tk, len(tk))
conn2.close()

# ---------------- queue + accept plan through the real app ----------------
conn.close()
from fastapi.testclient import TestClient  # noqa: E402
from web.api import app                    # noqa: E402
client = TestClient(app)

q = client.get("/api/review/queue").json()
by_id = {c["orphan_id"]: c for c in q["cases"]}
check("queue serves live rows", q["source"] != "pilot-fixtures", True)
# queue-global tau must come from a NON-text row (text rows carry tau=0; the
# first row in orphan order here IS a text case — regression pin for the guard)
check("queue tau skips text rows", q["tau"], 10)
c = by_id.get("o_new") or {}
check("queue tier for text case", (c.get("decision"), c.get("accepted_by")),
      ("match", "title_exact"))
check("queue rationale surfaced", bool(c.get("rationale")), True)
check("queue method surfaced", c.get("method"), "text")

case = client.get("/api/review/case/o_new").json()
check("case proposals carry text_score",
      case["proposals"][0]["evidence"].get("text_score") is not None, True)
# the text-tier review pane compares title_hook against the candidate's caption,
# so BOTH must reach the client (the pane has no imagery to fall back on)
check("case carries title_hook", case.get("title_hook"), "never bet against hunger")
check("case proposal carries caption",
      case["proposals"][0].get("caption"), "Never bet against hunger. #founderhq")

# accept preview: WRITE_ENABLED off -> 403 (the suggest-never-auto-write gate)
r = client.post("/api/review/accept/preview",
                json={"orphan_id": "o_new", "candidate_id": "9001"})
check("accept preview gated by WRITE_ENABLED", r.status_code, 403)

# with writes on, the plan resolves the live link from the runner's rows
os.environ["WRITE_ENABLED"] = "1"
r = client.post("/api/review/accept/preview",
                json={"orphan_id": "o_new", "candidate_id": "9001"})
check("preview ok", r.status_code, 200)
plan = r.json()
check("plan live_link resolves to the candidate permalink",
      plan.get("live_link"), "https://www.instagram.com/reel/C1/")
check("plan platform", plan.get("platform"), "instagram")
check("plan ready", plan.get("ready"), True)

# cross-case double-accept guard: once ANOTHER ticket claims the same post
# (URL-form drift and all), the plan must refuse — accepting would steal the
# mirrored posts row (review finding). The SAME orphan re-accepting stays fine.
conn = db.get_connection()
conn.execute("INSERT INTO content (content_id, title, pipeline, origin) "
             "VALUES ('othertask', '[IG] rival ticket', 'main', 'clickup')")
conn.execute("INSERT INTO posts (post_id, content_id, source, platform, permalink) "
             "VALUES ('ck_rival', 'othertask', 'clickup', 'instagram', "
             "'https://www.instagram.com/reel/C1/?hl=en')")
conn.commit(); conn.close()
r = client.post("/api/review/accept/preview",
                json={"orphan_id": "o_new", "candidate_id": "9001"})
plan = r.json()
check("claimed candidate refuses", plan.get("ready"), False)
check("claimed candidate names the holder",
      any("already linked to another ticket" in e for e in plan.get("errors", [])), True)
conn = db.get_connection()
conn.execute("UPDATE posts SET content_id = 'o_new' WHERE post_id = 'ck_rival'")
conn.commit(); conn.close()
r = client.post("/api/review/accept/preview",
                json={"orphan_id": "o_new", "candidate_id": "9001"})
check("same-orphan re-accept stays ready", r.json().get("ready"), True)
os.environ.pop("WRITE_ENABLED", None)

if FAILURES:
    print(f"FAIL ({len(FAILURES)}):")
    for f in FAILURES:
        print("  -", f)
    sys.exit(1)
print("OK — triage, insert shape, refresh, dry-run, queue surfacing, accept plan")

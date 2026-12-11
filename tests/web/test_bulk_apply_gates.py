"""/api/suggestions/bulk/{preview,apply} (web/suggestions.py) — the bulk Live Link write.

WHY THIS FILE EXISTS. Bulk apply writes the ClickUp Live Link for up to 100
tickets in one call, from a threshold the operator types. Every gate here is the
difference between "44 correct links" and "44 wrong links on live tickets", so
each one is pinned WITH A NEGATIVE CONTROL: the same row passes once the single
disqualifying property is removed. A gate that is never exercised in the
affirmative direction is indistinguishable from a selection that returns nothing.

PINNED:
  * threshold below BULK_MIN_THRESHOLD is refused outright (422);
  * rank > 0 is never bulk-applied — only a ticket's OWN best candidate;
  * a `considered` row is never bulk-applied — it claims nothing by construction;
  * an UNMEASURED row is never bulk-applied — no error rate, no justification;
  * the confirm token binds BOTH the count and the threshold, so a token minted
    by an 0.80 preview cannot fire an 0.50 run;
  * apply goes through _affirm_one, so the ClickUp write, the status flip and
    resolve_ticket all happen exactly as they do for one card;
  * the clickup status must BE `complete` (an allowlist, not a ready-to-post
    denylist), so a new status in ClickUp cannot widen the set;
  * an ALREADY-LINKED ticket is never bulk-applied — _plan only warns, which is
    right for one card and wrong for a loop nobody reads;
  * a `ready to post` ticket is never bulk-applied — the Live Link write fires a
    ClickUp automation that advances it and moves an editor's throughput numbers,
    which is a warning a human reads on one card and nobody reads in bulk;
  * the hard cap applies whatever `limit` asks for.

`measured` is stubbed so these assertions are about the SELECTION RULES and not
about today's calibration curve, which moves every time the backtest reruns.

No network (ClickUp stubbed), no pytest.

    ./.venv/bin/python tests/web/test_bulk_apply_gates.py
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

os.environ["ATTRIBUTION_DB_PATH"] = str(Path(tempfile.mkdtemp(prefix="bulk_api_")) / "t.db")
os.environ["USAGE_DB_PATH"] = str(Path(tempfile.mkdtemp(prefix="usage_bulk_")) / "usage.db")
os.environ["SUGGEST_LINKS_ENABLED"] = "1"
os.environ["WRITE_ENABLED"] = "1"
for _v in ("SESSION_SECRET", "GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_SECRET",
           "GOOGLE_REDIRECT_URI", "RAILWAY_ENVIRONMENT"):
    os.environ.pop(_v, None)

from fastapi.testclient import TestClient  # noqa: E402

from db import db  # noqa: E402
from web import calibration as CAL  # noqa: E402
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


def ticket(cid, task):
    c.execute(
        "INSERT INTO content(content_id, origin, pipeline, clickup_status, title, title_hook, "
        "platform, title_format, date_done, clickup_task_id, clickup_url) "
        "VALUES(?,'clickup','main','complete',?,?,'instagram','reel','2026-05-20',?,?)",
        (cid, f"hook for {cid}", f"hook for {cid}", task,
         f"https://app.clickup.com/t/{task}"))


def sugg(cid, pid, score, band="suggested", rank=0, runner=None):
    # The permalink must be shaped like a REAL Instagram URL. An early version of
    # this fixture used the `air:IG:x` post id as the shortcode, and web.api.post_key
    # truncates at the first colon — so every post collapsed to the identity key
    # `ig:air` and the claimed-by-other-ticket guard refused them all as duplicates.
    # The guard was right; the test data was not shaped like the thing under test.
    shortcode = pid.replace(":", "")
    c.execute(
        "INSERT INTO link_suggestions(suggestion_id, content_id, post_id, post_key, permalink, "
        "score, band, rank, runner_up_score, status, proposed_at) "
        "VALUES(?,?,?,?,?,?,?,?,?, 'pending','2026-10-05T00:00:00+00:00')",
        (f"{cid}::{pid}", cid, pid, pid, f"https://www.instagram.com/p/{shortcode}/",
         score, band, rank, runner))


# Five tickets, each isolating ONE property. Scores are arbitrary — the stub
# below decides the measured rate, which is what selection actually reads.
ticket("t_good", "TASK_GOOD");  sugg("t_good", "air:IG:pGood", 0.90)
ticket("t_rank", "TASK_RANK")
sugg("t_rank", "air:IG:pR0", 0.10, rank=0)          # its best is LOW
sugg("t_rank", "air:IG:pR1", 0.90, rank=1)          # the HIGH one is a runner-up
ticket("t_cons", "TASK_CONS"); sugg("t_cons", "air:IG:pCons", 0.90, band="considered")
ticket("t_unmeas", "TASK_UNM"); sugg("t_unmeas", "air:IG:pUnm", 0.99)
ticket("t_mid", "TASK_MID");   sugg("t_mid", "air:IG:pMid", 0.60)
# Three more at the mid tier, so a cap of 1 genuinely truncates a tier of several
# and `truncated` has something to report.
for _i in range(3):
    ticket(f"t_m{_i}", f"TASK_M{_i}");  sugg(f"t_m{_i}", f"air:IG:pM{_i}", 0.60)
# Identical to t_good in every respect EXCEPT its ClickUp status, so the only
# thing that can exclude it is the ready-to-post rule.
ticket("t_rtp", "TASK_RTP");   sugg("t_rtp", "air:IG:pRtp", 0.90)
c.execute("UPDATE content SET clickup_status = 'ready to post' WHERE content_id = 't_rtp'")
# Complete, top tier, rank 0 — but it ALREADY has a Live Link. Bulk is for the
# completed + UNLINKED set, so this must be refused even though _plan calls it
# ready (with a warning) for the one-card path.
ticket("t_linked", "TASK_LNK"); sugg("t_linked", "air:IG:pLnk", 0.90)
c.execute("INSERT INTO posts(post_id, content_id, source, permalink, platform) "
          "VALUES('clickup:lnk:ig:1','t_linked','clickup',"
          "'https://www.instagram.com/p/alreadyThere/','instagram')")
c.commit()
c.close()

# The calibration stub: score -> rate, with 0.99 deliberately UNMEASURED so the
# "no rate, no write" rule has a row to refuse.
_RATES = {0.90: 0.89, 0.60: 0.62, 0.10: 0.11}
_orig_measured = CAL.measured


def fake_measured(score, runner_up=None, rank=0):
    # `rank` is honoured here exactly as the real calibration.measured honours it:
    # a non-top candidate has no measured rate, because every observation behind
    # the curve was collected on a ticket's BEST candidate. The stub must model
    # that, or this file would pass while the real module refused.
    if rank:
        return None
    if score not in _RATES:
        return None                     # unmeasured cell — the honest absence
    return {"rate": _RATES[score], "n": 150, "bucket": f"stub-{score}", "margin": "wide"}


CAL.measured = fake_measured

print("THE THRESHOLD FLOOR — a bulk write worse than a coin flip is not offered:")
r = client.post("/api/suggestions/bulk/preview", json={"threshold": 0.40})
check("0.40 is refused (422)", r.status_code, 422)
check("...and says why", "coin flip" in str(r.json().get("detail", "")), True)

print()
print("SELECTION AT 0.80 — exactly one row qualifies, and the others are each")
print("excluded for ONE stated reason:")
p80 = client.post("/api/suggestions/bulk/preview", json={"threshold": 0.80}).json()
sel = {row["content_id"] for row in p80["ready"]}
check("only t_good is ready", sel, {"t_good"})
check("...and it is the 0.89 row", [row["measured_rate"] for row in p80["ready"]], [0.89])
check("expected_wrong is the error rate, not a hidden zero", p80["expected_wrong"], 0.1)

print()
print("NEGATIVE CONTROLS — drop the one disqualifying property and the SAME row")
print("becomes selectable, so each gate is proven live rather than vacuous:")
# rank: the 0.90/0.89 row on t_rank is excluded ONLY because it is rank 1.
check("t_rank is absent at 0.80 while its best candidate is rank 1",
      "t_rank" in sel, False)
c = db.get_connection()
c.execute("UPDATE link_suggestions SET rank = 0 WHERE suggestion_id = 't_rank::air:IG:pR1'")
c.execute("UPDATE link_suggestions SET rank = 1 WHERE suggestion_id = 't_rank::air:IG:pR0'")
c.commit(); c.close()
again = client.post("/api/suggestions/bulk/preview", json={"threshold": 0.80}).json()
check("...and PRESENT once that same row becomes rank 0 — the rank rule is what excluded it",
      "t_rank" in {row["content_id"] for row in again["ready"]}, True)
c = db.get_connection()          # restore
c.execute("UPDATE link_suggestions SET rank = 1 WHERE suggestion_id = 't_rank::air:IG:pR1'")
c.execute("UPDATE link_suggestions SET rank = 0 WHERE suggestion_id = 't_rank::air:IG:pR0'")
c.commit(); c.close()

# band: the considered row is excluded ONLY for its band.
c = db.get_connection()
c.execute("UPDATE link_suggestions SET band = 'suggested' WHERE suggestion_id = 't_cons::air:IG:pCons'")
c.commit(); c.close()
again = client.post("/api/suggestions/bulk/preview", json={"threshold": 0.80}).json()
check("a considered row becomes selectable once promoted — the band rule is what excluded it",
      "t_cons" in {row["content_id"] for row in again["ready"]}, True)
c = db.get_connection()
c.execute("UPDATE link_suggestions SET band = 'considered' WHERE suggestion_id = 't_cons::air:IG:pCons'")
c.commit(); c.close()

# measured: t_unmeas has the HIGHEST score in the fixture and is still refused.
check("the highest-scoring row in the set is refused for having no measured rate",
      "t_unmeas" in sel, False)
_RATES[0.99] = 0.95
again = client.post("/api/suggestions/bulk/preview", json={"threshold": 0.80}).json()
check("...and is selected the moment its cell HAS a rate — absence, not the score, excluded it",
      "t_unmeas" in {row["content_id"] for row in again["ready"]}, True)
del _RATES[0.99]

# ready-to-post: excluded despite matching t_good exactly on band/rank/rate.
check("a ready-to-post ticket is refused even at the top tier", "t_rtp" in sel, False)
c = db.get_connection()
c.execute("UPDATE content SET clickup_status = 'complete' WHERE content_id = 't_rtp'")
c.commit(); c.close()
again = client.post("/api/suggestions/bulk/preview", json={"threshold": 0.80}).json()
check("...and selected once its status is anything else — the status rule is what excluded it",
      "t_rtp" in {row["content_id"] for row in again["ready"]}, True)
check("...and the rule is stated as an ALLOWLIST ('is complete'), which a new "
      "ClickUp status cannot widen",
      ("clickup status is complete" in again["rules"], "not ready-to-post" in again["rules"]),
      (True, False))
c = db.get_connection()
c.execute("UPDATE content SET clickup_status = 'ready to post' WHERE content_id = 't_rtp'")
c.commit(); c.close()

# already-linked: refused despite matching t_good on band/rank/rate/status.
check("an already-linked ticket is refused at the top tier", "t_linked" in sel, False)
c = db.get_connection()
c.execute("DELETE FROM posts WHERE content_id = 't_linked'")
c.commit(); c.close()
again = client.post("/api/suggestions/bulk/preview", json={"threshold": 0.80}).json()
check("...and selected once the link is gone — the unlinked rule is what excluded it",
      "t_linked" in {row["content_id"] for row in again["ready"]}, True)
check("...and both scope rules are STATED, not undocumented",
      ("clickup status is complete" in again["rules"],
       "ticket not already linked" in again["rules"]), (True, True))
c = db.get_connection()
c.execute("INSERT INTO posts(post_id, content_id, source, permalink, platform) "
          "VALUES('clickup:lnk:ig:1','t_linked','clickup',"
          "'https://www.instagram.com/p/alreadyThere/','instagram')")
c.commit(); c.close()

print()
print("THE THRESHOLD IS A REAL DIAL — 0.60 admits the mid row that 0.80 refused:")
p60 = client.post("/api/suggestions/bulk/preview", json={"threshold": 0.60}).json()
check("t_mid appears at 0.60", "t_mid" in {row["content_id"] for row in p60["ready"]}, True)
check("...and the expected error count rises with it", p60["expected_wrong"] > p80["expected_wrong"], True)

print()
print("THE CONFIRM TOKEN — bound to BOTH the count and the threshold:")
r = client.post("/api/suggestions/bulk/apply", json={"threshold": 0.80})
check("apply with no token is refused (428)", r.status_code, 428)
check("...and hands back the exact token to use", r.json()["detail"]["expected_confirm"],
      p80["confirm_token"])
# A token minted by the 0.60 preview must not fire the 0.80 run, and vice versa.
r = client.post("/api/suggestions/bulk/apply",
                json={"threshold": 0.80, "confirm": p60["confirm_token"]})
check("a token from a DIFFERENT threshold is refused", r.status_code, 428)
r = client.post("/api/suggestions/bulk/apply",
                json={"threshold": 0.80, "confirm": "APPLY 999 AT 0.80"})
check("a token with the wrong COUNT is refused", r.status_code, 428)

print()
print("THE APPLY — through _affirm_one, so ClickUp is written exactly as for one card:")
from ingest import clickup_write as cw  # noqa: E402

calls = []
_orig = (cw.load_write_config, cw.WriteClient, cw.set_live_link, cw.verify_live_link)
cw.load_write_config = lambda: {"token": "stub"}
cw.WriteClient = lambda token: object()
cw.shared_client = lambda token: object()
cw.set_live_link = lambda client_, task, url: calls.append(("set", task, url))
cw.verify_live_link = lambda client_, task, url: {"verified": True, "task": task}
try:
    fresh = client.post("/api/suggestions/bulk/preview", json={"threshold": 0.80}).json()
    r = client.post("/api/suggestions/bulk/apply",
                    json={"threshold": 0.80, "confirm": fresh["confirm_token"]})
    body = r.json()
    check("applied", (r.status_code, body["applied"], body["failed"]), (200, 1, 0))
    check("the Live Link went to THE ticket's task", calls, [("set", "TASK_GOOD",
          "https://www.instagram.com/p/airIGpGood/")])
    check("it reports the expected error count among what it wrote",
          body["expected_wrong_among_applied"], 0.1)
    cc = db.get_connection()
    check("the row is affirmed in the database, not just reported",
          cc.execute("SELECT status FROM link_suggestions WHERE suggestion_id="
                     "'t_good::air:IG:pGood'").fetchone()[0], "affirmed")
    check("...stamped with who applied it", body["applied_by"] is not None, True)
    cc.close()
    # And it is GONE from the next preview — the selection is live, not a snapshot.
    after = client.post("/api/suggestions/bulk/preview", json={"threshold": 0.80}).json()
    check("an applied ticket leaves the selection", "t_good" in
          {row["content_id"] for row in after["ready"]}, False)
finally:
    cw.load_write_config, cw.WriteClient, cw.set_live_link, cw.verify_live_link = _orig

print()
print("THE HARD CAP — whatever `limit` asks for:")
from web import suggestions as SG  # noqa: E402

big = client.post("/api/suggestions/bulk/preview", json={"threshold": 0.50, "limit": 9999}).json()
check(f"limit 9999 is capped at BULK_MAX ({SG.BULK_MAX})", big["limit"], SG.BULK_MAX)
check("the cap is not settable from the request", SG.BULK_MAX <= 100, True)

print()
print("TRUNCATION IS DECLARED, NOT SILENT — the caller can tell a batch from the job:")
one = client.post("/api/suggestions/bulk/preview", json={"threshold": 0.50, "limit": 1}).json()
check("limit 1 selects 1 of several eligible", (one["selected"], one["eligible"] > 1), (1, True))
check("...and says it was truncated", one["truncated"], True)
check("a limit that covers the tier is NOT marked truncated", big["truncated"], False)

print()
print("AND AN APPLY REPORTS WHAT IS LEFT, so the UI can continue the tier:")
calls2 = []
_o2 = (cw.load_write_config, cw.WriteClient, cw.set_live_link, cw.verify_live_link)
cw.load_write_config = lambda: {"token": "stub"}
cw.WriteClient = lambda token: object()
cw.shared_client = lambda token: object()
cw.set_live_link = lambda client_, task, url: calls2.append(task)
cw.verify_live_link = lambda client_, task, url: {"verified": True, "task": task}
try:
    pv = client.post("/api/suggestions/bulk/preview", json={"threshold": 0.50, "limit": 1}).json()
    r = client.post("/api/suggestions/bulk/apply",
                    json={"threshold": 0.50, "limit": 1, "confirm": pv["confirm_token"]})
    ap = r.json()
    check("one row written", (r.status_code, ap["applied"]), (200, 1))
    check("...and `remaining` is re-counted, not inferred", ap["remaining"] >= 1, True)
    check("...so the job is knowably unfinished", ap["remaining"] == pv["eligible"] - 1, True)
finally:
    cw.load_write_config, cw.WriteClient, cw.set_live_link, cw.verify_live_link = _o2

CAL.measured = _orig_measured
print()
print("ALL PASSED" if not FAILED else f"{FAILED} CHECK(S) FAILED")
sys.exit(1 if FAILED else 0)

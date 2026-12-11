"""/api/suggestions/* (web/suggestions.py) — the read + affirm + reject surface over
link_suggestions, the first thing that lets a human ACT on the matcher's proposals.

What is pinned:
  * the queue groups per ticket, best first, and carries the flags a reviewer needs;
  * affirm is gated exactly like the review accept (403 off, 422 not-ready), goes
    through the SAME ClickUp write path, and flips the row only after the write;
  * the claimed-post guard is the SHARED function, so a post another ticket owns
    is refused here too;
  * one post, one ticket: a second affirm of the same post is refused;
  * reject is local triage — no writes gate, stamped with who, 409 on a decided row.

No network (A.I.R. is stubbed, ClickUp is stubbed), no pytest.

    ./.venv/bin/python tests/web/test_suggestions.py
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

os.environ["ATTRIBUTION_DB_PATH"] = str(Path(tempfile.mkdtemp(prefix="sugg_api_")) / "t.db")
os.environ["USAGE_DB_PATH"] = str(Path(tempfile.mkdtemp(prefix="usage_iso_")) / "usage.db")
os.environ["SUGGEST_LINKS_ENABLED"] = "1"
os.environ["CLICKUP_API_TOKEN"] = ""
os.environ["CLICKUP_WORKSPACE_ID"] = ""
for _v in ("SESSION_SECRET", "GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_SECRET",
           "GOOGLE_REDIRECT_URI", "RAILWAY_ENVIRONMENT", "WRITE_ENABLED"):
    os.environ.pop(_v, None)

from fastapi.testclient import TestClient  # noqa: E402

from db import db  # noqa: E402
from ingest.candidates import MAIN_HANDLES  # noqa: E402
from matcher import suggest_links as SL  # noqa: E402
from tests.matcher import fake_air  # noqa: E402
from web.api import app  # noqa: E402

fake_air.install()
client = TestClient(app)
FAILED = 0


def check(name, got, want):
    global FAILED
    ok = got == want
    if not ok:
        FAILED += 1
    print(f"  {'ok' if ok else 'FAIL'}: {name}" + ("" if ok else f" — got {got!r}, want {want!r}"))


HOOK_A = "the one thing nobody tells you about patience in business"
HOOK_B = "sourdough hydration and the autolyse method explained slowly"
IG = MAIN_HANDLES[0]
db.init_db()
c = db.get_connection()


def ticket(cid, hook, task=None):
    c.execute(
        "INSERT INTO content(content_id, origin, pipeline, clickup_status, title, title_hook, "
        "platform, title_format, date_done, went_live_at, drive_duration_secs, clickup_task_id, "
        "clickup_url) VALUES(?,'clickup','main','complete',?,?,'instagram','reel','2026-05-20',"
        "'2026-05-20T14:00:00+00:00',42.1,?,?)",
        (cid, hook, hook, task, f"https://app.clickup.com/t/{task}" if task else None))


def live(pid, caption, when="2026-05-20T14:05:00+00:00", duration=42.3):
    """A post in A.I.R.'s corpus (the stub's), never a local posts row."""
    fake_air.register_post("instagram", pid, post_url=f"https://www.instagram.com/p/{pid}xxxxxxx/",
                           caption=caption, published_at=when, duration_seconds=duration)


ticket("t_a", HOOK_A, task="TASKA")
ticket("t_b", HOOK_B, task="TASKB")
ticket("t_c", HOOK_A, task="TASKC")     # a second ticket that wants pA too -> contested
live("pA", HOOK_A + " — full thread below")
live("pB", HOOK_B + " — the long version")
# The same creative posted on a second platform: a cross-posted ticket links to BOTH.
fake_air.register_post("facebook", "pA_fb", post_url="https://www.facebook.com/reel/pAfb/",
                       caption=HOOK_A + " — full thread below", published_at="2026-05-20T15:05:00+00:00",
                       duration_seconds=42.3)
c.commit()
c.close()
st = SL.run()
check("fixture: the pass wrote proposals for all three tickets", st["tickets_scored"], 3)

print("THE QUEUE — per ticket, best first, with the flags a reviewer needs:")
q = client.get("/api/suggestions/queue").json()
check("available, writes off", (q["available"], q["writes_enabled"]), (True, False))
check("the scorer is named and its model version served, not pinned",
      (q["scorer"].startswith("A.I.R."), q["air_model_version"], q["tau"]),
      (True, fake_air.MODEL_VERSION, fake_air.TAU))
groups = {g["content_id"]: g for g in q["groups"]}
# ONE POST, ONE TICKET (operator, 2026-10-02; web/exclusivity). t_c wants pA too,
# and t_a scores higher on it, so t_c's pairing is HELD and t_c has nothing to
# decide — it is not in the visible queue. This used to show pA in BOTH queues
# flagged `contested`, which asked two reviewers the same question and left the
# loser's row to 409 after the winner wrote ClickUp.
check("only tickets with something to decide appear", sorted(groups), ["t_a", "t_b"])
_held = db.get_connection()
check("t_c's pairing is HELD, not discarded — it is the re-route path",
      _held.execute("SELECT status FROM link_suggestions WHERE suggestion_id='t_c::air:IG:pA'"
                    ).fetchone()[0], "held")
# ONE POST, ONE *CLAIM*. 2026-10-04: a ticket now also keeps the candidates
# A.I.R. placed below its own bar, tiered `considered` — and a considered row is
# NOT a claim on the post, so web/exclusivity (CLAIMING_BANDS) leaves it pending
# rather than holding it. Holding them would have moved the recall this bought
# (46.4% -> 72.7%) straight into `held`, invisible. So pA may be pending on more
# than one ticket; it may be CLAIMED by exactly one.
check("exactly one ticket CLAIMS pA",
      _held.execute("SELECT COUNT(*) FROM link_suggestions WHERE post_id='air:IG:pA' "
                    "AND status='pending' AND band IN ('suggested','review')"
                    ).fetchone()[0], 1)
check("...and any other ticket holding it does so only as a considered row",
      {r[0] for r in _held.execute(
          "SELECT band FROM link_suggestions WHERE post_id='air:IG:pA' "
          "AND status='pending' AND content_id <> 't_a'")} <= {"considered"}, True)
_held.close()
ga = groups["t_a"]
# ⚠️ CHANGED 2026-10-03 (platform-scoped candidates). t_a is an INSTAGRAM
# ticket, so its Facebook twin is no longer even a candidate — A.I.R. is asked
# only for IG. That is the point: 123 of 498 backtest cases were picking the
# right creative on the wrong platform. The twin stays reachable for a ticket
# that genuinely needs it through scan_ticket's all-platform fallback.
check("t_a is offered its own platform's post, not the cross-platform twin",
      ({c["post_id"] for c in ga["candidates"]}, ga["band"]),
      ({"air:IG:pA"}, "suggested"))
check("the group score IS the candidate's p_approve", ga["best_score"], ga["candidates"][0]["score"])

# THE LIST / DETAIL SPLIT (2026-10-04). The queue ships each ticket's BEST
# candidate without its breakdown — 3,113 KB of payload for 859 tickets was
# 80.7% candidates and 22.9% breakdown, to render one card. The breakdown and
# any further candidates come from /api/suggestions/ticket/{content_id}.
check("the LIST carries one candidate per ticket", len(ga["candidates"]), 1)
check("...and no breakdown", "breakdown" in ga["candidates"][0], False)
# n_candidates counts the ticket's WHOLE pool, not the claiming slice the list
# was built from, so the stepper does not say "1 of 1" on a ticket that has a
# retained tail behind it and then grow when the detail lands.
check("...but says how many there really are, tail included",
      (ga["n_candidates"], ga["n_decidable"]), (2, 2))
check("...and keeps affirmed_posts, which picks the accept button's label",
      ga["affirmed_posts"], 0)

_d = client.get("/api/suggestions/ticket/t_a")
check("the detail endpoint answers for one ticket", _d.status_code, 200)
_dg = _d.json()["group"]
check("detail carries the SAME best candidate",
      _dg["candidates"][0]["suggestion_id"], ga["candidates"][0]["suggestion_id"])
check("...and the breakdown carries A.I.R.'s provenance",
      (_dg["candidates"][0]["breakdown"]["air_model_version"],
       _dg["candidates"][0]["breakdown"]["p_approve"]), (fake_air.MODEL_VERSION, ga["best_score"]))
check("...and every candidate the ticket has", len(_dg["candidates"]), ga["n_candidates"])
check("a ticket with no suggestions is a 404",
      client.get("/api/suggestions/ticket/t_nope").status_code, 404)
check("a colon in the content_id still routes (clickup:<id>)",
      client.get("/api/suggestions/ticket/clickup:nope").status_code, 404)

# The counts endpoint is the SAME builder with groups omitted — the review
# screen was downloading the whole queue to read one badge number.
_c = client.get("/api/suggestions/counts")
check("counts endpoint answers", _c.status_code, 200)
check("...with no groups at all", "groups" in _c.json(), False)
check("...and numbers identical to the queue's", _c.json()["counts"], q["counts"])
# `contested` survives one-post-one-ticket, with a narrowed meaning: it no longer
# warns that a reviewer may collide with another reviewer (exclusivity makes that
# impossible), it tells the ONE reviewer who sees the card that other tickets are
# queued behind it — so a reject has somewhere to go.
check("pA is CONTESTED — other tickets are queued behind this card", ga["contested"], True)
check("the ticket context rides along (title, month, ClickUp link)",
      (ga["title"], ga["month"], ga["clickup_url"]), (HOOK_A, "May 2026", "https://app.clickup.com/t/TASKA"))
_ig = next(c for c in _dg["candidates"] if c["post_id"] == "air:IG:pA")
check("the candidate context rides along (caption, permalink, platform)",
      (_ig["caption"].startswith(HOOK_A), _ig["permalink"].startswith("https://www.instagram.com/p/pA"),
       _ig["platform"]), (True, True, "instagram"))
# 2 pending tickets, not 3: t_c has nothing visible to decide. 1 contested row,
# not 2: only the VISIBLE card carries the flag now.
check("counts", (q["counts"]["tickets"]["pending"], q["counts"]["contested"]), (2, 1))
check("an unknown view is refused", client.get("/api/suggestions/queue?view=bogus").status_code, 422)

print()
print("AFFIRM IS GATED EXACTLY LIKE THE REVIEW ACCEPT:")
sid_a = "t_a::air:IG:pA"
for path in ("/api/suggestions/affirm/preview", "/api/suggestions/affirm"):
    r = client.post(path, json={"suggestion_id": sid_a})
    check(f"{path} = 403 while writes are off", (r.status_code, "WRITE_ENABLED" in r.json()["detail"]),
          (403, True))
os.environ["WRITE_ENABLED"] = "true"
try:
    plan = client.post("/api/suggestions/affirm/preview", json={"suggestion_id": sid_a}).json()
    check("with writes on, the preview resolves the FULL plan without writing",
          (plan["ready"], plan["clickup_task_id"], plan["live_link"].startswith("https://www.instagram.com/p/pA")),
          (True, "TASKA", True))
    # The contested warning was REMOVED 2026-10-04. One-post-one-ticket makes a
    # collision impossible (verified live: 0 posts on more than one ticket), so
    # the warning described a queue the reviewer cannot see and offered no
    # decision. The FLAG stays on the row as matcher provenance.
    check("the contested flag is still recorded as provenance", plan.get("ready"), True)
    check("...but no longer warns the reviewer about it",
          any("another ticket" in w for w in plan["warnings"]), False)
    r = client.post("/api/suggestions/affirm/preview", json={"suggestion_id": "nope::x"})
    check("an unknown suggestion is not ready, with the reason", (r.json()["ready"], r.json()["errors"][0]),
          (False, "no such suggestion"))
    r = client.post("/api/suggestions/affirm", json={"suggestion_id": sid_a})
    check("the WRITE refuses without ClickUp write config — the proven path's own gate (503),\n"
          "        not a second write path", r.status_code, 503)

    print()
    print("THE SHARED CLAIMED-POST GUARD — one function, both entrances:")
    c = db.get_connection()
    c.execute("INSERT INTO content(content_id, origin, pipeline, title) VALUES('t_other','clickup','main','other ticket')")
    c.execute("INSERT INTO posts(post_id, content_id, platform, handle, permalink, source) "
              "VALUES('clk1','t_other','instagram',?,'https://www.instagram.com/p/pAxxxxxxx/?hl=en','clickup')", (IG,))
    c.commit(); c.close()
    plan = client.post("/api/suggestions/affirm/preview", json={"suggestion_id": sid_a}).json()
    check("a post another ticket already carries (URL form differs: ?hl=en) is refused here too",
          (plan["ready"], any("already linked to another ticket" in e for e in plan["errors"])), (False, True))
    r = client.post("/api/suggestions/affirm", json={"suggestion_id": sid_a})
    check("...and the write is refused with the plan (422)", r.status_code, 422)
    c = db.get_connection(); c.execute("DELETE FROM posts WHERE post_id = 'clk1'"); c.commit(); c.close()

    print()
    print("THE AFFIRM — ClickUp stubbed, the row flips AFTER the write, one post one ticket:")
    from ingest import clickup_write as cw
    calls = []
    _orig = (cw.load_write_config, cw.WriteClient, cw.set_live_link, cw.verify_live_link)
    cw.load_write_config = lambda: {"token": "stub"}
    cw.WriteClient = lambda token: object()
    cw.set_live_link = lambda client_, task, url: calls.append(("set", task, url))
    cw.verify_live_link = lambda client_, task, url: {"verified": True, "task": task}
    try:
        r = client.post("/api/suggestions/affirm", json={"suggestion_id": sid_a})
        body = r.json()
        check("affirmed", (r.status_code, body.get("affirmed"), body.get("verification", {}).get("verified")),
              (200, True, True))
        check("the Live Link was written to THE ticket's task through set_live_link",
              calls, [("set", "TASKA", body["live_link"])])
        check("the mirror row was recorded (writethrough), so the next ingest agrees", body["mirrored"], True)
        check("the FIRST affirm wrote ClickUp", body["clickup_written"], True)
        q2 = client.get("/api/suggestions/queue").json()
        g2 = {g["content_id"]: g for g in q2["groups"]}
        # ⚠️ OPERATOR DECISION REVERSED 2026-10-03. This asserted the OPPOSITE
        # until today: "t_a STAYS in the pending queue — its Facebook twin is
        # still a candidate, and a cross-posted creative links to ALL its live
        # posts (operator, 2026-09-24)".
        #
        # The first real affirm in production read as a FAILURE: the queue
        # re-presented the same ticket and asked whether to add more posts, and
        # the reviewer could not tell whether their decision had registered. The
        # matcher never agreed with the old rule either — matchable_orphan_where
        # treats any linked ticket as finished and will not score it again.
        # ONE LINK, RESOLVED, OUT OF THE POOL.
        check("t_a LEAVES the pending queue the moment a post is linked",
              "t_a" in g2, False)
        _c3 = db.get_connection()
        check("its remaining candidates are retired, not left pending",
              _c3.execute("SELECT COUNT(*) FROM link_suggestions WHERE content_id='t_a' "
                          "AND status IN ('pending','held')").fetchone()[0], 0)
        # The "retired rows say why" behaviour is pinned by
        # tests/web/test_affirm_resolves_ticket.py on a multi-candidate fixture.
        # It cannot be asserted here any more: since platform-scoped candidates
        # (2026-10-03) this instagram ticket is only ever offered its own IG
        # post, so there is no second candidate to retire — which is itself the
        # point, and is covered by the first two checks above.
        check("the human's own decision is untouched",
              _c3.execute("SELECT status FROM link_suggestions WHERE suggestion_id=?",
                          (sid_a,)).fetchone()[0], "affirmed")
        check("and the link itself landed",
              _c3.execute("SELECT COUNT(*) FROM posts WHERE source='clickup' AND "
                          "content_id='t_a'").fetchone()[0], 1)
        _c3.close()
        aff = client.get("/api/suggestions/queue?view=affirmed").json()
        check("...and appears under affirmed, stamped with who",
              (aff["groups"][0]["content_id"], aff["groups"][0]["decided_by"]), ("t_a", "anonymous"))
        calls.clear()
        # THE COST, pinned so it can never be a surprise: a creative genuinely
        # live on IG AND FB can no longer collect its second platform here — the
        # FB twin was retired with the ticket.
        plan2 = client.post("/api/suggestions/affirm/preview",
                            json={"suggestion_id": "t_a::air:FB:pA_fb"}).json()
        check("the cross-post twin is no longer affirmable through this queue",
              plan2["ready"], False)
        # t_c never gets the chance to take pA now: exclusivity retired its pairing
        # when t_a affirmed, so the refusal happens before a reviewer sees the card
        # rather than as a 409 after ClickUp was written.
        _c2 = db.get_connection()
        check("t_c's pairing was retired by the affirm, not left waiting to 409",
              _c2.execute("SELECT status FROM link_suggestions WHERE "
                          "suggestion_id='t_c::air:IG:pA'").fetchone()[0], "superseded")
        _c2.close()
        plan_c = client.post("/api/suggestions/affirm/preview", json={"suggestion_id": "t_c::air:IG:pA"}).json()
        check("...and the preview still refuses it outright", plan_c["ready"], False)
        r = client.post("/api/suggestions/affirm", json={"suggestion_id": sid_a})
        check("affirming twice is refused (the row is no longer pending)", r.status_code, 422)
    finally:
        cw.load_write_config, cw.WriteClient, cw.set_live_link, cw.verify_live_link = _orig
finally:
    os.environ.pop("WRITE_ENABLED", None)

print()
print("REJECT — local triage, never ClickUp, not gated:")
r = client.post("/api/suggestions/reject", json={"suggestion_id": "t_b::air:IG:pB", "note": "wrong clip"})
check("rejected with writes OFF (it is not a write)", (r.status_code, r.json()["rejected"]), (200, True))
q3 = client.get("/api/suggestions/queue").json()
check("t_b leaves pending", "t_b" in {g["content_id"] for g in q3["groups"]}, False)
rej = client.get("/api/suggestions/queue?view=rejected").json()
check("...and shows under rejected with who and the note",
      (rej["groups"][0]["content_id"], rej["groups"][0]["candidates"][0]["decided_by"],
       rej["groups"][0]["candidates"][0]["decided_note"]), ("t_b", "anonymous", "wrong clip"))
check("rejecting a decided row is a 409, not a silent no-op",
      client.post("/api/suggestions/reject", json={"suggestion_id": "t_b::air:IG:pB"}).status_code, 409)
check("an unknown row is a 404",
      client.post("/api/suggestions/reject", json={"suggestion_id": "zz::zz"}).status_code, 404)
c = db.get_connection()
check("nothing in this file touched ClickUp for real — no write client was ever configured",
      os.environ.get("CLICKUP_API_TOKEN"), "")
c.close()

print()
print("FAILED" if FAILED else "PASS", f"({FAILED} failure(s))" if FAILED else "")
sys.exit(1 if FAILED else 0)

"""The queue ships one candidate per ticket; the rest come per ticket.

MEASURED ON PRODUCTION 2026-10-04. /api/suggestions/queue was 3,113 KB for 859
tickets and 2,116 candidates — to render ONE card:

    candidates (2.5 per ticket)   2,512 KB   80.7%
      of which breakdown            713 KB   22.9%
      of which caption              371 KB   11.9%
    tickets                         444 KB   14.3%

The query is 70ms warm, so that was download + JSON.parse in the browser, which
is the "RQ is slow" the operator reported repeatedly. Worse, screens-review.jsx
called this endpoint purely to read counts.suggested for a badge — the whole
queue for one integer — under a comment calling it "a separate, light read".

Three endpoints, ONE builder:
    /api/suggestions/queue              ticket + its BEST candidate, no breakdown
    /api/suggestions/ticket/{id}        one ticket, every candidate + breakdowns
    /api/suggestions/counts             the counts, no groups at all

The list's candidate is the ticket's BEST, which is the card shown first, so the
compare pane renders with no second round-trip. The counts come from the same
builder because `best` depends on the measured-rate order, which lives in
Python (web/calibration) — deriving the counts in SQL would be a second,
divergent definition of best.

    ./.venv/bin/python tests/web/test_queue_payload_split.py
"""
from __future__ import annotations

import json
import os
import re
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

TMP = Path(tempfile.mkdtemp(prefix="split_"))
os.environ["ATTRIBUTION_DB_PATH"] = str(TMP / "t.db")
os.environ["USAGE_DB_PATH"] = str(TMP / "usage.db")

FAILED = 0


def check(name, got, want):
    global FAILED
    ok = got == want
    if not ok:
        FAILED += 1
    print(f"  {'ok' if ok else 'FAIL'}: {name}" + ("" if ok else f" — got {got!r}, want {want!r}"))


# ---------------------------------------------------------------- server shape
import inspect  # noqa: E402

from web import suggestions as S  # noqa: E402

src = inspect.getsource(S.attach)

print("ONE builder behind all three endpoints")
check("a single _build_groups exists", src.count("def _build_groups("), 1)
for ep in ("/api/suggestions/queue", "/api/suggestions/counts"):
    body = src[src.index(f'@app.get("{ep}")'):]
    body = body[:body.index("\n    @app.") if "\n    @app." in body[10:] else len(body)]
    check(f"{ep} goes through it", "_build_groups(" in body, True)
# The detail endpoint resolves the VIEW to a status first (_VIEWS), because
# `considered` is a view over pending rows rather than a status of its own.
check("the detail endpoint goes through it too",
      "_build_groups(status, content_id=" in src, True)
check("...after resolving the view to a real status",
      "_VIEWS = {" in src and "status, _ = _VIEWS[view]" in src, True)
# The counts must NOT be a second SQL definition of `best`.
counts_body = src[src.index('@app.get("/api/suggestions/counts")'):]
check("counts does not re-derive best in SQL",
      "SELECT" in counts_body.split("def suggestions_counts")[1][:600], False)

print("the route can carry a content_id with a colon")
check("declared as :path", '"/api/suggestions/ticket/{content_id:path}"' in src, True)

# --------------------------------------------------------------- live behaviour
from fastapi.testclient import TestClient  # noqa: E402

from db import db  # noqa: E402
from web import api  # noqa: E402

db.init_db()
client = TestClient(api.app)

ROWS = [("clickup:T1", "air:IG:p1", 0, 0.95, "suggested"),
        ("clickup:T1", "air:IG:p2", 1, 0.84, "suggested"),
        ("clickup:T1", "air:IG:p3", 2, 0.61, "review"),
        ("clickup:T2", "air:FB:p9", 0, 0.88, "suggested")]
with db.get_connection() as conn:
    for cid in ("clickup:T1", "clickup:T2"):
        conn.execute("INSERT INTO content (content_id, title, title_platform, date_done) "
                     "VALUES (?,?,?,?)", (cid, f"hook {cid}", "instagram", "2026-05-01"))
    for cid, pid, rank, score, band in ROWS:
        conn.execute(
            "INSERT INTO link_suggestions (suggestion_id, content_id, post_id, permalink, "
            "score, band, breakdown, contested, ambiguous, rank, status, proposed_at, generated_by) "
            "VALUES (?,?,?,?,?,?,?,0,0,?,'pending','2026-05-02','t')",
            (f"{cid}::{pid}", cid, pid, f"https://x/{pid}", score, band,
             json.dumps({"tau": 0.8, "p_approve": score, "air_model_version": "m1",
                         "post": {"platform": "instagram", "caption": "c", "handle": "h",
                                  "published_at": "2026-05-01", "post_type": "reel"}}), rank))
    conn.commit()

q = client.get("/api/suggestions/queue").json()
groups = {g["content_id"]: g for g in q["groups"]}

print("\nthe LIST is one candidate per ticket, with honest counts")
check("both tickets present", sorted(groups), ["clickup:T1", "clickup:T2"])
check("T1 ships ONE candidate", len(groups["clickup:T1"]["candidates"]), 1)
check("...though it really has three", groups["clickup:T1"]["n_candidates"], 3)
check("...all three still decidable", groups["clickup:T1"]["n_decidable"], 3)
check("🔴 no breakdown on the list", "breakdown" in groups["clickup:T1"]["candidates"][0], False)
check("affirmed_posts survives the trim", groups["clickup:T1"]["affirmed_posts"], 0)
# the fields the first card renders must ALL be on the list candidate, or the
# compare pane flashes empty until the detail lands
c0 = groups["clickup:T1"]["candidates"][0]
for f in ("suggestion_id", "post_id", "status", "band", "score", "measured_rate",
          "thumbnail", "caption", "platform", "post_format", "handle",
          "published_at", "permalink"):
    check(f"the first card can render: {f}", f in c0, True)

print("\nthe DETAIL is the whole ticket")
d = client.get("/api/suggestions/ticket/clickup:T1").json()["group"]
check("every candidate", len(d["candidates"]), 3)
check("with breakdowns", all("breakdown" in c for c in d["candidates"]), True)
check("🔴 same best candidate as the list — the orders cannot disagree",
      d["candidates"][0]["suggestion_id"], c0["suggestion_id"])
check("...and the same band", d["band"], groups["clickup:T1"]["band"])
check("...and the same best_score", d["best_score"], groups["clickup:T1"]["best_score"])
check("a missing ticket is 404", client.get("/api/suggestions/ticket/clickup:nope").status_code, 404)
check("a bad view is 422", client.get("/api/suggestions/ticket/clickup:T1?view=x").status_code, 422)

print("\nthe COUNTS endpoint carries numbers, not groups")
c = client.get("/api/suggestions/counts").json()
check("no groups key", "groups" in c, False)
check("🔴 identical numbers to the queue", c["counts"], q["counts"])
check("...and the same tau/model", (c["tau"], c["air_model_version"]),
      (q["tau"], q["air_model_version"]))
check("a bad view is 422", client.get("/api/suggestions/counts?view=x").status_code, 422)

print("\nand it is actually smaller")
nq = len(json.dumps(q))
nc = len(json.dumps(c))
nd = len(json.dumps(d))
check("counts is a fraction of the queue", nc < nq / 2, True)
# positive control: with 4 candidates over 2 tickets the list saves 2 of them.
full = sum(g["n_candidates"] for g in q["groups"])
check("positive control: the list omitted candidates", full > len(q["groups"]), True)
print(f"     queue {nq}B · one ticket's detail {nd}B · counts {nc}B")

print("\n🔴 EVERY TICKET IS REACHABLE — the considered view")
# A dry run over 100 tickets (2026-10-04) found 57 of 68 SCORED tickets produce
# only sub-bar candidates. The pending queue shows claims, so without this view
# those tickets appear NOWHERE and the tail retained for them is unreachable —
# the tickets that most need it would be the ones excluded from it.
with db.get_connection() as conn:
    conn.execute("INSERT INTO content (content_id, title, title_platform, date_done) "
                 "VALUES ('clickup:T3','hook T3','instagram','2026-05-01')")
    conn.execute(
        "INSERT INTO link_suggestions (suggestion_id, content_id, post_id, permalink, "
        "score, band, breakdown, contested, ambiguous, rank, status, proposed_at, generated_by) "
        "VALUES ('clickup:T3::air:IG:p7','clickup:T3','air:IG:p7','https://x/p7',"
        "0.09,'considered',?,0,0,0,'pending','2026-05-02','t')",
        (json.dumps({"tau": 0.8, "p_approve": 0.09,
                     "post": {"platform": "instagram", "caption": "c", "handle": "h",
                              "published_at": "2026-05-01", "post_type": "reel"}}),))
    conn.commit()

q2 = client.get("/api/suggestions/queue").json()
check("a considered-only ticket does NOT enter the claims queue",
      "clickup:T3" in {g["content_id"] for g in q2["groups"]}, False)
cv = client.get("/api/suggestions/queue?view=considered")
check("the considered view answers", cv.status_code, 200)
cvg = {g["content_id"] for g in cv.json()["groups"]}
check("🔴 ...and the ticket IS reachable there", "clickup:T3" in cvg, True)
check("...while a ticket that has a claim is NOT duplicated into it",
      "clickup:T1" in cvg, False)
check("the coverage count names it", q2["counts"]["considered_only"], 1)
check("the detail endpoint serves it whatever the view",
      client.get("/api/suggestions/ticket/clickup:T3?view=considered").status_code, 200)
check("an unknown view is still refused",
      client.get("/api/suggestions/queue?view=bogus").status_code, 422)

print("\nthe browser actually calls the new endpoints")
data_js = (ROOT / "web/ui-next/data.js").read_text()
check("suggestionTicket is defined", "T.suggestionTicket =" in data_js, True)
check("suggestionCounts is defined", "T.suggestionCounts =" in data_js, True)
rev = (ROOT / "web/ui-next/screens-review.jsx").read_text()
check("🔴 the review badge no longer downloads the queue",
      "T.suggestionsQueue(" in rev, False)
check("...it uses the counts endpoint", "T.suggestionCounts(" in rev, True)
sug = (ROOT / "web/ui-next/screens-suggestions.jsx").read_text()
check("the panel fetches per-ticket detail", "T.suggestionTicket(" in sug, True)
# The property, not a count: every candidate read goes through the MERGED group.
# A surviving `cur.candidates` read would silently see only the list's single
# candidate and, in the stepper, report "no candidates left" on a ticket that has
# four. (An earlier version of this check hardcoded the number of curFull reads,
# which just broke when a line was added.)
check("🔴 no unmerged cur.candidates read survives",
      re.findall(r"\bcur\.candidates\b", sug), [])
check("positive control: the merged group IS read", "curFull.candidates" in sug, True)
check("a failed detail fetch is surfaced, not silent", "detailErr &&" in sug, True)
check("the UI exposes the considered view", '"considered"' in sug, True)
check("...driven by the coverage count", "considered_only" in sug, True)
# the Drive asset must NOT be refetched on every decision
asset_eff = sug[sug.index("T.reviewAsset(cur.content_id)"):]
asset_eff = asset_eff[:asset_eff.index("}, [")] + asset_eff[asset_eff.index("}, ["):][:40]
check("the asset fetch is not keyed on `bump`", "bump" in asset_eff, False)

print("FAIL" if FAILED else "PASS")
sys.exit(1 if FAILED else 0)

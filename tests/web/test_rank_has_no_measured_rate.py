"""A NON-TOP candidate carries no measured rate (web/calibration.measured).

THE DEFECT THIS PINS. Every observation behind the calibration curve was
collected as, in matcher/backtest.py:

    best_p   = the ticket's BEST candidate's score
    correct += 1 when the human's post was ranked FIRST

So a cell answers exactly one question — "given a ticket whose TOP candidate
scored X, how often was that top candidate right?" — and was never measured on
second-best candidates. But _candidate() called measured(score, runner_up) with
no rank, so when a reviewer rejected the top card and STEPPED to the runner-up,
that card rendered a top-candidate hit-rate, under a tooltip reading "X% had
this exact post as the human's choice". On a rank>0 card that sentence is false.

It is also SYSTEMATICALLY OPTIMISTIC, which is the part that matters: a
runner-up competes with its own rank-0 sibling for the same single truth, so its
true hit-rate must be strictly LOWER than the same score at rank 0 — and the
curve handed back the higher number, on the card a human was deciding from.
Measured on production 2026-10-05: ~800 pending rank>0 rows carried one.

AND THE NULL CONFLATION. `runner_up_score` is written only at rank 0
(matcher/suggest_links.py:694), so a NULL means two different things:
    rank 0  + NULL -> genuinely the only candidate; `alone` is real
    rank >0 + NULL -> simply not recorded; emphatically NOT alone, since a
                      BETTER sibling exists by definition
Rank is the only thing that can tell those apart, which is why the guard lives
in measured() and not in one caller.

⚠️ UPDATED 2026-10-06. This file first asserted None for every rank>0, which was
right while no rank-aware table existed. The 907-ticket backtest fitted one, so
the honest answer became a LOWER measured rate rather than absence — at score
0.8-0.9, rank 0 reads 0.9144 and rank 1 reads 0.1795. The defect guarded against
is unchanged: a runner-up must never show the rate measured on top candidates.

WHAT THIS FILE REFUSES TO DO: assert only that rank>0 differs. Every check is
paired with the rank-0 control, and the key assertion is DIRECTIONAL — rank 1
must be strictly LOWER — which a function returning an arbitrary number would
fail.

    ./.venv/bin/python tests/web/test_rank_has_no_measured_rate.py
"""
from __future__ import annotations

import os
import re
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

os.environ["ATTRIBUTION_DB_PATH"] = str(Path(tempfile.mkdtemp(prefix="rankrate_")) / "t.db")
os.environ["USAGE_DB_PATH"] = str(Path(tempfile.mkdtemp(prefix="rankusage_")) / "u.db")
os.environ["SUGGEST_LINKS_ENABLED"] = "1"
for _v in ("SESSION_SECRET", "GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_SECRET",
           "RAILWAY_ENVIRONMENT", "WRITE_ENABLED"):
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


# A score the real shipped curve can actually measure, so these assertions run
# against the live calibration rather than a stub that could drift from it.
SCORE, RUNNER = 0.85, 0.20

print("THE CONTROL — a top candidate with the SAME inputs must HAVE a rate,")
print("or a function returning None for everything would satisfy everything below:")
top = CAL.measured(SCORE, RUNNER, rank=0)
check("rank 0 with a wide margin is measured", bool(top and top.get("rate")), True)
check("...from the two-dimensional cell", (top or {}).get("basis"), "score+margin")
top_alone = CAL.measured(SCORE, None, rank=0)
check("rank 0 with NO runner-up is still measured (genuinely alone)",
      bool(top_alone and top_alone.get("rate")), True)

print()
print("THE GUARD — a non-top rank reads ITS OWN table, never the top-candidate one.")
print("(⚠️ CHANGED 2026-10-06: this file originally asserted None for every rank>0,")
print("which was correct while no rank table existed. The 907-ticket backtest fitted")
print("one, so the honest answer is no longer absence but a LOWER, measured rate.")
print("The defect this file was written for is unchanged: a runner-up must never")
print("show the rate measured on top candidates.)")
r1 = CAL.measured(SCORE, None, rank=1)
check("rank 1 now HAS a measured rate", bool(r1 and r1.get("rate") is not None), True)
check("...from the rank table, not the margin or score table", (r1 or {}).get("basis"),
      "rank+score")
check("...and it names the rank it describes", (r1 or {}).get("rank"), 1)
check("🔴 AND IT IS LOWER THAN RANK 0 AT THE SAME SCORE — the overstatement, gone",
      r1["rate"] < top["rate"], True)
print("   rank 0 = %.4f   rank 1 = %.4f   (%.0f points overstated before this fix)"
      % (top["rate"], r1["rate"], 100 * (top["rate"] - r1["rate"])))
check("a rank with NO fitted cell is still None — depth is not borrowed from "
      "a shallower rank", CAL.measured(SCORE, None, rank=99), None)
check("...and a thin cell is None rather than a number we cannot support",
      all((CAL.measured(s, None, rank=40) is None) for s in (0.05, 0.35, 0.85)), True)

print()
print("ZERO `alone` CELLS HAVE EVER BEEN FITTED, so `alone` arises only at serve")
print("time — the latent trap this guard closes:")
import json  # noqa: E402

cells = json.loads((ROOT / "data/calibration_curve.json").read_text()).get("cells") or []
check("the shipped curve fits no `alone` cell",
      [c for c in cells if c.get("margin") == "alone"], [])
check("...and margin_band still reports `alone` for a rank-0 row with no rival, "
      "which is the one place it is true", CAL.margin_band(SCORE, None), "alone")

print()
print("END TO END — the card a reviewer actually sees:")
db.init_db()
c = db.get_connection()
c.execute("INSERT INTO content(content_id, origin, pipeline, clickup_status, title, "
          "title_hook, platform, date_done, clickup_task_id, clickup_url) "
          "VALUES('tk','clickup','main','complete','hook','hook','instagram',"
          "'2026-05-20','TK','https://app.clickup.com/t/TK')")
for rk, pid in ((0, "air:IG:best"), (1, "air:IG:second")):
    c.execute("INSERT INTO link_suggestions(suggestion_id, content_id, post_id, post_key, "
              "permalink, score, band, rank, runner_up_score, status, proposed_at) "
              "VALUES(?,'tk',?,?,?,?,'suggested',?,?,'pending','2026-10-05T00:00:00+00:00')",
              (f"tk::{pid}", pid, pid, f"https://www.instagram.com/p/{pid[7:]}/",
               SCORE, rk, RUNNER if rk == 0 else None))
c.commit(); c.close()

d = client.get("/api/suggestions/ticket/tk").json()
# the detail endpoint answers {view, group}; the candidates hang off the group
by_rank = {cd["rank"]: cd for cd in ((d.get("group") or {}).get("candidates") or [])}
check("the ticket returns both candidates", sorted(by_rank), [0, 1])
check("the TOP card carries a rate", by_rank[0]["measured_rate"] is not None, True)
check("the STEPPED-TO card carries its OWN rate, not the top card's",
      by_rank[1]["measured_rate"] is not None
      and by_rank[1]["measured_rate"] < by_rank[0]["measured_rate"], True)
check("...and no margin label, because a rank cell has no margin dimension",
      by_rank[1].get("measured_margin"), None)
check("...and both rows have the IDENTICAL score, so only rank distinguished them",
      by_rank[0]["score"] == by_rank[1]["score"], True)

print()
print("THE HEADLINE MUST NOT MOVE — it counts each ticket's best candidate only,")
print("so the 44 high-confidence tickets are unaffected by suppressing runner-ups:")
head = (client.get("/api/suggestions/counts").json() or {}).get("headline") or {}
check("the ticket counts once, not twice", head.get("pending"), 1)
src = (ROOT / "web/suggestions.py").read_text()
src = re.sub(r"^\s*#.*$", "", src, flags=re.M)      # never match my own prose
check("the headline reads candidates[0] — the group's best — and not any row",
      bool(re.search(r"candidates.*\)\[0\]\.get\(.measured_rate.\)", src)), True)

print()
print("ALL PASSED" if not FAILED else f"{FAILED} CHECK(S) FAILED")
sys.exit(1 if FAILED else 0)

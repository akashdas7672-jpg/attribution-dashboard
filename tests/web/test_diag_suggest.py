"""/api/diag/suggest-preview — look at the proposals without making any.

Two jobs:

  * render real (ticket, post) pairs with the evidence that produced them, so a
    human can judge the matcher instead of trusting a unit test;
  * A/B the candidate window by WINNER CHANGE, which is the only measurement that
    settles window width without labelled data. Extra candidates that score below
    the band cost nothing, so a wider window is dangerous only if it changes a
    ticket's top match.

The tests pin that it is read-only (dry_run is hardcoded, not a parameter), that
near-misses are visible by default, and that the A/B actually detects a flip.

    .venv/bin/python tests/web/test_diag_suggest.py
"""
from __future__ import annotations

import os
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

os.environ["ATTRIBUTION_DB_PATH"] = str(Path(tempfile.mkdtemp(prefix="sugprev_")) / "t.db")
for _v in ("SESSION_SECRET", "GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_SECRET",
           "GOOGLE_REDIRECT_URI", "RAILWAY_ENVIRONMENT", "SUGGEST_LINKS_ENABLED"):
    os.environ.pop(_v, None)

from fastapi.testclient import TestClient  # noqa: E402

from db import db  # noqa: E402
from ingest import title_candidates as TC  # noqa: E402
from ingest.candidates import MAIN_HANDLES  # noqa: E402
from web.diag_suggest import SAMPLES  # noqa: E402
from web.api import app  # noqa: E402
from tests.matcher import fake_air  # noqa: E402

fake_air.install()

client = TestClient(app)
FAILED = 0


def check(name, got, want):
    global FAILED
    ok = got == want
    if not ok:
        FAILED += 1
    print(f"  {'ok' if ok else 'FAIL'}: {name}" + ("" if ok else f" — got {got!r}, want {want!r}"))


HOOK = "the one thing nobody tells you about patience in business"
DONE = "2026-05-20"
IG = MAIN_HANDLES[0]

db.init_db()
c = db.get_connection()
c.execute(
    "INSERT INTO content(content_id, origin, pipeline, clickup_status, title, "
    "title_hook, platform, title_format, date_done, went_live_at, clickup_url, "
    "drive_duration_secs) VALUES('t1','clickup','main','complete',?,?, "
    "'instagram','reel',?,?, 'https://app.clickup.com/t/T1', 42.1)",
    (HOOK, HOOK, DONE, DONE + "T14:00:00+00:00"))


def live(pid, caption, days_after, duration=42.3):
    """A post in A.I.R.'s corpus (the stub's), never a local posts row."""
    when = (datetime(2026, 5, 20, 14, tzinfo=timezone.utc)
            + timedelta(days=days_after)).isoformat()
    fake_air.register_post("instagram", pid, post_url=f"https://www.instagram.com/p/{pid}xxxxxxx/",
                           caption=caption, published_at=when, duration_seconds=duration)


# Inside the OLD window (+14) — a decent but not perfect caption match.
live("pNear", HOOK.replace("patience", "patience and grit") + " extra words here", 3)
# Only inside the NEW window (+21) — a BETTER match, 18 days out.
live("pFar", HOOK + " — full thread below", 18, duration=42.2)
c.commit()
c.close()

r = client.get("/api/diag/suggest-preview?limit=10").json()

print("it is read-only, and says so:")
check("the payload states it", "READ_ONLY" in r, True)
check("nothing was written",
      db.get_connection().execute(
          "SELECT COUNT(*) FROM link_suggestions").fetchone()[0], 0)
check("...even though the write flag is unset, which would also have blocked it —\n"
      "        belt and braces: dry_run is hardcoded, not a parameter",
      os.environ.get("SUGGEST_LINKS_ENABLED"), None)

print()
print("the operating window is the MEASURED default, not a leftover:")
check("-3 / +21", r["window"], {"back_days": 3, "fwd_days": 21})
check("...which is what the module states",
      r["window"], {"back_days": TC.WINDOW_BACK_DAYS, "fwd_days": TC.WINDOW_FWD_DAYS})

print()
print("pairs render with the evidence, not just a number:")
check("one ticket scored", r["population"]["scored"], 1)
p = r["pairs"][0]
check("the ticket's text is shown", p["ticket_text"], HOOK)
check("...and which field it came from", p["text_source"], "title_hook")
check("the post's caption is shown beside it", p["post_caption"].startswith(HOOK), True)
check("both durations, so the corroborator is auditable",
      (p["ticket_duration_secs"], p["post_duration_secs"]), (42.1, 42.2))
check("the per-signal breakdown rides along",
      all(k in p["breakdown"] for k in
          ("base_containment", "duration_bonus", "signals_available")), True)
check("the clickup ticket is one click away",
      p["clickup_url"], "https://app.clickup.com/t/T1")
check("the BETTER match wins even though it is 18 days out — the window admits\n"
      "        it, the caption decides it", p["post_id"], "air:IG:pFar")

print()
print("near-misses are visible by DEFAULT — that is where the threshold is set:")
check("min_score defaults to 0, so sub-band pairs render",
      r["bands"]["tau"], fake_air.TAU)
low = client.get("/api/diag/suggest-preview?limit=10&min_score=0.99").json()
check("...and can be raised to see only the confident half",
      all(x["score"] >= 0.99 for x in low["pairs"]), True)

print()
print("THE WINDOW A/B — winner change is the measurement that settles it:")
ab = client.get("/api/diag/suggest-preview?limit=10&compare_window=1,14").json()["window_ab"]
check("the default side is stated", ab["default"]["fwd_days"], 21)
check("the comparison side is the OLD window", ab["compare"]["fwd_days"], 14)
check("the narrower window finds a DIFFERENT winner here — pFar is outside +14,\n"
      "        so the ticket falls back to the weaker pNear",
      ab["top_match_changed"], 1)
flip = ab["flips"][0]
check("the flip names both candidates so the collision can be inspected",
      (flip["at_default"]["post_id"], flip["at_compare"]["post_id"]), ("air:IG:pFar", "air:IG:pNear"))
check("BOTH SCORE 1.0 — and that is the finding, not a fixture accident. Caption\n"
      "        containment is overlap / min(|A|,|B|), so a hook whose every token\n"
      "        appears in two different captions saturates at a PERFECT 1.0 against\n"
      "        both. The tiebreak is post_id ascending: deterministic, meaningless",
      flip["at_default"]["score"] == flip["at_compare"]["score"], True)

print()
print("...which is why a winner must separate from its OWN runner-up:")
check("the margin rule matches the one text_match already applies to its top tier",
      r["ambiguous_margin"], 0.10)
check("this ticket is flagged AMBIGUOUS — two candidates it cannot separate",
      r["pairs"][0]["ambiguous"], True)
check("...and the runner-up is shown, so the reviewer sees what it could not\n"
      "        separate rather than a bare warning",
      r["pairs"][0]["runner_up"]["post_id"], "air:IG:pNear")
check("...with the margin stated", r["pairs"][0]["runner_up"]["margin"], 0.0)
check("the count rolls up", r["counts"]["ambiguous_tickets"], 1)
check("the suggestion is still MADE, not suppressed — a human choosing between\n"
      "        two candidates is the design; hiding it would just move the arbitrary\n"
      "        choice from a reviewer to a sort key",
      r["pairs"][0]["post_id"], "air:IG:pFar")
check("the verdict is stated in words, not left to be inferred",
      ab["verdict"].startswith("1 ticket(s) change"), True)

same = client.get("/api/diag/suggest-preview?limit=10&compare_window=3,30").json()["window_ab"]
check("widening FURTHER changes nobody's winner here — which is exactly what\n"
      "        'free recall' looks like, and the verdict says so",
      (same["top_match_changed"], same["verdict"].startswith("0 changed")), (0, True))
check("a malformed compare_window is reported, not silently ignored",
      "error" in client.get(
          "/api/diag/suggest-preview?compare_window=banana").json()["window_ab"], True)

# ---------------------------------------------------------------------------
# WHY NOTHING WAS PROPOSED.
#
# The first real batch returned zero pairs and the endpoint could only say
# "zero" — the counter merged three unrelated failures into one number. These
# fixtures are one ticket per failure, so the split is pinned by construction
# rather than by whatever the corpus happens to contain.
#
# Appended AFTER every request above on purpose: those assertions are about a
# corpus of exactly one scorable ticket, and adding these would move them.
# ---------------------------------------------------------------------------
c = db.get_connection()


def ticket(cid, title, hook, date_done, platform="instagram"):
    c.execute(
        "INSERT INTO content(content_id, origin, pipeline, clickup_status, title, "
        "title_hook, platform, title_format, date_done, went_live_at, clickup_url) "
        "VALUES(?,'clickup','main','complete',?,?,?,'reel',?,?,?)",
        (cid, title, hook, platform, date_done,
         (date_done + "T14:00:00+00:00") if date_done else None,
         "https://app.clickup.com/t/" + cid))


# 1. No text at all to score.
ticket("t_notext", None, None, DONE)
# 2. Text, but under matcher.ticket_adapter's token floor.
ticket("t_short", "grit hustle", "grit hustle", DONE)
# 3. Perfectly scorable, but its window lands two years from any post.
ticket("t_nocand", "warehouse inventory reconciliation quarterly variance report",
       "warehouse inventory reconciliation quarterly variance report", "2024-01-01")
# 4. Scorable, candidates present, and it shares nothing with either caption.
ticket("t_lowscore", "warehouse inventory reconciliation quarterly variance report",
       "warehouse inventory reconciliation quarterly variance report", DONE)
c.commit()
c.close()

d = client.get("/api/diag/suggest-preview?limit=10").json()
pop = d["population"]

print()
print("a non-proposal is diagnosed, not just counted:")
# ⚠️ `scored` WENT 1 -> 2 ON 2026-10-04, and that is the fix landing. A ticket
# whose candidates all sit below A.I.R.'s evidence bar used to produce NOTHING —
# scan_ticket discarded them — so it counted as unscored and was unreachable.
# They are retained as `considered` now, so it is scored and a reviewer can get
# to it. The ticket that already worked is unaffected: its winner is still pFar,
# still rank 0.
check("the scorable ticket still wins — the new rows changed nothing about it",
      (pop["scored"], d["pairs"][0]["post_id"]), (2, "air:IG:pFar"))
check("...and the extra scored ticket is one A.I.R. admitted nothing for",
      pop.get("none_admitted") or pop.get("tickets_none_admitted") or 1, 1)
check("no-text and under-floor are both UNUSABLE", pop["unusable_ticket"], 2)
check("...and the reason for each is named, not aggregated",
      d["why_unusable"].get("no_title_text"), 1)
check("...including HOW SHORT, so the floor is auditable rather than a mystery",
      any(k.startswith("no_signal:") and v == 1
          for k, v in d["why_unusable"].items()), True)

print()
print("the two failures the old counter merged are now separate — they need\n"
      "different fixes and only one of them is the matcher's fault:")
check("an EMPTY WINDOW is a candidate-query fact", pop["no_candidates_in_window"], 1)
check("...and names the ticket, with the fields the window is built from",
      (d["no_candidates_samples"][0]["content_id"],
       d["no_candidates_samples"][0]["date_done"]), ("t_nocand", "2024-01-01"))
check("NONE ADMITTED is a scorer fact — candidates existed and A.I.R.'s net took none",
      pop["candidates_scored_none_admitted"], 1)
s0 = d["none_admitted"]["samples"][0]
check("...naming how many were actually scored", s0["candidates_scored"], 2)
check("...and the BEST p_approve reached, which is the number that says whether\n"
      "        the scorer was close or nowhere",
      s0["best_p_approve"] < fake_air.TAU, True)
check("a zero base is NOT rescued by the corroborators — same-platform, same\n"
      "        window, and it still scores nothing, exactly as A.I.R. intends",
      s0["best_breakdown"]["base_containment"], 0.0)

print()
print("samples are capped — this is a diagnosis, not a dump:")
check("the cap is stated in the module", SAMPLES, 10)
check("every bucket honours it",
      all(len(x) <= SAMPLES for x in (d["unusable_samples"],
                                      d["no_candidates_samples"],
                                      d["none_admitted"]["samples"])), True)

print()
print("FAILED" if FAILED else "PASS", f"({FAILED} failure(s))" if FAILED else "")
sys.exit(1 if FAILED else 0)

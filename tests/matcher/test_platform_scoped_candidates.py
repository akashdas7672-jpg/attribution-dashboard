"""A ticket's candidates come from the ticket's OWN platform — with a fallback.

THE MEASUREMENT (2026-10-03). 123 of 498 backtest cases picked a post in the
SAME LINEAGE as the human's answer but a DIFFERENT post: the right creative on
the wrong platform. That is the entire gap between 51.0% exact-match and 66.3%
right-creative. The matcher recognises the creative; it was choosing the wrong
platform's copy of it.

WHY IT WAS SCANNING EVERY PLATFORM (operator, 2026-09-24): "a cross-posted
creative has a live post per platform and the ticket links to ALL of them." That
premise was REVERSED 2026-10-03 — a ticket now links to one post and leaves the
pool — so the platform it is filed under IS where its only post goes.

THE EVIDENCE FOR NARROWING:
  * 1,288 of 1,293 matchable tickets (99.6%) have a known platform
  * 889 of 899 human-confirmed pairs (98.9%) link a post on the ticket's own
    platform; only 10 do not (7 FB->IG, 3 TikTok->IG)

So: scope to the ticket's platform, and FALL BACK to every platform when that
finds nothing — the ten must stay reachable.

This is CANDIDATE GENERATION, not scoring. p_approve and A.I.R.'s bands are
untouched; A.I.R. does the narrowing itself through its own documented
`scope.platforms` contract.

    ./.venv/bin/python tests/matcher/test_platform_scoped_candidates.py
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

TMP = Path(tempfile.mkdtemp(prefix="platscope_"))
os.environ["ATTRIBUTION_DB_PATH"] = str(TMP / "t.db")
os.environ["USAGE_DB_PATH"] = str(TMP / "usage.db")

from matcher import air_client as AC  # noqa: E402
from matcher import suggest_links as SL  # noqa: E402

FAILED = 0


def check(name, got, want):
    global FAILED
    ok = got == want
    if not ok:
        FAILED += 1
    print(f"  {'ok' if ok else 'FAIL'}: {name}" + ("" if ok else f" — got {got!r}, want {want!r}"))


def ticket(platform):
    return {"content_id": "t1", "date_done": "2026-06-10", "title_month": None,
            "eff_platform": platform}


print("the scope carries the ticket's own platform, as A.I.R.'s own code")
sc = SL.ticket_scope(ticket("facebook"), 3, 21)
check("A.I.R.'s key is `platforms`", "platforms" in sc, True)
check("an uppercase CODE, not our name", sc["platforms"], [AC.PLATFORM_CODE["facebook"]])
check("a non-empty list, per matcher_score_api", len(sc["platforms"]), 1)
check("instagram maps too", SL.ticket_scope(ticket("instagram"), 3, 21)["platforms"],
      [AC.PLATFORM_CODE["instagram"]])

print("the window and portfolio are untouched — this ADDS to candidate generation")
for k in ("portfolio", "published_from", "published_to"):
    check(f"{k} still present", k in sc, True)

print("an unknown platform does NOT invent a scope")
check("no platforms key at all", "platforms" in SL.ticket_scope(ticket("carrier-pigeon"), 3, 21), False)
check("...nor for a blank", "platforms" in SL.ticket_scope(ticket(""), 3, 21), False)
check("...nor for None", "platforms" in SL.ticket_scope(ticket(None), 3, 21), False)

print("the fallback is reachable and explicit")
wide = SL.ticket_scope(ticket("facebook"), 3, 21, platform_scoped=False)
check("unscoped on request", "platforms" in wide, False)
check("but still windowed", wide["published_from"], sc["published_from"])

print("no date, no scope — unchanged")
check("a ticket with no date still yields None",
      SL.ticket_scope({"content_id": "x", "date_done": None, "title_month": None,
                       "eff_platform": "facebook"}, 3, 21), None)

print("scan_ticket retries ACROSS ALL PLATFORMS when the scoped scan finds nothing")
src = (ROOT / "matcher/suggest_links.py").read_text()
check("the retry exists", "platform_scoped=False" in src, True)
check("it triggers only on an EMPTY scoped result",
      'if scope.get("platforms") and not results:' in src, True)
check("and it is COUNTED, so the real rate is visible not assumed",
      "platform_fallbacks" in src, True)

print("FAIL" if FAILED else "PASS")
sys.exit(1 if FAILED else 0)

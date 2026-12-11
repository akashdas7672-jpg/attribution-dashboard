"""The ticket's platform is the first VALID label, not blindly `platform`.

MEASURED IN PRODUCTION 2026-10-03:
  * content.platform and content.title_platform DISAGREE on 15 tickets;
  * where a human had linked a post, title_platform was right and platform was
    wrong 2-0 — platform='tiktok' on a ticket titled "[IG REEL]" whose linked
    post is instagram;
  * content.platform holds 38 rows of 'international fv', which is a TEAM.

The expression was `LOWER(COALESCE(platform, title_platform))`, written TWICE
(matchable_orphan_where and TICKET_PROJECTION), and the precedence was backwards.
A bad `platform` therefore overrode a correct `title_platform`, the allowlist
check then failed, and the ticket was excluded from matching outright: 9 tickets,
4 of them complete-and-unlinked, invisible despite saying "[IG Reel]" on the tin.

That got worse on 2026-10-03, when platform scoping made eff_platform
load-bearing: a ticket scoped to 'tiktok' can never match its instagram post.

    ./.venv/bin/python tests/ingest/test_eff_platform_precedence.py
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

TMP = Path(tempfile.mkdtemp(prefix="effprec_"))
os.environ["ATTRIBUTION_DB_PATH"] = str(TMP / "t.db")
os.environ["USAGE_DB_PATH"] = str(TMP / "usage.db")

from db import db  # noqa: E402
from ingest import predicates as P  # noqa: E402
from ingest import title_candidates as TC  # noqa: E402
from web import vocab  # noqa: E402

FAILED = 0


def check(name, got, want):
    global FAILED
    ok = got == want
    if not ok:
        FAILED += 1
    print(f"  {'ok' if ok else 'FAIL'}: {name}" + ("" if ok else f" — got {got!r}, want {want!r}"))


db.init_db()
c = db.get_connection()
CASES = [
    ("good", "instagram", "instagram"),
    ("bad_plat", "tiktok", "instagram"),            # the production shape
    ("team", "international fv", "instagram"),      # platform is a TEAM
    ("oos", "youtube", "youtube"),                  # real platform, out of scope
    ("only_title", None, "facebook"),
    ("neither", "international fv", "international fv"),
]
for cid, plat, tplat in CASES:
    c.execute("INSERT INTO content(content_id,origin,pipeline,clickup_status,title,title_hook,"
              "platform,title_platform,title_format,date_done) VALUES(?,'clickup','main',"
              "'complete',?,?,?,?,'reel','2026-06-01')", (cid, cid, "hook " + cid, plat, tplat))
c.commit()
got = {r["content_id"]: r["eff_platform"] for r in TC.matchable_orphans(c, vocab.SCOPE_PILOT)}

print("a BAD platform no longer overrides a valid title_platform")
# 🔴 THIS IS WHY TITLE_PLATFORM COMES FIRST. Before tiktok was admitted, this
# ticket got instagram by ACCIDENT — 'tiktok' was not a valid label so the
# expression fell through. Admitting tiktok would have made the wrong column win.
# Measured: where the two columns disagree and a human had linked a post,
# title_platform is right 2-0 (clickup:86e3cnpre, clickup:86e383x1p — both
# platform=tiktok, title_platform=instagram, real post instagram), and
# content.platform is the column that also holds 'international fv'.
check("tiktok/[IG REEL] resolves to instagram — title_platform wins",
      got.get("bad_plat"), "instagram")
check("...and the ticket is MATCHABLE (it used to be excluded)", "bad_plat" in got, True)

print("a TEAM name in `platform` is not treated as a platform")
check("'international fv' falls through to title_platform", got.get("team"), "instagram")
check("...and that ticket is matchable too", "team" in got, True)

print("agreement and single-sided cases are unchanged")
check("both agree", got.get("good"), "instagram")
check("title only", got.get("only_title"), "facebook")

print("YOUTUBE / TIKTOK / LINKEDIN ADMITTED 2026-10-05 — the old reason expired")
# The allowlist comment read "the matcher has no corpus side for them yet". That
# was written when the matcher read a LOCAL posts table; it asks A.I.R. now, and
# A.I.R. carries all three in the scoped portfolio (youtube 10,298, tiktok
# 11,360, linkedin 2,481). PLATFORM_CODE already had YT/TT/LI. The exclusion was
# costing 27 complete tickets their whole chance at a match.
check("youtube is in the allowlist now", "youtube" in P.MATCHABLE_PLATFORMS, True)
check("...and tiktok", "tiktok" in P.MATCHABLE_PLATFORMS, True)
check("...and linkedin", "linkedin" in P.MATCHABLE_PLATFORMS, True)
check("a youtube ticket is matchable", "oos" in got, True)
# threads / x have corpora too but ZERO tickets carry those labels, so admitting
# them would be a guess about tickets that do not exist.
check("threads stays out until a ticket uses it", "threads" in P.MATCHABLE_PLATFORMS, False)
check("x stays out too", "x" in P.MATCHABLE_PLATFORMS, False)
check("neither column valid -> still excluded", "neither" in got, False)

print("ONE expression, shared by the allowlist and the projection")
w = TC.matchable_orphan_where(vocab.SCOPE_PILOT)
check("the allowlist uses it", P.eff_platform_sql() in w, True)
check("the projection uses it", P.eff_platform_sql() in TC.TICKET_PROJECTION, True)
check("no hand-written COALESCE copy survives",
      "COALESCE(platform, title_platform" in TC.TICKET_PROJECTION, False)

print("FAIL" if FAILED else "PASS")
sys.exit(1 if FAILED else 0)

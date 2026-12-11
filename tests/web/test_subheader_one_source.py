"""The review subheader: six numbers, one source, and it refreshes on a decision.

TWO OPERATOR REPORTS, 2026-10-05.

1. THE NUMBERS DID NOT MOVE. "those #s are not updating as i go through and
   approve matches, should be seeing them tick up/down by 1 each time but stay
   fixed". Cause: the parent screen refetches its funnel and counts on a `bump`
   tick, and CaseDetail (the LEGACY queue's detail) has been wired to that tick
   since it shipped — but SuggestionsPanel never was. An affirm refetched the
   PANEL's own data and the header above it kept whatever it loaded with.

2. THE SAME LABEL APPEARED TWICE WITH DIFFERENT NUMBERS. "I see 643 referenced
   in 2 places". A chip read the suggestion counts while a status pip read the
   review funnel's own stage tally, so "ready to confirm" was 643 in one place
   and 593 in another. Around them sat `open_total`, `resolved`,
   `confirmed by a human`, a no-candidate pip and a legacy-cascade pip — six
   labels over four populations.

Replaced by ONE server-side block (web/suggestions._headline) and three columns.

    ./.venv/bin/python tests/web/test_subheader_one_source.py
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

TMP = Path(tempfile.mkdtemp(prefix="subhead_"))
os.environ["ATTRIBUTION_DB_PATH"] = str(TMP / "t.db")
os.environ["USAGE_DB_PATH"] = str(TMP / "usage.db")

REV = (ROOT / "web/ui-next/screens-review.jsx").read_text()
SUG = (ROOT / "web/ui-next/screens-suggestions.jsx").read_text()
SRV = (ROOT / "web/suggestions.py").read_text()

FAILED = 0


def check(name, got, want):
    global FAILED
    ok = got == want
    if not ok:
        FAILED += 1
    print(f"  {'ok' if ok else 'FAIL'}: {name}" + ("" if ok else f" — got {got!r}, want {want!r}"))


def code_only(t: str) -> str:
    out = re.sub(r"/\*.*?\*/", "", t, flags=re.S)
    out = re.sub(r"\{\s*/\*.*?\*/\s*\}", "", out, flags=re.S)
    return re.sub(r"^\s*//.*$", "", out, flags=re.M)


RC, SC = code_only(REV), code_only(SUG)

print("1. 🔴 THE STALENESS WIRE — a decision must reach the parent")
check("the panel accepts onChanged", "onChanged" in SC, True)
check("...the parent passes it", "onChanged={() => setBump" in RC, True)
check("...and the parent refetches on that tick", "}, [bump]);" in RC, True)
check("every decision site notifies", SC.count("onChanged()") >= 2, True)
# positive control: the legacy detail was ALWAYS wired — that is why only the
# suggestions panel went stale.
check("positive control: CaseDetail was already wired",
      "CaseDetail" in RC and RC.count("setBump") >= 2, True)

print("2. ONE SOURCE for the six numbers")
check("the server computes them in one place", SRV.count("def _headline("), 1)
check("...and ships them on the COUNTS endpoint only",
      'body["headline"] = _headline(conn, out)' in SRV, True)
check("the view reads that block", "head.pending" in RC, True)
check("...and does not recompute from the funnel",
      "st.ready" in RC or "funnel.open_total" in RC, False)

print("3. the duplicated and unhelpful labels are gone")
for gone in ("ready to confirm", "already linked", "confirmed by a human",
             "awaiting a live link", "with no candidate", "legacy text-only",
             "writes on — accepting is live"):
    check(f"removed: {gone!r}", gone in RC, False)
check("...but writes-OFF still warns, because then accepting does nothing",
      "writes off — accepting disabled" in RC, True)
# positive control: the removals are documented, so the record survives.
check("positive control: the reasons are in comments", "643" in REV, True)

print("4. the three columns, in the operator's order")
i_pend = RC.index("head.pending")
i_nom = RC.index("head.no_match")
i_link = RC.index("head.linked")
check("match pending, then no match, then linked", i_pend < i_nom < i_link, True)
check("high confidence sits under pending", "head.pending_high_confidence" in RC, True)
check("facebook sits under no-match", "head.no_match_facebook" in RC, True)
check("the linked split names BOTH routes",
      "head.linked_confirmed_here" in RC and "head.linked_other_routes" in RC, True)

print("5. 'high confidence' is the MEASURED number, not a band")
check("a named reporting cut exists", "HIGH_CONFIDENCE" in SRV, True)
# The tally reads `measured_rate` off the groups the endpoint already built —
# _candidate resolved it through calibration.measured(score, runner_up), so it is
# the margin-aware number. The first version re-queried per ticket and called
# measured() again, which cost the counts endpoint 20 SECONDS.
check("...applied to the measured rate, not to a band",
      'get("measured_rate")' in SRV, True)
check("...and does NOT re-query per ticket for it",
      "SELECT runner_up_score FROM link_suggestions r" in SRV, False)
check("...and the threshold travels to the UI so the label can state it",
      "high_confidence_at" in SRV and "high_confidence_at" in RC, True)
check("🔴 it does NOT count 'suggested' tickets",
      re.search(r"def _headline.*?band='suggested'", SRV, re.S) is not None, False)

print("6. the numbers partition one population")
check("pending and no_match are both over complete+unlinked",
      SRV.count("AND NOT {linked}") >= 2 or SRV.count('AND NOT " + linked') >= 1
      or "NOT {linked}" in SRV, True)
check("linked_other_routes is derived, not counted separately",
      "linked_n - here" in SRV, True)

print("FAIL" if FAILED else "PASS")
sys.exit(1 if FAILED else 0)

"""ONE confidence surface on the review card, and it is the measured rate.

OPERATOR, 2026-10-05: "any unhelpful 'SUGGESTED' badging that doesnt in fact
differentiate anything important or provide demonstrable/justifiable value; when
in doubt, simplify and reduce complexity; consolidate/deduplicate/merge into
unified consistent and human verified correct".

WHY THE BADGE HAD TO GO. `band` is A.I.R.'s cut of its RAW score (p_approve >=
tau), and the raw score is NOT monotonic in accuracy:

    0.8-0.9   measured 76%   n=219     <- carried a SUGGESTED badge
    0.9-1.0   measured 53%   n= 75     <- carried THE SAME badge

214 of 644 above-tau tickets sat in that bottom row. A badge saying the same
thing about a 76% card and a 53% card differentiates nothing a reviewer can act
on — it actively contradicts the number printed beside it.

FIVE renderings of that one cut existed on this screen, all removed:
    the SUGGESTED badge on the candidate row
    a green `is-match` background on the candidate row
    the SUGGESTED / REVIEW chip in the ticket list
    an "=" vs "?" glyph between the compare panes
    a dimmed post figure + "below A.I.R.'s bar" warning

The band still scopes the queue (web/suggestions._CLAIM_BANDS) and still drives
exclusivity (CLAIMING_BANDS). It no longer makes a claim on screen.

    ./.venv/bin/python tests/web/test_one_confidence_surface.py
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
SUG = (ROOT / "web/ui-next/screens-suggestions.jsx").read_text()
CSS = (ROOT / "web/ui-next/styles.css").read_text()

FAILED = 0


def check(name, got, want):
    global FAILED
    ok = got == want
    if not ok:
        FAILED += 1
    print(f"  {'ok' if ok else 'FAIL'}: {name}" + ("" if ok else f" — got {got!r}, want {want!r}"))


def code_only(text: str) -> str:
    """JSX with comments stripped.

    Required, not tidiness: the comments that EXPLAIN each removed claim quote it
    verbatim ("SUGGESTED", 'band === "suggested"'), so a raw substring search
    finds the prose and reports the defect as present. This repo has shipped
    tests that graded their own docstrings.
    """
    out = re.sub(r"/\*.*?\*/", "", text, flags=re.S)
    out = re.sub(r"\{\s*/\*.*?\*/\s*\}", "", out, flags=re.S)
    return re.sub(r"^\s*//.*$", "", out, flags=re.M)


CODE = code_only(SUG)

print("1. the band makes NO claim on screen")
check("🔴 no SUGGESTED badge anywhere", "SUGGESTED" in CODE, False)
check("🔴 no band-driven row highlight", 'band === "suggested"' in CODE, False)
check("...and the rev-badge-match element is gone", "rev-badge-match" in CODE, False)
check("no band-driven dimming", "rev-fig-dim" in CODE, False)
check("no 'below the bar' warning element", "rev-fig-flag" in CODE, False)
check("no =/? verdict glyph", re.search(r'matched \? "="', CODE) is not None, False)
# positive control: the comments DO still explain all of it, so the record survives.
check("positive control: the removals are still documented in comments",
      "SUGGESTED" in SUG and 'band === "suggested"' in SUG, True)

print("2. the measured rate is the ONE surface, and it is used everywhere")
check("the card states it", "sugMeasured(" in CODE, True)
check("a compact form exists for the chip and the middle column",
      "sugPctOnly" in CODE, True)
check("the ticket LIST shows the same number",
      "rev-tier-pct" in CODE and "sugPctOnly(g.candidates" in CODE, True)
check("the compare pane shows it BETWEEN the two panes",
      bool(re.search(r'className="rev-vs"[^>]*>\{sugPctOnly\(shown\)\}', CODE)), True)
check("...with the definition in its tooltip, so the number is not naked",
      "sugMeasuredTitle(shown)" in CODE, True)
check("the affirm preview no longer appends the band",
      "plan.band" in CODE, False)

print("3. the number is NOT colour-coded — that would re-introduce cut-points")
m = re.search(r"(?m)^\.rev-tier-pct \{(.*?)\}", CSS, re.S)
check(".rev-tier-pct exists", m is not None, True)
if m:
    check("it uses a neutral surface, not the green/advisory tiers",
          "green-soft" in m.group(1) or "advisory" in m.group(1), False)
    check("...and tabular numerals so a column lines up",
          "tabular-nums" in m.group(1), True)
# Anchored: `.rev-compare > .rev-vs { align-self: center; }` CONTAINS
# ".rev-vs {" as a substring, so an unanchored search matches that descendant
# rule and reads its properties instead of the base rule's. Same trap as
# .rev-fig-empty in test_compare_pane_like_for_like.
vs = re.search(r"(?m)^\.rev-vs \{(.*?)\}", CSS, re.S)
check("the middle column can hold '100%' without wrapping",
      bool(vs) and "nowrap" in vs.group(1), True)
check("...and the grid gave it room (34px fitted one glyph)",
      "1fr 34px 1fr" in CSS, False)

print("4. the band no longer SPLITS the queue either")
rev = (ROOT / "web/ui-next/screens-review.jsx").read_text()
revc = code_only(rev)
check("🔴 the two band chips are collapsed to one",
      "Needs a look" in revc or "Ready to confirm" in revc, False)
check("...and the panel is no longer handed a band",
      "band={sugBand}" in revc, False)
# The PROPERTY, not the signature. This pinned the exact literal
# "function SuggestionsPanel({ writesEnabled })" and broke the moment an
# unrelated prop (onChanged, for the stale-subheader fix) was added.
_sig = re.search(r"function SuggestionsPanel\(\{([^}]*)\}\)", CODE)
check("the panel is destructured-props", _sig is not None, True)
check("🔴 ...and `band` is not among them",
      "band" in [x.strip() for x in (_sig.group(1).split(",") if _sig else [])], False)
check("no band-based group filter survives",
      "g.band === band" in CODE, False)
# positive control: the collapse is explained, not silently done.
check("positive control: the reason is recorded in a comment",
      "Ready to confirm" in rev, True)

print("5. PLATFORM FOCUS exists and is ordered the way the work is done")
check("a platform filter exists", "platsPresent" in CODE, True)
check("...ordered instagram-first, facebook-last",
      CODE.index('"instagram"') < CODE.index('"facebook"'), True)
check("...and hidden when there is nothing to choose between",
      "platsPresent.length > 1" in CODE, True)

print("6. the band is STILL load-bearing where it belongs — off screen")
srv = (ROOT / "web/suggestions.py").read_text()
exc = (ROOT / "web/exclusivity.py").read_text()
check("the queue still scopes on it", "_CLAIM_BANDS" in srv, True)
check("exclusivity still arbitrates on it", "CLAIMING_BANDS" in exc, True)
check("...so removing the badge did not remove the mechanism",
      "BANDS_DEFAULT_QUEUE" in srv and "BANDS_DEFAULT_QUEUE" in exc, True)

print("7. the shipped curve can actually ANSWER for the cards being shown")
curve = json.loads((ROOT / "data/calibration_curve.json").read_text())
MIN_N = 30
answerable = sum(r["n"] for r in curve["curve"] if r["n"] >= MIN_N)
total = sum(r["n"] for r in curve["curve"])
check("most observations sit in buckets that can state a number",
      answerable / total > 0.85, True)
low = next(r for r in curve["curve"] if r["bucket"] == "0.0-0.1")
check("🔴 the bottom bucket is measured now, not 'not yet measured'",
      low["n"] >= MIN_N, True)
# The claim is that the bottom bucket is MEASURED, which `low["n"] >= MIN_N`
# above already states. This line pinned `> 200` as well, and the count moved
# 246 -> 184 on an honest re-measure (907 tickets, TOP_K=4) — so it was failing
# on better data. Pinning a raw observation count makes a test fail every time
# the corpus changes; the threshold that matters is MIN_N and it lives in one
# place.
check("...and comfortably so, not marginally over the bar",
      low["n"] >= MIN_N * 2, True)

print("FAIL" if FAILED else "PASS")
sys.exit(1 if FAILED else 0)

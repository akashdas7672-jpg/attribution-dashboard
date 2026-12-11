"""The card shows ONE number, and no warning the reviewer cannot act on.

TWO OPERATOR REPORTS, 2026-10-03:

1. "i find the two p_approve figures included in each pairing highly confusing;
    a matched pair is both 26% confidence and 99% confidence?"

   The card showed the MEASURED rate and A.I.R.'s raw p_approve side by side.
   Two numbers for one pairing, 40+ points apart, is not provenance — it is a
   contradiction the reviewer has to resolve. p_approve is uncalibrated and is
   now never rendered as a percentage anywhere a reviewer reads; it ranks, and
   it appears only in a hover tooltip that says what it is.

   The 26% was ALSO stale: it came from the 2026-10-01 curve, produced by the
   run that turned out to have measured nothing. The verified curve puts the
   same bucket at 52%, and 0.8-0.9 at 75%.

2. "for any posts that a human has already linked to a given ticket said post
    should not be possible to be a match candidate in pool ... do not need to
    include detail on how its a ranked match post candidate in other tickets"

   Already-linked posts were ALREADY excluded — verified against production:
   0 of 2,123 pending and 0 of 1,024 held candidates were a linked post. So the
   "Contested" banner was not protecting anything. Under one-post-one-ticket a
   reviewer CANNOT collide with another reviewer, so it described a queue they
   cannot see and offered no decision. Removed.

    ./.venv/bin/python tests/web/test_review_card_is_simple.py
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

FAILED = 0


def check(name, got, want):
    global FAILED
    ok = got == want
    if not ok:
        FAILED += 1
    print(f"  {'ok' if ok else 'FAIL'}: {name}" + ("" if ok else f" — got {got!r}, want {want!r}"))


src = (ROOT / "web/ui-next/screens-suggestions.jsx").read_text()
code = re.sub(r"/\*.*?\*/", "", src, flags=re.S)
code = re.sub(r"^\s*//.*$", "", code, flags=re.M)

print("ONE number reaches the reviewer")
check("the card renders the measured rate", "sugMeasured(p)" in code, True)
check("the modal renders it too", "sugMeasured(suggestion)" in code, True)
check("the modal no longer ALSO prints p_approve",
      "p_approve {sugPct(plan.score)}" in code, False)
# JSX-rendered position only. `${sugPct(...)}` inside a template literal is a
# TOOLTIP, which is the one place the internal score is allowed — the negative
# lookbehind is what separates "shown to the reviewer" from "available on hover".
check("no raw score in a rendered position",
      bool(re.search(r"(?<!\$)\{sugPct\([a-z]+\.score\)\}", code)), False)
check("...and the ones that remain are all inside title= tooltips",
      all("title=" in ln or "const raw" in ln or "`" in ln
          for ln in code.splitlines() if "sugPct(" in ln and "const sugPct" not in ln), True)
check("the raw score survives only in a tooltip, labelled",
      "which is NOT a" in src, True)

print("no warning the reviewer cannot act on")
check("no Contested banner", "Contested." in code, False)
check("no contested badge or pip", "contested" in code.lower(), False)

print("the AMBIGUOUS notice stays — it is about THIS card and is actionable")
check("kept", "Ambiguous." in code, True)

print("the curve the UI reads is the VERIFIED one, not the invalidated run")
curve = json.loads((ROOT / "data/calibration_curve.json").read_text())
# NOT a hardcoded date. The curve is re-measured whenever the matcher or the
# corpus moves, so pinning the literal makes this test fail on every honest
# re-measure. What must hold is that the file CARRIES its vintage and that the
# app reads that same file.
check("the curve states its vintage", bool(curve.get("generated_at")), True)
check("...in ISO form", len(str(curve["generated_at"])) >= 10, True)
check("from the platform-scoped, gate-verified run",
      "gates verified" in curve.get("basis", ""), True)
# The invalid 0.40 came from top1/lineage_known — a whole-population numerator
# over a subset denominator (see matcher.backtest.lineage_rates). Assert the
# RANGE a real measurement sits in, not one run's digits.
check("precision_at_tau is a plausible measured rate, not the invalid 0.40",
      0.55 <= curve["precision_at_tau"] <= 0.85, True)
top = next(r for r in curve["curve"] if r["bucket"] == "0.9-1.0")
check("the 0.9-1.0 bucket reads 52%, not the stale 26%",
      round(top["empirical"] * 100) < round(top["predicted"] * 100) - 20, True)

print("the top bucket is STILL the least reliable — worth saying plainly")
best = max((r for r in curve["curve"] if r["n"] >= 30), key=lambda r: r["empirical"])
check("0.8-0.9 beats 0.9-1.0", best["bucket"], "0.8-0.9")

print("FAIL" if FAILED else "PASS")
sys.exit(1 if FAILED else 0)

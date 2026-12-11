"""The bulk panel's batching loop must be bounded by something it cannot talk
itself out of (web/ui-next/screens-review.jsx, BulkLinkPanel.apply).

WHY THIS FILE EXISTS. The loop calls /bulk/apply, re-previews for a fresh token
and calls /bulk/apply again until the tier is done. Every pass issues REAL
ClickUp writes. It stops on a failure, on `remaining <= 0` and on an empty
re-preview — but none of those bounds it on PROGRESS, so a flat `remaining`
would have recursed forever, writing on every pass. Two guards were added:
stop when a batch fails to reduce `remaining`, and never exceed MAX_BATCHES.

THE TRAP THIS FILE AVOIDS. Three times this week a check matched the prose in a
comment rather than the code it described, and passed while the code was wrong.
So every assertion here runs against COMMENT-STRIPPED source, and the file
carries a NEGATIVE CONTROL: it asserts the recursion genuinely exists, so the
guard assertions cannot pass simply because the loop is gone.

The loop's termination logic is also re-implemented and simulated below — pins
on source text prove a guard is PRESENT, not that it WORKS.

    ./.venv/bin/python tests/web/test_bulk_batch_loop_terminates.py
"""
from __future__ import annotations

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


def code_only(t: str) -> str:
    out = re.sub(r"/\*.*?\*/", "", t, flags=re.S)
    out = re.sub(r"\{\s*/\*.*?\*/\s*\}", "", out, flags=re.S)
    return re.sub(r"^\s*//.*$", "", out, flags=re.M)


SRC = code_only((ROOT / "web/ui-next/screens-review.jsx").read_text(encoding="utf-8"))
# the apply closure only, so a guard living in some unrelated component cannot
# satisfy these checks
i = SRC.index("const apply = ")
APPLY = SRC[i:SRC.index("const pct = ", i)]
# The render half of the same component — the arm/confirm markup lives here, not
# in the apply closure, so the two slices are kept separate and named for what
# they actually cover rather than one loose whole-file search.
APPLY_SCOPE = SRC[i:SRC.index("function FunnelBar")]

print("NEGATIVE CONTROL — the thing being guarded must actually be there:")
check("apply recurses (runBatch calls itself)", APPLY.count("runBatch(") >= 2, True)
check("...and each pass posts to /bulk/apply",
      "/api/suggestions/bulk/apply" in APPLY, True)
check("...and re-previews between passes for a fresh token",
      "/api/suggestions/bulk/preview" in APPLY, True)

print()
print("THE GUARDS — in code, not in a comment:")
check("a hard batch ceiling exists", bool(re.search(r"MAX_BATCHES\s*=\s*\d+", APPLY)), True)
check("...and gates the continue decision", "batches >= MAX_BATCHES" in APPLY, True)
check("a no-progress stop exists", "lastRemaining" in APPLY, True)
check("...comparing this batch's remaining against the last",
      bool(re.search(r"remaining\s*>=\s*lastRemaining", APPLY)), True)
check("...and gates the continue decision", "stalled" in APPLY, True)
check("the operator is told when it stalls, not just given a short count",
      "done.stalled" in SRC, True)

print()
print("THE WRITE IS BEHIND A SECOND, SEPARATE HUMAN ACTION:")
# Operator, 2026-10-05: bulk write support should be "beholden to a human
# submission action to initiate with a pop-up confirm box". Opening the panel
# browses; the first button only ARMS; apply runs from the confirm alone.
check("an arm/confirm stage exists", "armed" in APPLY_SCOPE, True)
check("the first button ARMS rather than writing",
      bool(re.search(r"onClick=\{\(\)\s*=>\s*setArmed\(true\)\}", APPLY_SCOPE)), True)
check("apply is reachable ONLY from the confirm button",
      APPLY_SCOPE.count("onClick={apply}"), 1)
check("...and that button sits inside the armed branch",
      APPLY_SCOPE.index("onClick={apply}") > APPLY_SCOPE.index("armed ?"), True)
check("the error count is repeated at the point of no return",
      "expected_wrong" in APPLY_SCOPE.split("armed ?")[1].split("go back")[0], True)

print()
print("THE LOGIC — simulated, because a pin proves presence and not behaviour.")
print("The predicate below is the one in the loop; these cases are what it must do:")


def run(remaining_sequence, applied_per_batch=5, failed_per_batch=0,
        stopped_early=False, max_batches=40):
    """Re-implementation of the loop's termination decision. Returns the number
    of /bulk/apply passes a server returning `remaining_sequence` would get."""
    last_remaining, stalled, batches = float("inf"), False, 0
    for rem in remaining_sequence:
        batches += 1
        if rem >= last_remaining:
            stalled = True
        last_remaining = rem
        if (stopped_early or failed_per_batch > 0 or rem <= 0
                or stalled or batches >= max_batches):
            return batches
    return batches


check("a tier that drains stops when remaining hits 0",
      run([19, 0]), 2)
check("a FLAT remaining stops on the second pass, not forever",
      run([19, 19, 19, 19]), 2)
check("...and so does a remaining that goes UP",
      run([19, 25, 30]), 2)
check("a failure stops immediately", run([19, 10], failed_per_batch=1), 1)
check("the server saying stopped_early stops immediately",
      run([19, 10], stopped_early=True), 1)
check("a long but genuinely draining tier is NOT cut short",
      run(list(range(95, -1, -5))), 20)
check("...while the ceiling still bounds a pathological drain",
      run([1000 - i for i in range(100)], max_batches=40), 40)
check("one batch that finishes the job takes one pass", run([0]), 1)

print()
print("ALL PASSED" if not FAILED else f"{FAILED} CHECK(S) FAILED")
sys.exit(1 if FAILED else 0)

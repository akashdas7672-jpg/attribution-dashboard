"""A reviewer must be told what happened to their decision.

THE GAP THIS PINS (operator, 2026-10-01: "if in UI the user doesnt get clear/any
confirmation their action was submitted or made thats a different issue").

Affirm was already honest — a modal that previews the write, says "Linking…",
then shows the result. Reject was not, in three distinct ways on ONE line:

    onClick={() => { reject(p.suggestion_id); if (oneAtATime) setStepped(stepped + 1); }}

  1. reject() is async and was NOT awaited, so the card advanced whether or not
     the write landed. The reviewer saw the next pairing either way.
  2. On success nothing was said at all — the card just moved. Indistinguishable
     from a click that did nothing.
  3. On failure it set `err`, and `err` replaces the ENTIRE panel with
     "Suggestions unavailable" — a queue-load message for a per-action failure,
     shown after the reviewer had already been advanced past the pairing that
     did not save.

Latency is fine. Not knowing is not.

    ./.venv/bin/python tests/web/test_decision_feedback.py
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


src = (ROOT / "web/ui-next/screens-suggestions.jsx").read_text()
code = re.sub(r"/\*.*?\*/", "", src, flags=re.S)
code = re.sub(r"^\s*//.*$", "", code, flags=re.M)

print("the write lands before the card moves")
check("reject is awaited", "await T.suggestionReject" in code, True)
check("advancing is a parameter of the save, not a sibling of it",
      "reject(p.suggestion_id, oneAtATime)" in code, True)
check("the old fire-and-advance click is gone",
      "reject(p.suggestion_id); if (oneAtATime)" in code, False)

print("success is stated, not implied")
check("a confirmation is set after the await", 'setSaved("Not a match' in code, True)
check("and rendered", 'className="sub-banner sub-banner-ok"' in code, True)
check("...with a style that actually exists",
      ".sub-banner-ok" in (ROOT / "web/ui-next/styles.css").read_text(), True)
check("the button reports in-flight work", '"Saving' in code, True)

print("a failed decision does not masquerade as a broken queue")
check("decision errors have their own state", "setActionErr" in code, True)
check("a failed reject no longer sets the panel-level error",
      bool(re.search(r"catch \(e\) \{ setErr\(e\.message\); \}\s*\n\s*finally \{ setBusy", code)), False)
check("it renders inline as 'Not saved.'", "<b>Not saved.</b>" in code, True)

print("a failure must NOT advance past the undecided pairing")
m = re.search(r"const reject = async[\s\S]*?\n  \};", code)
body = m.group(0) if m else ""
check("reject body found", bool(body), True)
adv = body.index("setStepped") if "setStepped" in body else -1
cat = body.index("catch") if "catch" in body else -1
check("the advance sits in the success path, before catch", adv != -1 and cat != -1 and adv < cat, True)
check("the catch does not advance", "setStepped" not in body[cat:], True)

print("a new ticket starts with a clean slate")
check("confirmation and error are cleared on ticket change",
      "setActionErr(null); setSaved(null);" in code, True)

print("FAIL" if FAILED else "PASS")
sys.exit(1 if FAILED else 0)

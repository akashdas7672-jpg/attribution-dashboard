"""Content guardrail gate for the Pulse archive lane — the MANDATORY first
step on every retrieved item (transcript moments AND our own past captions)
before it is shown.

Self-contained: rules live in web/guardrails.json (the single source of truth),
reimplemented from the founder-qt-engine spec — no cross-project dependency.

Contract (never skipped, never overridden):
  * PASS    -> show.
  * CAUTION -> show WITH the reason flag(s) visible.
  * BLOCK   -> drop silently; never display.

A BLOCK match always wins over a CAUTION match. Matching is case-insensitive
regex over the avoid-lane patterns; the engage lanes describe the allowed
topical space and are not part of the gate. (They were the steering prompt for
the AI title lane, deleted 2026-07-16 — kept because they document the topical
space, and ENGAGE_LANES stays importable for that.)
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Callable, List

_RULES_PATH = Path(__file__).resolve().parent / "guardrails.json"

PASS, CAUTION, BLOCK = "PASS", "CAUTION", "BLOCK"
_SEVERITY_RANK = {PASS: 0, CAUTION: 1, BLOCK: 2}


class _Lane:
    __slots__ = ("id", "severity", "label", "reason", "regexes")

    def __init__(self, d: dict):
        self.id = d["id"]
        self.severity = d["severity"]
        self.label = d["label"]
        self.reason = d["reason"]
        self.regexes = [re.compile(p, re.IGNORECASE) for p in d["patterns"]]

    def matches(self, text: str) -> bool:
        return any(r.search(text) for r in self.regexes)


def _load():
    data = json.loads(_RULES_PATH.read_text())
    lanes = [_Lane(d) for d in data["avoid_lanes"]]
    return data, lanes


_DATA, _LANES = _load()
ENGAGE_LANES: List[str] = _DATA.get("engage_lanes", [])


def check(text: str) -> dict:
    """Classify one suggestion. Returns:
        {"verdict": PASS|CAUTION|BLOCK,
         "flags": [labels...],            # the avoid lanes that tripped
         "reasons": [{lane,label,severity,reason}...]}
    The verdict is the highest severity among matched lanes (BLOCK > CAUTION)."""
    text = text or ""
    reasons = []
    verdict = PASS
    for lane in _LANES:
        if lane.matches(text):
            reasons.append({"lane": lane.id, "label": lane.label,
                            "severity": lane.severity, "reason": lane.reason})
            if _SEVERITY_RANK[lane.severity] > _SEVERITY_RANK[verdict]:
                verdict = lane.severity
    flags = [r["label"] for r in reasons]
    return {"verdict": verdict, "flags": flags, "reasons": reasons}


def screen(items: List[dict], text_of: Callable[[dict], str]) -> List[dict]:
    """Run the gate over a list of candidate dicts. BLOCK items are dropped
    silently; survivors get `guardrail` attached ({verdict, flags, reasons}).
    This is the mandatory first step — callers must route every suggestion here
    before display, and must never re-add a dropped (BLOCK) item."""
    out = []
    for it in items:
        g = check(text_of(it))
        if g["verdict"] == BLOCK:
            continue
        out.append({**it, "guardrail": g})
    return out

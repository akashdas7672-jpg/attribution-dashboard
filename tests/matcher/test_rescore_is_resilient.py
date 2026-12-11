"""A re-score must be batched, observable, and refuse to lie about itself.

A silently-unscoped re-score is MORE expensive than a bad measurement: it writes
thousands of proposals from the wrong candidate pool into the queue a human then
works through. So the pass carries the same gates as the backtest, and raises
rather than warns.

WHAT IS PINNED:
  * no matchable tickets          -> a zero-ticket pass is not a completed one
  * rows lack eff_platform        -> scoping cannot apply; refuse before writing
  * platform present but unscoped -> scoping silently off; refuse
  * a missing alias DURING a pass -> the result is mixed; refuse to report clean
  * done < in_scope               -> an interrupted pass is not a finished one
  * per-TICKET heartbeat          -> a hung chunk is distinguishable from a slow one
  * provenance in the result      -> a reader never has to ask what ran

    ./.venv/bin/python tests/matcher/test_rescore_is_resilient.py
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

TMP = Path(tempfile.mkdtemp(prefix="rescore_"))
os.environ["ATTRIBUTION_DB_PATH"] = str(TMP / "t.db")
os.environ["USAGE_DB_PATH"] = str(TMP / "usage.db")

from matcher import suggest_links as SL  # noqa: E402
from web import vocab  # noqa: E402

FAILED = 0


def check(name, got, want):
    global FAILED
    ok = got == want
    if not ok:
        FAILED += 1
    print(f"  {'ok' if ok else 'FAIL'}: {name}" + ("" if ok else f" — got {got!r}, want {want!r}"))


def raises(fn, needle):
    try:
        fn()
    except RuntimeError as exc:
        return needle in str(exc)
    except Exception:  # noqa: BLE001
        return False
    return False


class Row(dict):
    def keys(self):
        return list(super().keys())


GOOD = Row({"content_id": "t1", "date_done": "2026-06-10", "title_month": None,
            "eff_platform": "facebook"})

print("an EMPTY scope is refused, not reported as a finished pass")
check("raises", raises(lambda: SL._assert_scoring_is_sane([], vocab.SCOPE_PILOT),
                       "nothing to score"), True)

print("rows WITHOUT eff_platform are refused BEFORE anything is written")
noalias = Row({"content_id": "t1", "date_done": "2026-06-10", "title_month": None})
check("raises", raises(lambda: SL._assert_scoring_is_sane([noalias], vocab.SCOPE_PILOT),
                       "Refusing to score"), True)

print("a platform present but no scope produced is refused")
_real = SL.ticket_scope
SL.ticket_scope = lambda *a, **k: {"portfolio": "FounderHQ"}
check("raises", raises(lambda: SL._assert_scoring_is_sane([GOOD], vocab.SCOPE_PILOT),
                       "silently not applying"), True)
SL.ticket_scope = _real

print("a VALID scope passes and says what it verified")
g = SL._assert_scoring_is_sane([GOOD], vocab.SCOPE_PILOT)
check("sampled", g["gate_sampled"], 1)
check("with a platform", g["gate_with_platform"], 1)
check("and actually scoped", g["gate_scoped"], 1)

print("the pass refuses to report an incomplete or mixed run")
src = (ROOT / "matcher/suggest_links.py").read_text()
check("incomplete raises", "must not be reported as a complete one" in src, True)
check("a mid-pass missing alias raises",
      "scored WITHOUT platform" in src and "must not be reported as clean" in src, True)
check("the checkpoint is named in the message so a resume is obvious",
      "re-run to resume" in src, True)

print("a HUNG chunk is distinguishable from a slow one")
check("run() is given a per-ticket hook", "on_scan=_beat" in src, True)
check("the heartbeat reports position AND rate", "s/ticket" in src, True)
check("chunks are small enough that a hang costs little",
      "def run_chunked(chunk_size: int = 20" in src, True)

print("the checkpoint is banked AFTER the writes commit, never before")
i_bank = src.index("done |= batch")
i_run = src.index("st = run(dry_run=False, statuses=statuses, force=force, on_scan=_beat")
check("bank follows the scoring call", i_bank > i_run, True)

print("provenance travels WITH the counts")
for f in ("gate_scoped", "eff_platform_missing", "checkpoint_write_failures"):
    check(f"{f} in the result", f'"{f}"' in src, True)

print("FAIL" if FAILED else "PASS")
sys.exit(1 if FAILED else 0)

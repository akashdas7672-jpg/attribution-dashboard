"""A long run that stops progressing must EXIT, not squat.

THE INCIDENT (2026-10-04). A diagnostic backtest hung on ticket 352 and sat
there. It held no lock and raised nothing — it simply stopped, while still
holding its process and competing for IO on a network-attached volume. With the
page cache cold, the review queue's own query went from 17ms to 15,655ms and
THE REVIEW QUEUE TIMED OUT FOR THE OPERATOR.

A background job took down the foreground one.

The per-ticket heartbeat made the stall VISIBLE (ten minutes of silence on a
known ticket number; without it, slow and stuck look identical). But visible is
not handled — it still took a human noticing and killing the process.

A run that has stopped progressing has already failed. It should say so and
exit, leaving its checkpoint intact for a resume, rather than hold resources a
live request needs.

    ./.venv/bin/python tests/ingest/test_stall_watchdog.py
"""
from __future__ import annotations

import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

from ingest.progress import StallWatchdog  # noqa: E402

FAILED = 0


def check(name, got, want):
    global FAILED
    ok = got == want
    if not ok:
        FAILED += 1
    print(f"  {'ok' if ok else 'FAIL'}: {name}" + ("" if ok else f" — got {got!r}, want {want!r}"))


print("steady progress never trips it")
dog = StallWatchdog(stall_after_s=0.3, label="t")
for _ in range(5):
    time.sleep(0.05)
    dog.beat()
check("five quick beats, no raise", True, True)

print("a stall RAISES on the next beat")
dog2 = StallWatchdog(stall_after_s=0.1, label="backtest")
dog2.beat()
time.sleep(0.25)
try:
    dog2.beat()
    check("raised", False, True)
except RuntimeError as exc:
    check("raised", True, True)
    check("names the job", "backtest stalled" in str(exc), True)
    check("tells you to RESUME, not restart", "resume rather than restart" in str(exc), True)
    check("says why exiting matters", "live request" in str(exc), True)

print("check() catches a stall DURING a unit, where beat() is never reached")
# This is the real incident shape: the hang happened INSIDE the work, so the
# per-unit beat was never called again and nothing noticed.
dog3 = StallWatchdog(stall_after_s=0.1, label="suggest_links")
dog3.beat()
time.sleep(0.25)
try:
    dog3.check()
    check("check() raised", False, True)
except RuntimeError as exc:
    check("check() raised", True, True)
    check("...and says mid-unit", "mid-unit" in str(exc), True)

print("check() does NOT consume a beat")
dog4 = StallWatchdog(stall_after_s=5.0, label="t")
dog4.beat()
before = dog4._count
dog4.check()
check("count unchanged", dog4._count, before)

print("both long runs are wired to it")
bt = (ROOT / "matcher/backtest.py").read_text()
sl = (ROOT / "matcher/suggest_links.py").read_text()
check("backtest beats per ticket", "dog.beat()" in bt, True)
check("suggest_links beats per ticket", "_dog.beat()" in sl, True)
check("backtest limit is tunable", "BACKTEST_STALL_S" in bt, True)
check("suggest_links limit is tunable", "SUGGEST_STALL_S" in sl, True)

print("the default is generous enough not to fire on honest slowness")
check("300s against ~2s/ticket", StallWatchdog().stall_after_s, 300.0)

print("FAIL" if FAILED else "PASS")
sys.exit(1 if FAILED else 0)

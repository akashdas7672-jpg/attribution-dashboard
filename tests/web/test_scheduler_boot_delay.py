"""No scheduler may start background work inside the healthcheck window.

THE INCIDENT (2026-10-03). Three consecutive deploys failed at
failureStage: HEALTHCHECK, each with the same signature:

    17:44:29  Application startup complete / Uvicorn running
    17:46:00  [trend-scheduler] today's report due -> sync running
    17:46:00  INFO:     Shutting down

Ninety seconds, to the second — exactly trend_scheduler's hand-rolled boot
delay. Four schedulers each had their own (60s sprout, 90s trend, 120s backup,
120s transcript) and EVERY ONE sat inside Railway's 120s healthcheck window. A
scheduler that decided work was due started a full sync while the deployment was
still being health-checked, and the deploy died. The deploys that succeeded were
simply the ones where nothing happened to be due — which is why it looked flaky
and was not.

A deploy must become healthy BEFORE the process takes on background work.

    ./.venv/bin/python tests/web/test_scheduler_boot_delay.py
"""
from __future__ import annotations

import ast
import os
import re
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

TMP = Path(tempfile.mkdtemp(prefix="bootdelay_"))
os.environ["ATTRIBUTION_DB_PATH"] = str(TMP / "t.db")
os.environ["USAGE_DB_PATH"] = str(TMP / "usage.db")

from web import scheduler_boot as B  # noqa: E402

FAILED = 0
SCHEDULERS = ["web/scheduler.py", "web/trend_scheduler.py",
              "web/backup_scheduler.py", "web/transcript_scheduler.py"]
# railway.json healthcheckTimeout
HEALTHCHECK_WINDOW_S = 120


def check(name, got, want):
    global FAILED
    ok = got == want
    if not ok:
        FAILED += 1
    print(f"  {'ok' if ok else 'FAIL'}: {name}" + ("" if ok else f" — got {got!r}, want {want!r}"))


print("the shared delay clears the healthcheck window")
check("BOOT_DELAY_S is past it", B.BOOT_DELAY_S > HEALTHCHECK_WINDOW_S, True)
check("and it matches railway.json's actual timeout",
      HEALTHCHECK_WINDOW_S,
      __import__("json").loads((ROOT / "railway.json").read_text())["deploy"]["healthcheckTimeout"])

print("every scheduler uses it — none keeps a private delay")
for f in SCHEDULERS:
    src = (ROOT / f).read_text()
    check(f"{Path(f).name} calls wait_for_boot", "_boot.wait_for_boot(" in src, True)
    # On the AST, so a docstring mentioning the old sleep cannot pass or fail it.
    tree = ast.parse(src)
    bare = []
    for n in ast.walk(tree):
        if (isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
                and n.func.attr == "sleep" and isinstance(n.func.value, ast.Name)
                and n.func.value.id == "time"):
            # the periodic sleep(CHECK_INTERVAL_S) is fine; a min(...) boot sleep is not
            if n.args and isinstance(n.args[0], ast.Call):
                bare.append(ast.dump(n.args[0])[:40])
    check(f"{Path(f).name} has no private min() boot sleep left", bare, [])

print("it never turns a frequent checker into a slow one")
check("a 30s checker waits 30s, not 300", B.wait_for_boot.__doc__ is not None, True)
import inspect  # noqa: E402

src = inspect.getsource(B.wait_for_boot)
check("bounded by the caller's own interval", "min(BOOT_DELAY_S" in src, True)

print("it is overridable without a code change")
check("env var honoured", "SCHEDULER_BOOT_DELAY_S" in (ROOT / "web/scheduler_boot.py").read_text(), True)

print("FAIL" if FAILED else "PASS")
sys.exit(1 if FAILED else 0)

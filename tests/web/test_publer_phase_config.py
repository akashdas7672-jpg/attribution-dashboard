"""A phase may not reference a name that does not exist.

THE BUG (found 2026-10-03 by the job ledger, one day after the ledger existed):

    publer.sync(PUBLER_SINCE, PUBLER_ACCOUNTS)

NEITHER NAME WAS EVER DEFINED anywhere in the repo, so the phase raised
NameError on every run where PUBLER_API_TOKEN was set — and it is set. The sync
printed a traceback to stderr and carried on; nothing read stderr.

publer_seats (10 rows) and post_attribution (1,530 rows) prove it worked once,
so this was a REGRESSION that then sat there invisibly. It surfaced the moment
there was a ledger: the canary went red on "job_health: not OK: publer" and the
ledger row carried the NameError verbatim.

This pins the config so the names exist, and pins the import-time guard that
would have caught it: every RUNNER must be callable and every name it closes
over must resolve.

    ./.venv/bin/python tests/web/test_publer_phase_config.py
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

TMP = Path(tempfile.mkdtemp(prefix="publer_"))
os.environ["ATTRIBUTION_DB_PATH"] = str(TMP / "t.db")
os.environ["USAGE_DB_PATH"] = str(TMP / "usage.db")
for v in ("PUBLER_SINCE", "PUBLER_ACCOUNTS", "PUBLER_API_TOKEN"):
    os.environ.pop(v, None)

from web import syncjob as S  # noqa: E402

FAILED = 0


def check(name, got, want):
    global FAILED
    ok = got == want
    if not ok:
        FAILED += 1
    print(f"  {'ok' if ok else 'FAIL'}: {name}" + ("" if ok else f" — got {got!r}, want {want!r}"))


print("the names the phase needs now EXIST")
check("_publer_since is callable", callable(S._publer_since), True)
check("_publer_accounts is callable", callable(S._publer_accounts), True)
# Checked on the COMPILED function, not the file text: the docstring above
# quotes the broken call on purpose, and a substring search cannot tell a
# reference from a description of one.
check("the phase no longer REFERENCES the undefined globals",
      [g for g in S.RUNNERS["publer"].__code__.co_names
       if g in ("PUBLER_SINCE", "PUBLER_ACCOUNTS")], [])

print("a rolling lookback by default — the feed is a scheduling view")
since = S._publer_since()
check("an ISO date", len(since) == 10 and since[4] == "-", True)
check("in the past", since < "2026-12-31", True)
check("no accounts filter by default (all of them)", S._publer_accounts(), None)

print("both are overridable for a backfill")
os.environ["PUBLER_SINCE"] = "2026-01-01"
check("explicit since wins", S._publer_since(), "2026-01-01")
os.environ["PUBLER_ACCOUNTS"] = " a1 , a2 ,"
check("accounts parse and strip", S._publer_accounts(), ["a1", "a2"])
os.environ.pop("PUBLER_SINCE"); os.environ.pop("PUBLER_ACCOUNTS")

print("no token is still a CLEAN no-op, reporting zero units not a crash")
check("returns 0", S.RUNNERS["publer"](), 0)

print("THE GUARD THAT WOULD HAVE CAUGHT IT: every phase resolves its own names")
# A NameError inside a phase body cannot be caught by import alone, but a phase
# that references a module-level name which does not exist CAN be: compile the
# module and check every global a RUNNER closes over is actually defined.
import web.syncjob as mod  # noqa: E402

missing = {}
for name, fn in S.RUNNERS.items():
    for g in fn.__code__.co_names:
        if g.isupper() and not hasattr(mod, g) and not hasattr(__builtins__, g):
            missing.setdefault(name, []).append(g)
check("no phase references an undefined MODULE-LEVEL constant", missing, {})

print("FAIL" if FAILED else "PASS")
sys.exit(1 if FAILED else 0)

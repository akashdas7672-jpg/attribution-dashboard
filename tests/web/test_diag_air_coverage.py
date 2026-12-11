"""A.I.R. <-> Pulse coverage probe (web/diag_air_coverage.py) — the no-op contract.

No network, no pytest, no Postgres. Run directly:
    ./.venv/bin/python tests/web/test_diag_air_coverage.py

This endpoint reaches a SECOND database (A.I.R.'s Postgres) over the network, so
the only behaviour that can be proven offline is the one that matters for deploy
safety: it must DEGRADE, never raise. Every other ingest on this optional path
(`ingest/air_meta.py:130`, `ingest/air_insights.py:286`) returns a clean rc=0
no-op when `AIR_DATABASE_URL` is unset, and this route must match that contract —
an environment without the DSN has to boot, serve, and answer honestly rather
than 500.

Proves:
  1. Importing + attaching the module never breaks app boot without a DSN.
  2. With no DSN the route answers 200 with `available: false` and a REASON —
     not an exception, and not a silent empty result that reads as "A.I.R. has
     nothing", which is the failure mode that would send us hunting a phantom
     coverage gap.
  3. The reason names the missing variable, so the fix is self-evident.
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

_TMP = tempfile.mkdtemp(prefix="diag_air_cov_test_")
os.environ["ATTRIBUTION_DB_PATH"] = str(Path(_TMP) / "test.db")
os.environ.setdefault("SESSION_SECRET", "test-secret-never-real")
os.environ.setdefault("KLIPER_DISABLE_AUTH", "1")
# The point of the test: no DSN. Cleared explicitly so a developer's exported
# value cannot make this pass for the wrong reason.
os.environ.pop("AIR_DATABASE_URL", None)

from db import db  # noqa: E402

db.init_db()

FAILED = 0


def check(name, got, want):
    global FAILED
    ok = got == want
    if not ok:
        FAILED += 1
    print(f"  {'ok' if ok else 'FAIL'}: {name}" + ("" if ok else f" — got {got!r}, want {want!r}"))


from fastapi.testclient import TestClient  # noqa: E402
from web import api  # noqa: E402

client = TestClient(api.app)

print("no DSN — degrade, never raise:")
res = client.get("/api/diag/air-coverage")
check("route answers rather than 500", res.status_code, 200)
body = res.json()
check("available is False", body.get("available"), False)
check("a reason is given", bool(body.get("reason")), True)
check("the reason names the variable",
      "AIR_DATABASE_URL" in str(body.get("reason", "")), True)
check("no phantom zero-coverage payload", "air_only_total" in body, False)

print()
print("FAILED" if FAILED else "PASS", f"({FAILED} failure(s))" if FAILED else "")
sys.exit(1 if FAILED else 0)

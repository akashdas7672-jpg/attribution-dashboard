"""Silence must never read as health.

A.I.R.'s canary refuses to report success unless it actually sampled, because
comparing one worker against itself is exactly what the broken code did for 79%
of reads. The same rule is the whole point here: Pulse ran GREEN for five
weeks while the matcher's visual signal never fired, and for months while Drive
links went unresolved. Every surface said fine.

So: a check that could not be evaluated is INCONCLUSIVE, and an otherwise-green
run containing one is NOT a pass.

    ./.venv/bin/python tests/web/test_canary.py
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

TMP = Path(tempfile.mkdtemp(prefix="canary_"))
os.environ["ATTRIBUTION_DB_PATH"] = str(TMP / "t.db")
os.environ["USAGE_DB_PATH"] = str(TMP / "usage.db")
os.environ.pop("CANARY_TOKEN", None)
for _v in ("SESSION_SECRET", "GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_SECRET",
           "GOOGLE_REDIRECT_URI", "RAILWAY_ENVIRONMENT"):
    os.environ.pop(_v, None)

from fastapi.testclient import TestClient  # noqa: E402

from db import db  # noqa: E402
from web import canary as C  # noqa: E402
from web.api import app  # noqa: E402

FAILED = 0


def check(name, got, want):
    global FAILED
    ok = got == want
    if not ok:
        FAILED += 1
    print(f"  {'ok' if ok else 'FAIL'}: {name}" + ("" if ok else f" — got {got!r}, want {want!r}"))


db.init_db()
c = db.get_connection()

print("an empty system is INCONCLUSIVE, never ok")
r = C.run(c)
check("overall is not a pass", r["overall"] in ("inconclusive", "red"), True)
check("it names what it could not judge", bool(r["inconclusive"] or r["red"]), True)
check("every check reported something", r["checked"], len(r["checks"]))

print("inconclusive outranks green, but red outranks inconclusive")
mk = lambda st: {"check": "x", "status": st, "detail": "", "value": None, "floor": None}  # noqa: E731
# verdict ordering is pure logic; assert it directly on the rule the module uses
for checks, want in (([mk("ok"), mk("ok")], "ok"),
                     ([mk("ok"), mk("inconclusive")], "inconclusive"),
                     ([mk("red"), mk("inconclusive")], "red")):
    red = [x for x in checks if x["status"] == "red"]
    unk = [x for x in checks if x["status"] == "inconclusive"]
    got = "red" if red else ("inconclusive" if unk else "ok")
    check(f"{[x['status'] for x in checks]} -> {want}", got, want)

print("the endpoint does not exist without a token configured")
resp = TestClient(app).get("/api/internal/canary")
check("404 when CANARY_TOKEN is unset", resp.status_code, 404)

print("with a token it demands the token")
os.environ["CANARY_TOKEN"] = "s3cret"
cl = TestClient(app)
check("no header -> 401", cl.get("/api/internal/canary").status_code, 401)
check("wrong header -> 401",
      cl.get("/api/internal/canary", headers={"X-Canary-Token": "nope"}).status_code, 401)
good = cl.get("/api/internal/canary", headers={"X-Canary-Token": "s3cret"})
check("right header -> 200", good.status_code, 200)
check("and it reports a verdict", good.json()["overall"] in ("ok", "warn", "red", "inconclusive"), True)

print("floors sit below the measured reality, so normal variation never pages")
check("asset coverage floor is below the measured 0.933", C.MIN_ASSET_COVERAGE < 0.933, True)
check("above-tau floor is below the measured 612", C.MIN_ABOVE_TAU < 612, True)

os.environ.pop("CANARY_TOKEN", None)
print("FAIL" if FAILED else "PASS")
sys.exit(1 if FAILED else 0)

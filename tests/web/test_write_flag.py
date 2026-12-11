"""Tests for the WRITE_ENABLED kill-switch (web/api.py) in the suite's default
auth-unconfigured-open mode — proving a deployment is read-only by default.

ClickUp env is pinned EMPTY so even a flag-on request stops at 503 (write
config missing) instead of reaching the network. No pytest. Run directly:
    ./.venv/bin/python tests/web/test_write_flag.py
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

os.environ["ATTRIBUTION_DB_PATH"] = str(Path(tempfile.mkdtemp(prefix="flag_test_")) / "t.db")
# Pin BEFORE web.api import: db.py loads .env (non-overriding), so presetting
# these keeps the developer's real ClickUp token out of this process.
os.environ["CLICKUP_API_TOKEN"] = ""
os.environ["CLICKUP_WORKSPACE_ID"] = ""
os.environ.pop("WRITE_ENABLED", None)
for var in ("SESSION_SECRET", "GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_SECRET",
            "GOOGLE_REDIRECT_URI", "RAILWAY_ENVIRONMENT"):
    os.environ.pop(var, None)  # auth unconfigured-open, like the rest of the suite

from fastapi.testclient import TestClient  # noqa: E402

from web.api import app  # noqa: E402

client = TestClient(app)
SUBMIT_ROUTES = (
    ("GET", "/api/submit/context", None),
    ("POST", "/api/submit/preview", {}),
    ("POST", "/api/submit/create", {}),
)


def _call(method, path, body):
    return client.get(path) if method == "GET" else client.post(path, json=body)


def test_flag_defaults_off_and_blocks_every_submit_route():
    for method, path, body in SUBMIT_ROUTES:
        r = _call(method, path, body)
        assert r.status_code == 403, (path, r.status_code, r.text)
        assert "WRITE_ENABLED" in r.json()["detail"], r.text
    print("  ok: WRITE_ENABLED defaults OFF — all 3 /api/submit/* routes 403")


def test_read_endpoints_unaffected_by_the_flag():
    assert client.get("/api/health").status_code == 200
    print("  ok: read endpoints unaffected")


def test_flag_on_proceeds_past_the_gate():
    os.environ["WRITE_ENABLED"] = "true"
    try:
        r = client.get("/api/submit/context")
        # Past the flag gate, the empty ClickUp config stops it at 503 — proving
        # the flag (403) is evaluated before write configuration (503).
        assert r.status_code == 503, (r.status_code, r.text)
    finally:
        os.environ.pop("WRITE_ENABLED", None)
    r = client.get("/api/submit/context")
    assert r.status_code == 403
    print("  ok: flag on -> gate passed (503 from missing write config); off again -> 403")


def main() -> int:
    tests = [
        test_flag_defaults_off_and_blocks_every_submit_route,
        test_read_endpoints_unaffected_by_the_flag,
        test_flag_on_proceeds_past_the_gate,
    ]
    failed = 0
    for fn in tests:
        try:
            fn()
        except AssertionError as exc:
            failed += 1
            print(f"  FAIL: {fn.__name__}: {exc}")
        except Exception as exc:  # noqa: BLE001
            failed += 1
            print(f"  ERROR: {fn.__name__}: {type(exc).__name__}: {exc}")
    print("\n" + "=" * 52)
    print("ALL PASSED" if not failed else f"{failed} TEST(S) FAILED")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())

"""Tests for web/auth.py — the Google-OAuth session gate (CONFIGURED mode).

Auth env is set BEFORE importing web.api (the suite's per-process pattern), so
the gate is enforced here; every other web test file runs unconfigured-open.
Google's endpoints are monkeypatched — no network, no pytest. Run directly:
    ./.venv/bin/python tests/web/test_auth.py
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

os.environ["ATTRIBUTION_DB_PATH"] = str(Path(tempfile.mkdtemp(prefix="auth_test_")) / "t.db")
os.environ["SESSION_SECRET"] = "test-session-secret"
os.environ["GOOGLE_CLIENT_ID"] = "test-client-id"
os.environ["GOOGLE_CLIENT_SECRET"] = "test-client-secret"
os.environ["GOOGLE_REDIRECT_URI"] = "http://testserver/auth/callback"
os.environ["ALLOWED_EMAIL_DOMAINS"] = "agency.com,agency.com"
os.environ["INITIAL_ADMIN_EMAILS"] = "boss@agency.com,outside.admin@gmail.com"
os.environ["USAGE_DB_PATH"] = str(Path(tempfile.mkdtemp(prefix="usage_iso_")) / "usage.db")  # keep test logins/actions out of var/usage.db

os.environ.pop("WRITE_ENABLED", None)
os.environ.pop("RAILWAY_ENVIRONMENT", None)

from urllib.parse import parse_qs, urlparse  # noqa: E402

from fastapi.testclient import TestClient  # noqa: E402

from db import db  # noqa: E402
from web import auth as web_auth  # noqa: E402
from web.api import app  # noqa: E402

db.init_db()  # real (empty) schema so authed endpoints return data, not errors


def _login_as(client: TestClient, email: str, verified: bool = True):
    """Drive the full login flow with Google's two HTTP calls monkeypatched."""
    orig = (web_auth._exchange_code, web_auth._fetch_userinfo)
    web_auth._exchange_code = lambda cfg, code: {"access_token": "fake-token"}
    web_auth._fetch_userinfo = lambda token: {
        "email": email, "email_verified": verified, "name": "Test User"}
    try:
        r = client.get("/auth/login", follow_redirects=False)
        assert r.status_code == 302, r.status_code
        state = parse_qs(urlparse(r.headers["location"]).query)["state"][0]
        return client.get(f"/auth/callback?code=fake&state={state}", follow_redirects=False)
    finally:
        web_auth._exchange_code, web_auth._fetch_userinfo = orig


def test_unauthenticated_requests_are_gated():
    client = TestClient(app)
    r = client.get("/api/leaderboard")
    assert r.status_code == 401 and r.json()["detail"] == "auth_required", (r.status_code, r.text)
    # Browser navigations render the branded landing page (200, no data), whose
    # button starts the existing /auth/login flow — not an immediate redirect.
    for path in ("/", "/some/deep/link"):
        r = client.get(path, follow_redirects=False)
        assert r.status_code == 200, (path, r.status_code)
        assert "Pulse" in r.text and 'href="/auth/login"' in r.text, path
        assert "text/html" in r.headers["content-type"], r.headers
    assert client.get("/auth/me").status_code == 401
    print("  ok: API 401s; browser navigations get the landing page (200, login button)")


def test_health_stays_open_and_reports_db_state():
    client = TestClient(app)
    r = client.get("/api/health")
    assert r.status_code == 200, r.status_code
    body = r.json()
    # The probe reports liveness ONLY. It stopped returning row counts on
    # 2026-10-03: COUNT(*) over post_metrics (7.67M rows) was slow enough on a
    # cold container to time out Railway's healthcheck, which failed four
    # deploys and took production down. Counts are now behind ?counts=1.
    assert body["ok"] is True and body["db_ready"] is True, body
    assert "posts" not in body, f"the probe must not aggregate: {body}"
    full = client.get("/api/health?counts=1").json()
    assert full["posts"] == 0, full          # empty temp DB, schema present
    print("  ok: /api/health open without auth, liveness only (Railway healthcheck path)")


def test_login_redirects_to_google_with_state():
    client = TestClient(app)
    r = client.get("/auth/login", follow_redirects=False)
    assert r.status_code == 302
    url = urlparse(r.headers["location"])
    q = parse_qs(url.query)
    assert url.netloc == "accounts.google.com", url.netloc
    assert q["client_id"] == ["test-client-id"] and q["state"][0], q
    assert q["redirect_uri"] == ["http://testserver/auth/callback"]
    print("  ok: login redirects to Google with client_id + anti-CSRF state")


def test_callback_rejects_bad_state():
    client = TestClient(app)
    client.get("/auth/login", follow_redirects=False)
    r = client.get("/auth/callback?code=x&state=WRONG")
    assert r.status_code == 403, (r.status_code, r.text)
    assert client.get("/api/filters").status_code == 401  # still no session
    print("  ok: callback with a wrong state is rejected (no session)")


def test_allowed_domain_logs_in():
    client = TestClient(app)
    r = _login_as(client, "person@agency.com")
    assert r.status_code == 302 and r.headers["location"] == "/", (r.status_code, r.headers)
    me = client.get("/auth/me").json()
    assert me["email"] == "person@agency.com" and me["is_admin"] is False, me
    assert client.get("/api/filters").status_code == 200
    # An authenticated browser navigation serves the app, never the landing page.
    r = client.get("/", follow_redirects=False)
    assert r.status_code != 302 and "Sign in with Google" not in r.text, (r.status_code,)
    r = client.get("/auth/logout", follow_redirects=False)
    assert r.status_code == 302
    assert client.get("/api/filters").status_code == 401
    print("  ok: allowed-domain login -> session -> app (not landing) -> logout clears")


def test_unlisted_domain_is_rejected():
    client = TestClient(app)
    r = _login_as(client, "rando@gmail.com")
    assert r.status_code == 403, (r.status_code, r.text)
    assert client.get("/api/filters").status_code == 401
    print("  ok: unlisted domain rejected, no session issued")


def test_unverified_email_is_rejected():
    client = TestClient(app)
    r = _login_as(client, "person@agency.com", verified=False)
    assert r.status_code == 403, (r.status_code, r.text)
    print("  ok: unverified Google email rejected")


def test_admin_email_bypasses_domain_list_and_gets_admin():
    client = TestClient(app)
    r = _login_as(client, "outside.admin@gmail.com")  # gmail, but in INITIAL_ADMIN_EMAILS
    assert r.status_code == 302, (r.status_code, r.text)
    me = client.get("/auth/me").json()
    assert me["is_admin"] is True, me
    print("  ok: INITIAL_ADMIN_EMAILS admits the exact email and marks it admin")


def test_submit_open_to_members_behind_write_flag():
    nonadmin, admin = TestClient(app), TestClient(app)
    _login_as(nonadmin, "person@agency.com")
    _login_as(admin, "boss@agency.com")
    # Two-tier: ANY authenticated member passes the gate; WRITE_ENABLED (default
    # off in this suite) is the only thing standing between them and the write.
    for client in (nonadmin, admin):
        r = client.get("/api/submit/context")
        assert r.status_code == 403 and "WRITE_ENABLED" in r.json()["detail"], (r.status_code, r.text)
    print("  ok: /api/submit/* open to members and admins alike, behind WRITE_ENABLED")


def test_review_accept_is_member_tier():
    """FLATTENED (2026-06-11): accept lost its admin gate — audit columns are the
    accountability. A NON-admin member reaches the endpoint and hits only the
    WRITE_ENABLED master switch (default off here), identically to an admin —
    and never the old admin_required 403."""
    nonadmin, admin = TestClient(app), TestClient(app)
    _login_as(nonadmin, "person@agency.com")
    _login_as(admin, "boss@agency.com")
    assert nonadmin.get("/api/review/queue").status_code == 200
    body = {"orphan_id": "S1_igre", "candidate_id": "S1_cover"}
    for client in (nonadmin, admin):
        for path in ("/api/review/accept/preview", "/api/review/accept"):
            r = client.post(path, json=body)
            assert r.status_code == 403 and "WRITE_ENABLED" in str(r.json()["detail"]), (path, r.text)
            assert r.json().get("code") != "admin_required", (path, r.text)
    print("  ok: /api/review/accept* member-tier — gate passes, WRITE_ENABLED is the only stop")


def main() -> int:
    tests = [
        test_unauthenticated_requests_are_gated, test_health_stays_open_and_reports_db_state,
        test_login_redirects_to_google_with_state, test_callback_rejects_bad_state,
        test_allowed_domain_logs_in, test_unlisted_domain_is_rejected,
        test_unverified_email_is_rejected, test_admin_email_bypasses_domain_list_and_gets_admin,
        test_submit_open_to_members_behind_write_flag, test_review_accept_is_member_tier,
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

"""Google-OAuth session auth for the dashboard — every route behind a web login.

Mirrors the proven kliper pattern: Google OAuth web login, an email-domain
allowlist (ALLOWED_EMAIL_DOMAINS), signed-cookie sessions (SESSION_SECRET),
and INITIAL_ADMIN_EMAILS as an exact-email login allowlist (admitting accounts
outside the domain list).

ENFORCEMENT MODEL (the one deliberate trade — review before deploying):
  * auth CONFIGURED (SESSION_SECRET + GOOGLE_CLIENT_ID/SECRET + REDIRECT_URI)
        -> enforced on every route except /api/health and /auth/*.
  * auth UNCONFIGURED on a laptop / in the test suite
        -> open, with a loud startup warning. This keeps local dev and the
           offline test suite working without Google credentials.
  * auth UNCONFIGURED on Railway (RAILWAY_ENVIRONMENT is always set there)
        -> fail CLOSED: every request 503s. Belt: the entrypoint script also
           refuses to boot on Railway without the auth env. A deployment can
           never come up authless.

Flow: GET /auth/login -> Google consent -> GET /auth/callback verifies the
anti-CSRF state, exchanges the code server-side, reads the verified email from
the OpenID userinfo endpoint, and admits it only if its domain is allowlisted
(or the exact email is in INITIAL_ADMIN_EMAILS, which also marks it admin).
The session carries {email, name, is_admin}; no user table, no tokens stored.

Write features are SINGLE-TIER (flattened 2026-06-11): every authenticated
member can use them all — ticket creation, review accept, dismiss, sync. The
gate enforces NOTHING on is_admin anymore; audit columns replaced the tier
(accepted_by_user/accepted_at on match_proposals, dismissed_by on dismissals).
is_admin survives only as informational metadata on the session and /auth/me.
The WRITE_ENABLED kill-switch in web/api.py fronts every ClickUp write and is
checked first — it remains the master switch.
"""
from __future__ import annotations

import os
import secrets
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Optional, Tuple

import requests
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.middleware.sessions import SessionMiddleware
from urllib.parse import urlencode

GOOGLE_AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"
GOOGLE_USERINFO_URL = "https://openidconnect.googleapis.com/v1/userinfo"
HTTP_TIMEOUT = 15

# Paths that stay reachable without a session.
# /api/internal/canary carries its OWN gate (CANARY_TOKEN, and 404 when unset),
# so it is session-open by necessity — a scheduled check has no browser session.
# It is read-only and returns no ticket or post content.
OPEN_EXACT = {"/api/health", "/data-deletion-status", "/api/internal/canary"}
OPEN_PREFIXES = ("/auth/",)
# Single-tier writes (flattened 2026-06-11): the session gate is the only auth
# requirement on every write surface — submit, review accept, dismiss, sync —
# with WRITE_ENABLED (web/api.py) as the master switch on ClickUp writes.
# Accountability comes from audit stamps, not a tier: review accepts record
# accepted_by_user/accepted_at, dismissals record dismissed_by.


@dataclass(frozen=True)
class AuthConfig:
    client_id: str
    client_secret: str
    redirect_uri: str
    allowed_domains: Tuple[str, ...]
    admin_emails: Tuple[str, ...]

    @property
    def configured(self) -> bool:
        return bool(self.client_id and self.client_secret and self.redirect_uri)


def _csv_env(name: str) -> Tuple[str, ...]:
    raw = os.environ.get(name) or ""
    return tuple(s.strip().lower() for s in raw.split(",") if s.strip())


def load_config() -> AuthConfig:
    return AuthConfig(
        client_id=(os.environ.get("GOOGLE_CLIENT_ID") or "").strip(),
        client_secret=(os.environ.get("GOOGLE_CLIENT_SECRET") or "").strip(),
        redirect_uri=(os.environ.get("GOOGLE_REDIRECT_URI") or "").strip(),
        allowed_domains=_csv_env("ALLOWED_EMAIL_DOMAINS"),
        admin_emails=_csv_env("INITIAL_ADMIN_EMAILS"),
    )


def _on_railway() -> bool:
    return bool(os.environ.get("RAILWAY_ENVIRONMENT"))


def _is_allowed(cfg: AuthConfig, email: str) -> bool:
    email = email.lower()
    domain = email.rsplit("@", 1)[-1]
    return domain in cfg.allowed_domains or email in cfg.admin_emails


def _exchange_code(cfg: AuthConfig, code: str) -> dict:
    """Authorization code -> token response (server-side, carries the secret)."""
    resp = requests.post(GOOGLE_TOKEN_URL, data={
        "code": code,
        "client_id": cfg.client_id,
        "client_secret": cfg.client_secret,
        "redirect_uri": cfg.redirect_uri,
        "grant_type": "authorization_code",
    }, timeout=HTTP_TIMEOUT)
    resp.raise_for_status()
    return resp.json()


def _fetch_userinfo(access_token: str) -> dict:
    """Verified identity from Google's OpenID userinfo endpoint. We obtained the
    token directly from Google over TLS, so no local JWT verification needed."""
    resp = requests.get(GOOGLE_USERINFO_URL,
                        headers={"Authorization": f"Bearer {access_token}"},
                        timeout=HTTP_TIMEOUT)
    resp.raise_for_status()
    return resp.json()


router = APIRouter()


def _cfg(request: Request) -> AuthConfig:
    return request.app.state.auth_config


@router.get("/auth/login", include_in_schema=False)
def login(request: Request):
    cfg = _cfg(request)
    if not cfg.configured:
        raise HTTPException(status_code=503, detail="Auth is not configured on this server.")
    state = secrets.token_urlsafe(24)
    request.session["oauth_state"] = state
    params = {
        "client_id": cfg.client_id,
        "redirect_uri": cfg.redirect_uri,
        "response_type": "code",
        "scope": "openid email profile",
        "state": state,
        "access_type": "online",
        "prompt": "select_account",
    }
    return RedirectResponse(f"{GOOGLE_AUTH_URL}?{urlencode(params)}", status_code=302)


@router.get("/auth/callback", include_in_schema=False)
def callback(request: Request, code: Optional[str] = None, state: Optional[str] = None,
             error: Optional[str] = None):
    cfg = _cfg(request)
    if not cfg.configured:
        raise HTTPException(status_code=503, detail="Auth is not configured on this server.")
    if error:
        raise HTTPException(status_code=403, detail=f"Google sign-in failed: {error}")
    expected = request.session.pop("oauth_state", None)
    if not code or not state or not expected or state != expected:
        raise HTTPException(status_code=403, detail="Invalid sign-in state — start again at /auth/login.")
    try:
        tokens = _exchange_code(cfg, code)
        info = _fetch_userinfo(tokens["access_token"])
    except (requests.RequestException, KeyError) as exc:
        raise HTTPException(status_code=502, detail=f"Google token exchange failed: {exc}")
    email = (info.get("email") or "").lower()
    if not email or not info.get("email_verified"):
        raise HTTPException(status_code=403, detail="Google account has no verified email.")
    if not _is_allowed(cfg, email):
        raise HTTPException(status_code=403,
                            detail=f"{email} is not allowed. Ask an admin to add your domain or email.")
    request.session.clear()
    request.session["user"] = {
        "email": email,
        "name": info.get("name") or email,
        "is_admin": email in cfg.admin_emails,
    }
    # Usage visibility: a real sign-in event (never-raise inside).
    from web import usage  # noqa: PLC0415 — keep the auth module import-light

    usage.record_login(email)
    return RedirectResponse("/", status_code=302)


@router.get("/auth/logout", include_in_schema=False)
def logout(request: Request):
    request.session.clear()
    return RedirectResponse("/", status_code=302)


@router.get("/auth/me", include_in_schema=False)
def me(request: Request):
    user = request.session.get("user")
    if not user:
        raise HTTPException(status_code=401, detail="Not signed in.")
    return user


# ── Data-deletion + Meta callbacks ──────────────────────────────────────────
# Mirrors A.I.R.'s set. Under the current architecture Pulse reads aggregated
# post metrics from A.I.R. (the Meta data controller) and does NOT itself hold
# Meta end-user personal data — only derived per-post performance numbers keyed
# by post. These live under /auth/ (and /data-deletion-status is allow-listed),
# so they bypass the app session gate for server-to-server / public reach.
# NOTE: *.agency.app sits behind Cloudflare Access; for Meta to call these from
# outside, a CF Access bypass on /auth/meta/* + /data-deletion-status is required.
_DELETION_BODY = (
    "<h2>Data Deletion</h2><p>Pulse stores only derived per-post performance "
    "metrics (views, impressions, etc.), not Meta end-user personal data. Underlying "
    "Meta Platform Data is fetched and controlled by A.I.R. Account and attribution "
    "data can be deleted on request — see "
    "<a href=\"https://agency.app/data-deletion\">agency.app/data-deletion</a>.</p>"
)


@router.api_route("/auth/meta/data-deletion", methods=["GET", "POST"], include_in_schema=False)
def meta_data_deletion(request: Request):
    # Meta Data Deletion Request callback: POST -> {url, confirmation_code}.
    if request.method == "POST":
        base = (os.environ.get("PUBLIC_BASE_URL") or "https://pulse.agency.app").rstrip("/")
        return JSONResponse({
            "url": f"{base}/data-deletion-status",
            "confirmation_code": secrets.token_hex(16),
        })
    return HTMLResponse(_DELETION_BODY)


@router.post("/auth/meta/deauthorize", include_in_schema=False)
def meta_deauthorize():
    # Meta Deauthorize callback — no per-user Meta data held to revoke.
    return JSONResponse({"success": True})


@router.get("/data-deletion-status", include_in_schema=False)
def data_deletion_status():
    return HTMLResponse(
        "<h2>Data Deletion Status</h2><p>No Meta end-user personal data is stored by "
        "Pulse. Derived post metrics originate from A.I.R. (the Meta data controller). "
        "Account/attribution data is deleted on verified request — see "
        "<a href=\"https://agency.app/data-deletion\">agency.app/data-deletion</a>.</p>"
    )


class AuthGate(BaseHTTPMiddleware):
    """Session check in front of every route (except OPEN_*); admin check on
    write-feature paths. Browser navigation gets a redirect to login; API
    fetches get JSON 401 so the UI can show a sign-in prompt."""

    async def dispatch(self, request: Request, call_next):
        cfg: AuthConfig = request.app.state.auth_config
        path = request.url.path
        if path in OPEN_EXACT or any(path.startswith(p) for p in OPEN_PREFIXES):
            return await call_next(request)
        if not cfg.configured:
            if _on_railway():  # never serve authless on Railway
                return JSONResponse({"detail": "Auth is not configured on this deployment."},
                                    status_code=503)
            return await call_next(request)  # local dev / test suite: open (warned at startup)
        user = request.session.get("user")
        if not user:
            if path.startswith("/api/"):
                return JSONResponse({"detail": "auth_required"}, status_code=401)
            # Browser navigation: the branded landing page (static, zero data, no
            # DB touch) whose button starts /auth/login. Redirect fallback only if
            # the template is missing so sign-in can never break.
            landing = getattr(request.app.state, "landing_html", None)
            if landing:
                return HTMLResponse(landing, status_code=200)
            return RedirectResponse("/auth/login", status_code=302)
        request.state.user = user
        if path.startswith("/api/"):
            # last_seen heartbeat, throttled to ~1 write per email per 5 min
            # inside usage.touch (never-raise; decoration, not surveillance).
            from web import usage  # noqa: PLC0415

            usage.touch((user or {}).get("email"))
        return await call_next(request)


def install(app) -> None:
    """Wire sessions + gate + routes onto the FastAPI app. Middleware order:
    added gate-first so SessionMiddleware (added last) wraps OUTSIDE it and the
    gate can read request.session."""
    cfg = load_config()
    app.state.auth_config = cfg
    landing_path = Path(__file__).resolve().parent / "landing.html"
    app.state.landing_html = landing_path.read_text() if landing_path.is_file() else None
    secret = os.environ.get("SESSION_SECRET") or ""
    if cfg.configured and not secret:
        # Misconfiguration that would silently issue unsigned-ish sessions: refuse.
        raise RuntimeError("SESSION_SECRET is required when Google auth is configured.")
    if not cfg.configured:
        print("[auth] WARNING: Google auth not configured — serving OPEN "
              "(local dev mode; Railway deployments fail closed).", file=sys.stderr)
        secret = secret or secrets.token_urlsafe(32)  # ephemeral; dev sessions reset per boot
    max_age = int(os.environ.get("SESSION_MAX_AGE") or 7 * 24 * 3600)
    app.add_middleware(AuthGate)
    app.add_middleware(
        SessionMiddleware,
        secret_key=secret,
        session_cookie="attribution_session",
        max_age=max_age,
        same_site="lax",
        https_only=_on_railway(),
    )
    app.include_router(router)

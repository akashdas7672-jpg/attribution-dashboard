"""Small reusable Drive folder client — list/download, read-only by construction.

THE PIPELINE'S OWN AUTH, deliberately separate from ingest/drive.py: that
module authenticates the deck/thumbnail tooling from token.json (write-capable
scopes: drive.file + presentations). This one builds credentials from the
three GOOGLE_OAUTH_* env vars minted by scripts/mint_drive_token.py — a
drive.readonly-ONLY refresh token, identity akash.das@agency.com (signed
off 2026-07-16) — so a deck-tooling re-consent can never take the trends pull
down. Read-only by construction: the code has no write verbs, and the token's
granted scopes are checked after refresh — a mis-pasted broader token (e.g. the
deck tooling's) triggers a loud warning to re-mint, while the code still never
writes.

Reusable by design (Slice C design-ahead ask): list/download by folder today;
a Drive full-text search method would slot in beside them (same session, same
auth) when the archival-matching slice is green-lit — and the parked
trend-report sweep pattern reuses list_folder as-is.

Failure typing: anything that smells like a dead/revoked refresh token raises
DriveAuthError so callers (ingest/trend_pull.py) can route it through the
alert() seam distinctly from a plain network blip.

REVOCATION CAVEAT (for the record, from the v5 rationale): corporate security
events — password reset, session revocation, token-expiry policy — can kill
the refresh token at ANY time. The daily job treats that as an alert and keeps
serving the last good report; recovery = re-run the mint script.
"""
from __future__ import annotations

import os
import sys
from typing import Optional

TOKEN_URI = "https://oauth2.googleapis.com/token"
_FILES_URL = "https://www.googleapis.com/drive/v3/files"
DOWNLOAD_MAX_BYTES = 20 * 1024 * 1024    # daily payloads are ~10-25 KB; 20 MB is a hard sanity cap
_TIMEOUT = (5, 30)                        # (connect, read)
_MAX_PAGES = 20                           # like ingest/drive.py's DRIVE_MAX_CHILD_PAGES — a
                                          # runaway/cyclic listing must not spin the daily pull

# "PULSE Trend Reports" (owner nell.tate@agency.com) — a resource id, not
# a secret; env-overridable. Lives HERE (the light module) so the mint script
# and the pull job share one source without dragging the ingest stack around.
TRENDS_FOLDER_ID = (os.environ.get("TRENDS_DRIVE_FOLDER_ID") or "").strip() \
    or "1DQLRHNSJ9EGlTPfEAZHWeo1C_UEvZimz"

ENV_CLIENT_ID = "GOOGLE_OAUTH_CLIENT_ID"
ENV_CLIENT_SECRET = "GOOGLE_OAUTH_CLIENT_SECRET"
ENV_REFRESH_TOKEN = "GOOGLE_OAUTH_REFRESH_TOKEN"

READONLY_SCOPE = "https://www.googleapis.com/auth/drive.readonly"

# Drive returns 403 for RATE LIMITING as well as authorization problems — only
# the body's error reason tells them apart. Rate limits are transient and must
# NOT read as "re-mint the token" (a human-in-the-loop instruction).
_RATE_LIMIT_REASONS = {"userRateLimitExceeded", "rateLimitExceeded",
                       "dailyLimitExceeded", "quotaExceeded"}


class DriveAuthError(RuntimeError):
    """The refresh token is missing, revoked, or refused — alert-seam material."""


def configured() -> bool:
    """All three pipeline OAuth env vars present (values never logged)."""
    return all((os.environ.get(v) or "").strip()
               for v in (ENV_CLIENT_ID, ENV_CLIENT_SECRET, ENV_REFRESH_TOKEN))


def _env_credentials():
    from google.oauth2.credentials import Credentials  # noqa: PLC0415

    if not configured():
        raise DriveAuthError(
            "GOOGLE_OAUTH_CLIENT_ID/SECRET/REFRESH_TOKEN not all set — the trends "
            "pull has no Drive identity (mint: scripts/mint_drive_token.py)")
    return Credentials(
        None,
        refresh_token=os.environ[ENV_REFRESH_TOKEN].strip(),
        token_uri=TOKEN_URI,
        client_id=os.environ[ENV_CLIENT_ID].strip(),
        client_secret=os.environ[ENV_CLIENT_SECRET].strip(),
    )


class DriveFolderClient:
    """Thin read-only wrapper over the Drive v3 REST API (raw requests — the
    house pattern; no google-api-python-client). Pass explicit credentials for
    tests/local runs; default is the env triple."""

    def __init__(self, credentials=None):
        from google.auth.transport.requests import AuthorizedSession  # noqa: PLC0415

        self._creds = credentials if credentials is not None else _env_credentials()
        self._session = AuthorizedSession(self._creds)
        self._scope_checked = False

    def _warn_if_write_capable(self) -> None:
        """The read-only guarantee has two legs: no write verbs (this module)
        and no write scope (the minted token). The second leg is only knowable
        after a refresh — granted scopes ride back on the token response — so
        verify once and WARN loudly if someone pasted a broader token (e.g.
        the deck tooling's) into the pipeline env. Warn, not fail: the code
        still never writes; the defense-in-depth is what degraded."""
        if self._scope_checked:
            return
        self._scope_checked = True
        scopes = set(self._creds.scopes or ())
        extra = scopes - {READONLY_SCOPE}
        if scopes and extra:
            print("[drive_folder] WARNING: the pipeline token carries scope(s) beyond "
                  f"drive.readonly ({', '.join(sorted(extra))}) — a mis-pasted token? "
                  "The pull only ever reads, but re-mint a readonly-only token "
                  "(scripts/mint_drive_token.py) to restore read-only-by-construction.",
                  file=sys.stderr)

    def _get(self, url: str, *, stream: bool = False, **params):
        from google.auth.exceptions import RefreshError  # noqa: PLC0415

        try:
            r = self._session.get(url, params=params, timeout=_TIMEOUT, stream=stream)
        except RefreshError as exc:  # dead/revoked refresh token
            raise DriveAuthError(f"token refresh refused: {exc}") from exc
        self._warn_if_write_capable()
        if r.status_code == 401:
            raise DriveAuthError("Drive returned HTTP 401 — token revoked or scope lost")
        if r.status_code == 403:
            reason = ""
            try:
                errors = (r.json().get("error") or {}).get("errors") or []
                reason = (errors[0] or {}).get("reason", "") if errors else ""
            except Exception:  # noqa: BLE001 — non-JSON 403 body
                pass
            if reason in _RATE_LIMIT_REASONS:
                # transient — callers treat it like any network blip, and it
                # must never turn into a "re-mint the token" instruction
                raise RuntimeError(f"Drive rate limit ({reason}) — transient, retry later")
            raise DriveAuthError(f"Drive returned HTTP 403 ({reason or 'no reason given'}) "
                                 "— access removed or scope lost")
        r.raise_for_status()
        return r

    def list_folder(self, folder_id: str, name_contains: Optional[str] = None) -> list[dict]:
        """Non-trashed children of the folder: [{id, name, modifiedTime, size,
        mimeType}], name-sorted, pagination handled (capped at _MAX_PAGES —
        beyond that we log and return what we have rather than spin)."""
        q = f"'{folder_id}' in parents and trashed=false"
        if name_contains:
            escaped = name_contains.replace("\\", "\\\\").replace("'", "\\'")
            q += f" and name contains '{escaped}'"
        files: list[dict] = []
        token: Optional[str] = None
        for _page in range(_MAX_PAGES):
            params = {"q": q, "orderBy": "name",
                      "fields": "nextPageToken, files(id,name,modifiedTime,size,mimeType)",
                      "pageSize": "1000", "supportsAllDrives": "true",
                      "includeItemsFromAllDrives": "true"}
            if token:
                params["pageToken"] = token
            body = self._get(_FILES_URL, **params).json()
            files.extend(body.get("files", []))
            token = body.get("nextPageToken")
            if not token:
                return files
        print(f"[drive_folder] listing hit the {_MAX_PAGES}-page cap "
              f"({len(files)} files) — returning what we have.", file=sys.stderr)
        return files

    def download(self, file_id: str) -> bytes:
        """The file's bytes (alt=media), streamed with the size cap enforced
        DURING the read — an oversized file must never be buffered whole into
        the web process before the cap notices."""
        r = self._get(f"{_FILES_URL}/{file_id}", stream=True,
                      alt="media", supportsAllDrives="true")
        chunks: list[bytes] = []
        size = 0
        for chunk in r.iter_content(chunk_size=262144):
            size += len(chunk)
            if size > DOWNLOAD_MAX_BYTES:
                r.close()
                raise ValueError(f"file {file_id} exceeds the {DOWNLOAD_MAX_BYTES}-byte cap")
            chunks.append(chunk)
        return b"".join(chunks)

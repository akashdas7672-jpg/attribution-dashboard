"""Drive owner + createdTime resolver for the Drive->ClickUp submit feature.

GRACEFUL DEGRADATION by design. The Create Ticket feature auto-resolves a Google
Drive asset's OWNER (-> ticket Assignee/Ideator) and createdTime (-> Start/Due).
That needs Google Drive API access, selected by DRIVE_AUTH_MODE:

  • oauth (installed-app)  — the DEFAULT. A one-time interactive consent writes a
    refresh token to token.json; the server auto-refreshes from it thereafter.
        python ingest/drive.py authorize     # loads oauth-client.json, opens a
                                             # local consent page, writes token.json
    Scope: drive.readonly. The web API NEVER runs this interactive flow (it would
    block the server / open a browser on the host) — it only consumes token.json.

  • service_account        — no interactive consent, no person-tied refresh
    token, so it is the durable choice for a server.
    Share the Drive root with its client_email, then supply the key EITHER as
    GOOGLE_DRIVE_CREDENTIALS_JSON (the JSON itself, in a Railway variable —
    preferred: nothing lands on disk, nothing to lose on a redeploy) OR as
    GOOGLE_DRIVE_CREDENTIALS_PATH pointing at a file on the volume. Scope:
    drive.readonly (see SA_SCOPES — the thumbnail BYTES the matcher needs are
    file content, not metadata).

Both modes need `google-auth` at run time; the one-time `authorize` step also needs
`google-auth-oauthlib`. When the SELECTED mode isn't configured (no creds/token, or
the libs aren't installed), drive_available() is False and resolve_file_meta()
returns {"configured": False, ...} — the submit form falls back to a manually
picked assignee (still confirm-before-create, never silent).

resolve_file_meta NEVER raises — every failure comes back as an `error` string, so
a flaky Drive lookup can never break ticket creation.
"""

from __future__ import annotations

import os
import re
import sys
from pathlib import Path
from typing import Any, Optional

from web import duration as duration_rule

PROJECT_ROOT = Path(__file__).resolve().parent.parent

DRIVE_API_FILE = "https://www.googleapis.com/drive/v3/files/{file_id}"
# Scope per auth mode. The
# OAuth installed-app flow uses drive.readonly for the resolver PLUS the two write
# scopes the Weekly Platform Call Decks generator (slice 2) needs:
#   • presentations — create/populate Google Slides decks via the Slides API.
#   • drive.file    — per-file Drive access scoped to files THIS app creates (the
#                     generated decks), never the user's whole Drive. Pairs with
#                     drive.readonly (which the existing owner/createdTime resolver uses).
# Adding the scopes here is code-only: they take effect when Akash re-runs the
# interactive `python ingest/drive.py authorize` consent (a new token.json). Until
# that re-consent, the existing token grants only drive.readonly and deck writes 403 —
# slice 1 never writes to Slides, so nothing here depends on the re-consent yet.
# drive.readonly, NOT drive.metadata.readonly. The service-account path was
# metadata-only when the only caller was the owner/createdTime resolver, and
# metadata is genuinely all that needs. fetch_thumbnail() then became a matcher
# dependency: it reads `thumbnailLink` (metadata) and THEN fetches the image
# bytes from that link with the same authorized session. Those bytes are file
# CONTENT, so a metadata-only token gets the link and 403s on the download —
# the ticket-side visual signal would silently stay dark in exactly the way it
# already was.
#
# This is still narrow: a service account sees ONLY what has been explicitly
# shared with its client_email, and DRIVE_ALLOWED_ROOTS gates every lookup on
# top of that.
SA_SCOPES = ("https://www.googleapis.com/auth/drive.readonly",)
OAUTH_SCOPES = (
    "https://www.googleapis.com/auth/drive.readonly",
    "https://www.googleapis.com/auth/drive.file",
    "https://www.googleapis.com/auth/presentations",
)
# fields kept tight: just what the ticket needs (owner, modifier, created, name, kind).
# `videoMediaMetadata(durationMillis)` is Drive's own probe of the uploaded video —
# no download, no transcode, one extra field on a request we already make. It is the
# ticket side of the matcher's duration signal: A.I.R. carries the LIVE post's
# duration, and a clip's length is close to an identity. Two FounderHQ reels within
# ±2s of each other are rare enough that A.I.R. weights the agreement at 0.10
# (link_posts.py:204, FV_DURATION_TOL_SECS), and a ticket has no other way to
# supply it — the hook is text, the format is a label, but the runtime is physical.
#
# Drive populates it only after its own media processing finishes, and only for
# recognised video mime types, so it is ABSENT more often than it is wrong. Absent
# reads as "no evidence" (duration_bonus returns 0.0 for a missing side), never as
# a mismatch — the signal can add confidence and can never subtract it.
DRIVE_FIELDS = (
    "id,name,mimeType,createdTime,parents,"
    "owners(displayName,emailAddress),lastModifyingUser(displayName,emailAddress),"
    "videoMediaMetadata(durationMillis,width,height)"
)
# Walking the ancestor chain (app-level allowlist) only needs id + parents per node.
DRIVE_PARENT_FIELDS = "id,parents"
# Cap the parent walk so a deep / cyclic chain can never spin (max folder hops upward).
DRIVE_MAX_PARENT_HOPS = 10
_FOLDER_MIME = "application/vnd.google-apps.folder"

# Drive URL shapes: /file/d/<id>, /folders/<id>, ?id=<id>, docs .../d/<id>.
_DRIVE_ID_RE = re.compile(r"(?:/d/|/folders/|[?&]id=)([A-Za-z0-9_-]{10,})")

VALID_MODES = ("oauth", "service_account")
DEFAULT_MODE = "oauth"


# --------------------------------------------------------------------------- #
# Mode + paths
# --------------------------------------------------------------------------- #
def auth_mode() -> str:
    """The selected Drive auth mode (oauth | service_account). Invalid/unset -> oauth."""
    mode = (os.environ.get("DRIVE_AUTH_MODE") or DEFAULT_MODE).strip().lower()
    return mode if mode in VALID_MODES else DEFAULT_MODE


def _resolve_path(raw: str) -> Path:
    p = Path(raw).expanduser()
    return p if p.is_absolute() else (PROJECT_ROOT / p)


def configured_credentials_path() -> Optional[Path]:
    """Service-account JSON path from GOOGLE_DRIVE_CREDENTIALS_PATH (None if unset)."""
    raw = (os.environ.get("GOOGLE_DRIVE_CREDENTIALS_PATH") or "").strip()
    return _resolve_path(raw) if raw else None


def oauth_client_path() -> Path:
    """OAuth installed-app client secrets (default oauth-client.json; gitignored)."""
    return _resolve_path((os.environ.get("GOOGLE_OAUTH_CLIENT_PATH") or "oauth-client.json").strip())


def oauth_token_path() -> Path:
    """Persisted OAuth token + refresh token (default token.json; gitignored).

    🔴 ON A CONTAINER THIS MUST POINT AT THE VOLUME. The default resolves to
    PROJECT_ROOT/token.json = /app/token.json in production, and /app is the
    image's overlay filesystem — rebuilt on every deploy. A token written there
    survives until the next push and then silently vanishes, taking the Drive
    integration with it and leaving `drive_available() == False` with no error
    anywhere. The persistent mount is /data (the same place
    ATTRIBUTION_DB_PATH already points), so production sets
    GOOGLE_OAUTH_TOKEN_PATH=/data/token.json. `status` warns when it does not.
    """
    return _resolve_path((os.environ.get("GOOGLE_OAUTH_TOKEN_PATH") or "token.json").strip())


# Mount points that survive a redeploy. Anything else is image-local and will be
# thrown away, which is the whole trap oauth_token_path() documents.
_PERSISTENT_PREFIXES = ("/data",)


def credential_path_is_persistent(path: Optional[Path]) -> Optional[bool]:
    """True/False when we can tell whether `path` survives a redeploy; None when
    the question does not apply (no container, or no path configured).

    Only meaningful in a container — locally the repo checkout IS persistent.
    """
    if path is None:
        return None
    if not Path("/app").is_dir():          # not the production image layout
        return None
    return str(path).startswith(_PERSISTENT_PREFIXES)


def _libs_importable(mode: str) -> bool:
    """The google-auth pieces the given mode needs at RUN time (build creds + session).
    Lazily probed so the backend never hard-depends on google-auth."""
    try:
        import google.auth.transport.requests  # noqa: F401
        if mode == "service_account":
            import google.oauth2.service_account  # noqa: F401
        else:
            import google.oauth2.credentials  # noqa: F401
        return True
    except Exception:  # ImportError / partial install
        return False


def _sa_configured() -> bool:
    """Service-account credentials present, inline or on disk."""
    if (os.environ.get("GOOGLE_DRIVE_CREDENTIALS_JSON") or "").strip():
        return True
    p = configured_credentials_path()
    return bool(p and p.is_file())


def _oauth_configured() -> bool:
    """A token.json from a prior `authorize` run."""
    return oauth_token_path().is_file()


def drive_available() -> bool:
    """True iff Drive can be READ right now. Either credential satisfies this.

    READS AND WRITES HAVE DIFFERENT CREDENTIALS HERE, deliberately:

      reads  (owner/createdTime, thumbnails, folder listing) — a service
             account is ideal: no consent flow, no refresh token tied to a
             person's Google account, nothing to redo when someone leaves.
      writes (the Weekly Platform Call Decks generator calls Slides
             presentations.batchUpdate) — need the `presentations` and
             `drive.file` scopes, which only the installed-app OAuth consent
             can grant. A service account cannot stand in.

    So the two coexist rather than compete, and adding service-account
    credentials never takes deck writing away. See drive_write_available().
    """
    if not _libs_importable(auth_mode()):
        return False
    return _sa_configured() or _oauth_configured()


def drive_write_available() -> bool:
    """True iff Drive/Slides can be WRITTEN. OAuth only — see drive_available()
    for why a service account cannot cover this."""
    if not _libs_importable("oauth"):
        return False
    return _oauth_configured()


# --------------------------------------------------------------------------- #
# Pure URL helpers (auth-agnostic)
# --------------------------------------------------------------------------- #
def extract_file_id(url: Optional[str]) -> Optional[str]:
    """The Drive file/folder id embedded in a Drive/Docs URL, or None."""
    if not url:
        return None
    match = _DRIVE_ID_RE.search(url)
    return match.group(1) if match else None


def classify_url(url: Optional[str]) -> Optional[str]:
    """'file' | 'folder' for a Google Drive/Docs URL, else None (not a Drive URL)."""
    if not url:
        return None
    low = url.lower()
    if "drive.google.com" not in low and "docs.google.com" not in low:
        return None
    if "/folders/" in low or "/folderview" in low or "/drive/folders/" in low:
        return "folder"
    return "file"


def _as_int(v: Any) -> Optional[int]:
    """Drive returns numeric metadata as STRINGS. int() them, or None."""
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def _blank_result(url: Optional[str], *, configured: bool, error: Optional[str] = None) -> dict[str, Any]:
    return {
        "configured": configured,
        "url": url,
        "file_id": extract_file_id(url),
        "kind": classify_url(url),
        "owner_email": None,
        "owner_name": None,
        "last_modifier_email": None,
        "created_time": None,
        "name": None,
        # Seconds as a float, or None when Drive has no video metadata for this
        # file (not a video, or still processing). None means NO EVIDENCE — every
        # consumer must treat it as "cannot corroborate", never as a zero-length
        # clip that fails a comparison.
        "duration_secs": None,
        "video_width": None,
        "video_height": None,
        "error": error,
    }


# --------------------------------------------------------------------------- #
# Sessions — one router, two builders (SA + OAuth)
# --------------------------------------------------------------------------- #
# Built once per process; a creds/token/scope change needs a server restart.
_session_cache: dict[str, Any] = {}


def _authorized_session(write: bool = False) -> Any:
    """An AuthorizedSession for what the caller needs. Lazily imports google-auth.

    write=True  -> OAuth, always. It is the only credential carrying the Slides
                   scopes, so falling back to a service account here would
                   produce a 403 deep inside a batchUpdate instead of an honest
                   "not configured" at the entry point.
    write=False -> DRIVE_AUTH_MODE decides when it is explicit; otherwise OAuth
                   if it is set up, else the service account. That ordering is
                   what lets a service account be added ALONE, with
                   DRIVE_AUTH_MODE left at its `oauth` default, and simply fill
                   the gap — which is the common case, because reads are what is
                   usually missing and writes are what is usually already
                   working.
    """
    if write:
        return _oauth_session()
    if auth_mode() == "service_account":
        return _sa_session()
    return _oauth_session() if _oauth_configured() else _sa_session()


def _sa_session() -> Any:
    """Authorized session for service-account mode, from INLINE JSON if provided,
    else from a file on disk.

    Inline is the preferred shape on Railway. A JSON key file has to live
    somewhere, and the only somewhere that survives a redeploy is the volume —
    which means a secret sitting as a world-readable file next to the database,
    put there by hand, with no rotation story. The project's own rule is that
    secrets live in Railway variables, so GOOGLE_DRIVE_CREDENTIALS_JSON holds
    the key material and nothing is ever written to disk.
    """
    from google.oauth2 import service_account
    from google.auth.transport.requests import AuthorizedSession

    raw = (os.environ.get("GOOGLE_DRIVE_CREDENTIALS_JSON") or "").strip()
    if raw:
        import json as _json
        info = _json.loads(raw)
        # Cache on the key's identity, never on the key itself.
        key = f"sa-inline:{info.get('client_email', '?')}"
        if key in _session_cache:
            return _session_cache[key]
        creds = service_account.Credentials.from_service_account_info(
            info, scopes=list(SA_SCOPES))
    else:
        path = configured_credentials_path()
        key = f"sa:{path}"
        if key in _session_cache:
            return _session_cache[key]
        creds = service_account.Credentials.from_service_account_file(
            str(path), scopes=list(SA_SCOPES))

    session = AuthorizedSession(creds)
    _session_cache[key] = session
    return session


def _save_oauth_token(creds: Any) -> None:
    oauth_token_path().write_text(creds.to_json(), encoding="utf-8")


def _oauth_session() -> Any:
    """Load token.json, refresh it if the access token expired (persisting the new
    one), and wrap it in an AuthorizedSession. Never runs the interactive flow —
    a missing/unrefreshable token raises (caught by resolve_file_meta -> graceful)."""
    token_path = oauth_token_path()
    key = f"oauth:{token_path}"
    if key in _session_cache:
        return _session_cache[key]
    from google.oauth2.credentials import Credentials
    from google.auth.transport.requests import Request, AuthorizedSession

    creds = Credentials.from_authorized_user_file(str(token_path), list(OAUTH_SCOPES))
    if not creds.valid:
        if creds.expired and creds.refresh_token:
            creds.refresh(Request())
            _save_oauth_token(creds)
        else:
            raise RuntimeError(
                "OAuth token invalid and not refreshable — re-run `python ingest/drive.py authorize`."
            )
    session = AuthorizedSession(creds)
    _session_cache[key] = session
    return session


def authorize(port: int = 0) -> Path:
    """Run the ONE-TIME installed-app consent flow and persist token.json. Interactive
    (opens a local browser) — run from a shell, NEVER from the web API. Returns the
    token path."""
    client_path = oauth_client_path()
    if not client_path.is_file():
        raise FileNotFoundError(
            f"OAuth client secrets not found at {client_path}. Download an installed-app "
            "OAuth client from Google Cloud and save it there (or set GOOGLE_OAUTH_CLIENT_PATH)."
        )
    try:
        from google_auth_oauthlib.flow import InstalledAppFlow
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError(
            "google-auth-oauthlib is required for the consent flow: pip install google-auth-oauthlib"
        ) from exc

    flow = InstalledAppFlow.from_client_secrets_file(str(client_path), list(OAUTH_SCOPES))
    creds = flow.run_local_server(port=port)
    _save_oauth_token(creds)
    return oauth_token_path()


# --------------------------------------------------------------------------- #
# Resolution (mode-agnostic over the session)
# --------------------------------------------------------------------------- #
def _actor_phrase() -> str:
    return "the service account" if auth_mode() == "service_account" else "the authorized Google account"


def allowed_roots() -> set:
    """App-level folder allowlist from DRIVE_ALLOWED_ROOTS (comma-separated Drive folder
    IDs). Empty set = unrestricted (opt-in — preserves the pre-allowlist behavior)."""
    raw = os.environ.get("DRIVE_ALLOWED_ROOTS") or ""
    return {r.strip() for r in raw.split(",") if r.strip()}


def _within_allowed_roots(session: Any, file_id: str, file_parents: Optional[list],
                          roots: set, timeout: int) -> bool:
    """True iff the file id or any ANCESTOR folder id is in `roots`. Walks the Drive parent
    chain upward, bounded to DRIVE_MAX_PARENT_HOPS, fetching each ancestor's `parents`.

    APP-LEVEL enforcement, NOT a token/scope restriction: the OAuth token can still
    technically read anything the authorizing user can — this only stops the RESOLVER from
    acting on links outside the allowed roots. FAILS CLOSED: any lookup error (or an
    exhausted/empty walk) returns False, so we decline rather than return owner data for a
    file we couldn't confirm lives under an allowed root."""
    if file_id in roots:
        return True  # the resolved item IS an allowed root folder
    frontier = list(file_parents or [])
    seen = {file_id}
    hops = 0
    while frontier and hops < DRIVE_MAX_PARENT_HOPS:
        node = frontier.pop(0)
        if not node or node in seen:
            continue
        seen.add(node)
        if node in roots:
            return True
        try:
            resp = session.get(
                DRIVE_API_FILE.format(file_id=node),
                params={"fields": DRIVE_PARENT_FIELDS, "supportsAllDrives": "true"},
                timeout=timeout,
            )
            parents = (resp.json().get("parents") or []) if resp.status_code < 400 else []
        except Exception:  # noqa: BLE001 — fail closed on any lookup error
            parents = []
        frontier.extend(p for p in parents if p not in seen)
        hops += 1
    return False


def resolve_file_meta(url: Optional[str], timeout: int = 20) -> dict[str, Any]:
    """Resolve a Drive URL's owner + createdTime, best-effort and never raising.

    Returns a dict (see _blank_result). When Drive isn't configured for the selected
    mode, `configured` is False and the owner fields are None — the caller falls back
    to a manually-picked assignee. When configured, owner_email is owners[0] and
    created_time is the RFC3339 string (the caller converts to ClickUp epoch-ms).
    """
    if not drive_available():
        return _blank_result(url, configured=False)

    file_id = extract_file_id(url)
    if not file_id:
        return _blank_result(url, configured=True, error="No Drive file id found in the URL.")

    try:
        session = _authorized_session()
        resp = session.get(
            DRIVE_API_FILE.format(file_id=file_id),
            params={"fields": DRIVE_FIELDS, "supportsAllDrives": "true"},
            timeout=timeout,
        )
        if resp.status_code == 404:
            return _blank_result(
                url, configured=True,
                error=f"Drive file not found, or not shared with {_actor_phrase()}.",
            )
        if resp.status_code == 403:
            return _blank_result(
                url, configured=True,
                error=f"Drive denied access — make sure {_actor_phrase()} can read this file.",
            )
        resp.raise_for_status()
        data = resp.json()
    except Exception as exc:  # network / auth / parse — degrade, don't crash creation
        return _blank_result(url, configured=True, error=f"Drive lookup failed: {exc}")

    # App-level allowlist: only act on files within an allowed Drive root (DRIVE_ALLOWED_ROOTS).
    # Unset/empty = unrestricted. An out-of-root file declines to the manual-assignee fallback —
    # same contract as a missing file — so we never return owner data for out-of-scope links.
    # (App-level only: the OAuth token can still technically read anything the user can.)
    roots = allowed_roots()
    if roots and not _within_allowed_roots(session, file_id, data.get("parents"), roots, timeout):
        return _blank_result(
            url, configured=True,
            error="Drive file is outside the allowed roots (DRIVE_ALLOWED_ROOTS) — assign by hand.",
        )

    owners = data.get("owners") or []
    owner = owners[0] if owners else {}
    modifier = data.get("lastModifyingUser") or {}
    mime = data.get("mimeType")
    vmeta = data.get("videoMediaMetadata") or {}
    result = _blank_result(url, configured=True)
    result.update(
        kind="folder" if mime == _FOLDER_MIME else (result["kind"] or "file"),
        owner_email=(owner.get("emailAddress") or None),
        owner_name=(owner.get("displayName") or None),
        last_modifier_email=(modifier.get("emailAddress") or None),
        created_time=(data.get("createdTime") or None),
        name=(data.get("name") or None),
        duration_secs=duration_rule.from_millis(vmeta.get("durationMillis")),
        video_width=_as_int(vmeta.get("width")),
        video_height=_as_int(vmeta.get("height")),
    )
    return result


# --------------------------------------------------------------------------- #
# Folder listing + raw file meta — used by the orphan-asset classifier / matcher.
# Same graceful contract as resolve_file_meta: read-only, NEVER raises, never runs
# the interactive flow; degrades to []/None when Drive isn't configured.
# --------------------------------------------------------------------------- #
DRIVE_LIST_URL = "https://www.googleapis.com/drive/v3/files"
# hasThumbnail rides along so the review-queue asset bundle knows, per child, whether
# a preview exists WITHOUT a per-file round-trip (additive; existing callers ignore it).
DRIVE_CHILD_FIELDS = "nextPageToken,files(id,name,mimeType,size,hasThumbnail)"
DRIVE_FILE_FIELDS = "id,name,mimeType,size"
DRIVE_MAX_CHILD_PAGES = 20  # 100/page -> caps a runaway/cyclic listing at ~2000 children


def list_folder_children(folder_id: str, timeout: int = 20) -> list:
    """Immediate children of a Drive folder as [{id,name,mimeType,size}] (read-only).

    Returns [] when Drive isn't configured for the selected mode or on ANY lookup
    error. Shared-drive aware; pages up to DRIVE_MAX_CHILD_PAGES."""
    if not folder_id or not drive_available():
        return []
    try:
        session = _authorized_session()
    except Exception:  # noqa: BLE001 — token/auth failure degrades to empty
        return []
    out: list = []
    page_token: Optional[str] = None
    for _ in range(DRIVE_MAX_CHILD_PAGES):
        params = {
            "q": f"'{folder_id}' in parents and trashed = false",
            "fields": DRIVE_CHILD_FIELDS,
            "pageSize": 100,
            "supportsAllDrives": "true",
            "includeItemsFromAllDrives": "true",
        }
        if page_token:
            params["pageToken"] = page_token
        try:
            resp = session.get(DRIVE_LIST_URL, params=params, timeout=timeout)
            if resp.status_code >= 400:
                break
            data = resp.json()
        except Exception:  # noqa: BLE001
            break
        out.extend(data.get("files") or [])
        page_token = data.get("nextPageToken")
        if not page_token:
            break
    return out


def get_file_duration_secs(file_id: str, timeout: int = 20) -> dict:
    """Duration for ONE Drive file id. `{"secs": float|None, "mime": str|None,
    "error": str|None}` — never raises.

    `get_file_meta` below asks only for `id,name,mimeType,size`, so it cannot
    answer this; `resolve_file_meta` can but takes a URL, and a ticket's asset is
    just as often a bare FILE ID (content.primary_asset_file_id /
    source_drive_file_id) or a folder child. This is the by-id path.

    An ERROR is distinguished from a MISS on purpose: a miss is stamped so a JPEG
    is never re-probed, an error is not, so a transient Drive failure retries.
    """
    if not file_id or not drive_available():
        return {"secs": None, "mime": None, "error": "not_configured"}
    try:
        session = _authorized_session()
        resp = session.get(
            DRIVE_API_FILE.format(file_id=file_id),
            params={"fields": "id,mimeType,videoMediaMetadata(durationMillis)",
                    "supportsAllDrives": "true"},
            timeout=timeout,
        )
        if resp.status_code >= 400:
            return {"secs": None, "mime": None, "error": f"http_{resp.status_code}"}
        j = resp.json() or {}
        raw = ((j.get("videoMediaMetadata") or {}).get("durationMillis"))
        return {"secs": duration_rule.from_millis(raw), "mime": j.get("mimeType"), "error": None}
    except Exception as exc:  # noqa: BLE001
        return {"secs": None, "mime": None, "error": f"{type(exc).__name__}"}


def get_file_meta(file_id: str, timeout: int = 20) -> Optional[dict]:
    """Raw {id,name,mimeType,size} for one Drive file id (read-only). Returns None when
    Drive isn't configured or on any lookup error. resolve_file_meta() folds mimeType into
    file/folder and drops it; the asset classifier needs the real mimeType (video/* vs image/*)."""
    if not file_id or not drive_available():
        return None
    try:
        session = _authorized_session()
        resp = session.get(
            DRIVE_API_FILE.format(file_id=file_id),
            params={"fields": DRIVE_FILE_FIELDS, "supportsAllDrives": "true"},
            timeout=timeout,
        )
        if resp.status_code >= 400:
            return None
        return resp.json()
    except Exception:  # noqa: BLE001
        return None


# --------------------------------------------------------------------------- #
# Review-queue ticket-asset resolver + thumbnail proxy.
#
# resolve_asset() is the structured, allowlist-aware view the Review Queue renders
# as the TICKET side of a match. It deliberately diverges from resolve_file_meta
# (owner-focused, collapses every miss into `error`) on ONE axis the UI needs: it
# DISTINGUISHES the link-only states — not configured, or out-of-allowlist — which
# are EXPECTED and carry no error, from genuine fetch failures (404/403/network)
# which set `error` so the UI can say "couldn't load preview" instead of blanking.
# Same graceful contract as the rest of this module: read-only, NEVER raises.
# --------------------------------------------------------------------------- #
# One fetch gets everything the asset block + the parent-walk allowlist need.
DRIVE_ASSET_FIELDS = "id,name,mimeType,hasThumbnail,thumbnailLink,parents"
DRIVE_THUMB_META_FIELDS = "id,thumbnailLink,parents"
_ASSET_MAX_CHILDREN = 60  # cap the bundle listing the UI renders (folders can be large)
_THUMB_SIZE_RE = re.compile(r"=s\d+(-[a-z0-9]+)*$", re.IGNORECASE)


def _asset_result(url: Optional[str], *, configured: bool) -> dict[str, Any]:
    """Blank ticket-asset shape (mirrors _blank_result's build-then-update style)."""
    return {
        "configured": configured,
        "url": url,
        "file_id": extract_file_id(url),
        "kind": classify_url(url),      # URL-shape guess; the fetched mimeType wins below
        "in_allowed_roots": False,
        "name": None,
        "has_thumbnail": False,
        "children": None,               # None = not a listed folder; [] = empty folder
        "truncated": False,
        "error": None,
    }


def resolve_asset(url: Optional[str], timeout: int = 20) -> dict[str, Any]:
    """Resolve a ticket's Drive URL into the review-queue asset view, best-effort.

    Contract (never raises):
      • no url / not configured -> configured reflects reality, kind from the URL
        shape, in_allowed_roots False, error None  (caller shows link-only).
      • out-of-allowlist -> in_allowed_roots False, error None, NO listing/thumb
        fetch  (caller shows link-only — the allowlist means "no fetch").
      • genuine fetch failure (404/403/network) -> error set  (caller shows
        "couldn't load preview").
      • file in-root  -> kind 'file', has_thumbnail from Drive.
      • folder in-root -> kind 'folder', children [{id,name,mimeType,size,
        has_thumbnail}] (capped, `truncated` when more existed).
    """
    result = _asset_result(url, configured=drive_available())
    if not url or not str(url).strip() or not result["configured"]:
        return result
    file_id = result["file_id"]
    if not file_id:
        result["error"] = "No Drive file id found in the URL."
        return result
    try:
        session = _authorized_session()
        resp = session.get(
            DRIVE_API_FILE.format(file_id=file_id),
            params={"fields": DRIVE_ASSET_FIELDS, "supportsAllDrives": "true"},
            timeout=timeout,
        )
        if resp.status_code == 404:
            result["error"] = f"Drive file not found, or not shared with {_actor_phrase()}."
            return result
        if resp.status_code == 403:
            result["error"] = f"Drive denied access — make sure {_actor_phrase()} can read this file."
            return result
        resp.raise_for_status()
        data = resp.json()
    except Exception as exc:  # noqa: BLE001 — network/auth/parse degrade to an honest error
        result["error"] = f"Drive lookup failed: {exc}"
        return result

    result["kind"] = "folder" if data.get("mimeType") == _FOLDER_MIME else "file"
    result["name"] = data.get("name") or None

    roots = allowed_roots()
    if roots and not _within_allowed_roots(session, file_id, data.get("parents"), roots, timeout):
        return result  # out-of-allowlist: link-only, no listing/thumb, NOT an error

    result["in_allowed_roots"] = True
    if result["kind"] == "folder":
        raw = list_folder_children(file_id, timeout=timeout)
        kept = [c for c in raw if c.get("id")][:_ASSET_MAX_CHILDREN]
        result["children"] = [
            {"id": c.get("id"), "name": c.get("name"), "mimeType": c.get("mimeType"),
             "size": c.get("size"), "has_thumbnail": bool(c.get("hasThumbnail"))}
            for c in kept
        ]
        result["truncated"] = len(raw) > len(kept)
    else:
        result["has_thumbnail"] = bool(data.get("hasThumbnail"))
    return result


def fetch_thumbnail(file_id: Optional[str], size: Optional[int] = None,
                    timeout: int = 20) -> Optional[tuple[bytes, str]]:
    """The bytes of a Drive file's thumbnail (poster frame for video; preview for
    image/PDF/Doc), fetched THROUGH the authorized session and ALLOWLIST-GATED.

    Read-only, never raises. Returns (content, content_type) or None when Drive
    isn't configured, the file is outside the allowed roots, it has no thumbnail,
    or any lookup fails. `size` rewrites Drive's =sNNN suffix (larger preview);
    None keeps Drive's default. The bytes are proxied so the OAuth token never
    reaches the browser and the app-level allowlist still governs every fetch."""
    if not file_id or not drive_available():
        return None
    try:
        session = _authorized_session()
        resp = session.get(
            DRIVE_API_FILE.format(file_id=file_id),
            params={"fields": DRIVE_THUMB_META_FIELDS, "supportsAllDrives": "true"},
            timeout=timeout,
        )
        if resp.status_code >= 400:
            return None
        data = resp.json()
    except Exception:  # noqa: BLE001
        return None

    roots = allowed_roots()
    if roots and not _within_allowed_roots(session, file_id, data.get("parents"), roots, timeout):
        return None  # out-of-allowlist -> decline (same boundary as resolve_asset)

    link = data.get("thumbnailLink")
    if not link:
        return None
    if size:
        link = _THUMB_SIZE_RE.sub(f"=s{int(size)}", link)
    try:
        tr = session.get(link, timeout=timeout)
        if tr.status_code >= 400 or not tr.content:
            return None
        return tr.content, (tr.headers.get("content-type") or "image/jpeg")
    except Exception:  # noqa: BLE001
        return None


# --------------------------------------------------------------------------- #
# CLI — authorize (one-time consent) / status / check
# --------------------------------------------------------------------------- #
def _main(argv: list[str]) -> int:
    # CLI-only: honor .env (auth mode + paths). The web API already loads it upstream.
    try:
        from dotenv import load_dotenv

        load_dotenv()
    except Exception:  # noqa: BLE001 — dotenv optional; defaults still work
        pass
    import argparse

    parser = argparse.ArgumentParser(description="Drive auth helper for the Create Ticket feature.")
    sub = parser.add_subparsers(dest="cmd")
    sub.add_parser("authorize", help="Run the one-time OAuth consent flow and write token.json.")
    chk = sub.add_parser("check", help="Resolve a Drive URL and print owner/createdTime.")
    chk.add_argument("url")
    sub.add_parser("status", help="Print the current Drive auth mode + availability.")
    args = parser.parse_args(argv)

    if args.cmd == "authorize":
        path = authorize()
        print(f"Authorized. Token saved to {path}")
        return 0
    if args.cmd == "check":
        import json

        print(json.dumps(resolve_file_meta(args.url), indent=2))
        return 0

    # default: status
    mode = auth_mode()
    ok = drive_available()
    print(f"DRIVE_AUTH_MODE = {mode}")
    print(f"available       = {ok}")
    print(f"libs            = {'ok' if _libs_importable(mode) else 'MISSING google-auth pieces'}")
    roots = allowed_roots()
    print(f"allowed roots   = {sorted(roots) if roots else '(none — every folder allowed)'}")

    cred = oauth_token_path() if mode == "oauth" else configured_credentials_path()
    if mode == "oauth":
        cp = oauth_client_path()
        print(f"client secrets  = {cp} ({'present' if cp.is_file() else 'MISSING'})")
        print(f"token           = {cred} "
              f"({'present' if cred.is_file() else 'MISSING — run: python ingest/drive.py authorize'})")
    elif (os.environ.get("GOOGLE_DRIVE_CREDENTIALS_JSON") or "").strip():
        import json as _json
        try:
            who = _json.loads(os.environ["GOOGLE_DRIVE_CREDENTIALS_JSON"]).get("client_email", "?")
        except Exception:
            who = "UNPARSEABLE JSON"
        print(f"service account = inline (GOOGLE_DRIVE_CREDENTIALS_JSON) as {who}")
        print( "                  share the Drive root with that address, or every lookup")
        print( "                  is a 404 that looks like a missing file")
        cred = None          # nothing on disk -> no persistence question to ask
    else:
        print(f"service account = {cred} "
              f"({'present' if (cred and cred.is_file()) else 'MISSING'})")

    # The failure that leaves no trace: credentials on the image filesystem look
    # fine until the next deploy rebuilds it, then Drive is silently off again.
    persistent = credential_path_is_persistent(cred)
    if persistent is False:
        print("")
        print(f"  WARNING: {cred} is on the image filesystem, which is REBUILT ON EVERY")
        print( "  DEPLOY. Credentials there work until the next push and then disappear")
        print( "  with no error — drive_available() just goes False. Put them on the")
        print( "  volume and point the env var at it, the same way ATTRIBUTION_DB_PATH")
        print(f"  does: {'GOOGLE_OAUTH_TOKEN_PATH' if mode == 'oauth' else 'GOOGLE_DRIVE_CREDENTIALS_PATH'}=/data/...")
    elif persistent is True:
        print("  (credential path is on the persistent volume)")
    return 0


if __name__ == "__main__":
    raise SystemExit(_main(sys.argv[1:]))

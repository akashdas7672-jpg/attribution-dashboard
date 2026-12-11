"""One-time, human-in-the-loop mint of the TRENDS-PIPELINE Drive refresh token.

Run this LOCALLY (never on a server). It opens a browser consent page; sign in
as akash.das@agency.com (the signed-off pipeline identity, 2026-07-16) and
approve read-only Drive access. The script then verifies the token can actually
list the "PULSE Trend Reports" folder and writes the three Railway variables
to a chmod-600 file for you to paste and delete.

  .venv/bin/python scripts/mint_drive_token.py [--out PATH]

WHY A SECOND TOKEN (decision record): the repo's existing token.json powers the
deck/Drive tooling and carries WRITE-capable scopes (drive.file, presentations).
The daily trends pull must be incapable of writing to Drive BY CONSTRUCTION, and
must survive a deck-tooling re-consent — so it gets its own refresh token,
scoped https://www.googleapis.com/auth/drive.readonly ONLY, minted against the
SAME existing Desktop OAuth client (project founderhq-attribution; no new GCP
console work, no service accounts, not the app-login web client).

SAFETY RAILS
  * NOTHING is printed to the terminal but a file path: the three variables are
    written to a chmod-600 file OUTSIDE the repo (~/.pulse-trends-mint.env by
    default; --out overrides). Open it, paste into Railway, DELETE it — the
    script reminds you. This keeps the repo guardrail ("never print any
    credential") intact: no secret ever hits scrollback or session logs.
  * NEVER commit these values or paste them into a chat/log/ticket.
  * Sign in with the CORPORATE account (akash.das@agency.com), not a
    personal one — the script checks and warns on a mismatch.

STOP SIGNS (report to TGV, do not work around):
  * "app not verified" / "admin approval required" on the consent page — the
    Workspace admin must allowlist the OAuth client (Admin console -> Security
    -> API controls) or the consent screen must be Internal.
  * Google refuses the sign-in for policy reasons.

REVOCATION CAVEAT (for the record): corporate security events — password reset,
session revocation, token-expiry policies — can kill this refresh token at any
time. The daily job treats that as an alert()-seam failure and keeps serving
the last good report; re-running this script re-mints.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

SCOPES = ["https://www.googleapis.com/auth/drive.readonly"]  # read-only, full stop
EXPECTED_IDENTITY = "akash.das@agency.com"


def _trends_folder_id() -> str:
    # Single source: the pull job owns the folder id (env-overridable there).
    from ingest.trend_pull import TRENDS_FOLDER_ID  # noqa: PLC0415

    return TRENDS_FOLDER_ID


def _client_path() -> Path:
    # Same resolution rule as the app's Drive auth (GOOGLE_OAUTH_CLIENT_PATH ->
    # repo-root oauth-client.json) — imported so the mint can never quietly use
    # a different client than the app would.
    from ingest.drive import oauth_client_path  # noqa: PLC0415

    p = oauth_client_path()
    if not p or not p.exists():
        sys.exit(f"OAuth client file not found: {p}\n"
                 "Set GOOGLE_OAUTH_CLIENT_PATH or place oauth-client.json in the repo root "
                 "(the existing Desktop client from project founderhq-attribution).")
    return p


DEFAULT_OUT = "~/.pulse-trends-mint.env"


def _resolve_out(raw: str) -> Path:
    """The credentials-file path, validated BEFORE the consent flow runs — a
    write failure discovered after consent would strand a freshly minted
    refresh token with nowhere safe to put it."""
    out = Path(raw).expanduser().resolve()
    try:
        out.relative_to(ROOT)
        sys.exit(f"--out {out} is INSIDE the repo — a `git add -A` away from "
                 "committing live credentials. Pick a path outside the repo "
                 f"(default: {DEFAULT_OUT}).")
    except ValueError:
        pass  # outside the repo — good
    if not out.parent.is_dir() or not os.access(out.parent, os.W_OK):
        sys.exit(f"--out directory {out.parent} does not exist or is not writable — "
                 "fix that BEFORE the consent flow runs (a post-consent write "
                 "failure would lose the freshly minted token).")
    return out


def _write_creds(out: Path, lines: str) -> None:
    """Fresh 0600 file, always: unlink first so a pre-existing file's looser
    mode (O_CREAT only applies the mode on CREATE) or a planted symlink can
    never receive the secrets; O_EXCL guarantees we created what we wrote."""
    out.unlink(missing_ok=True)
    fd = os.open(out, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(lines)


def main() -> int:
    ap = argparse.ArgumentParser(description="Mint the trends-pipeline Drive refresh token.")
    ap.add_argument("--out", default=DEFAULT_OUT,
                    help=f"Where to write the three variables (chmod 600, outside "
                         f"the repo); default {DEFAULT_OUT}")
    args = ap.parse_args()
    out = _resolve_out(args.out)

    try:
        from google.auth.transport.requests import AuthorizedSession
        from google_auth_oauthlib.flow import InstalledAppFlow
    except ImportError:
        sys.exit("google-auth / google-auth-oauthlib missing — run inside the repo venv:\n"
                 "  .venv/bin/python scripts/mint_drive_token.py")

    client_file = _client_path()
    client = json.loads(client_file.read_text(encoding="utf-8"))
    key = "installed" if "installed" in client else "web"
    if key != "installed":
        print("WARNING: this OAuth client is not a Desktop ('installed') client — "
              "the installed-app flow may fail. Expected the existing Desktop client.",
              file=sys.stderr)

    print(f"Using OAuth client from {client_file} "
          f"(project: {client[key].get('project_id', '?')}).")
    print(f"A browser will open — sign in as {EXPECTED_IDENTITY} and approve "
          f"READ-ONLY Drive access.\n")

    flow = InstalledAppFlow.from_client_secrets_file(str(client_file), scopes=SCOPES)
    # prompt=consent forces a NEW refresh token even though this client already
    # has one for the deck scopes; access_type=offline is what makes it refresh.
    creds = flow.run_local_server(port=0, access_type="offline", prompt="consent")

    if not creds.refresh_token:
        sys.exit("No refresh token returned (Google only issues one on a fresh consent). "
                 "Re-run — the prompt=consent flag should force it; if this repeats, "
                 "report it rather than working around it.")

    s = AuthorizedSession(creds)
    who = s.get("https://www.googleapis.com/drive/v3/about",
                params={"fields": "user(emailAddress)"}).json()
    email = (who.get("user") or {}).get("emailAddress", "?")
    print(f"\nAuthenticated as: {email}")
    if email.lower() != EXPECTED_IDENTITY:
        print(f"WARNING: expected {EXPECTED_IDENTITY} — if you signed in with another "
              "account, close the terminal and re-run. Do NOT put this token on Railway.",
              file=sys.stderr)

    folder = _trends_folder_id()
    r = s.get("https://www.googleapis.com/drive/v3/files", params={
        "q": f"'{folder}' in parents and trashed=false",
        "fields": "files(name,modifiedTime)", "orderBy": "name", "pageSize": "10",
        "supportsAllDrives": "true", "includeItemsFromAllDrives": "true"})
    if r.ok:
        files = r.json().get("files", [])
        print(f"Folder probe: OK — {len(files)} file(s) visible in 'PULSE Trend Reports'"
              + (f", newest {files[-1]['name']}" if files else ""))
    else:
        print(f"Folder probe FAILED (HTTP {r.status_code}) — the token works but cannot "
              "see the trends folder. Report this; do not put the token on Railway.",
              file=sys.stderr)
        return 1

    # Credentials go to a locked-down file, never the terminal (guardrail:
    # "never print any credential" — scrollback and session-capture tools see
    # only the path). Preflighted before consent; if the write still fails,
    # fall back to the default path rather than lose the just-minted token.
    lines = (f"GOOGLE_OAUTH_CLIENT_ID={client[key]['client_id']}\n"
             f"GOOGLE_OAUTH_CLIENT_SECRET={client[key]['client_secret']}\n"
             f"GOOGLE_OAUTH_REFRESH_TOKEN={creds.refresh_token}\n")
    try:
        _write_creds(out, lines)
    except OSError as exc:
        fallback = Path(DEFAULT_OUT).expanduser()
        print(f"WARNING: writing {out} failed ({exc}) — falling back to {fallback} "
              "so the freshly minted token is not lost.", file=sys.stderr)
        out = fallback
        _write_creds(out, lines)
    print("\n" + "=" * 72)
    print(f"Wrote the three Railway variables to: {out}  (chmod 600)")
    print("1. Open that file; paste each line into Railway -> pulse -> Variables.")
    print(f"2. Then DELETE it:  rm {out}")
    print("Do not commit it, do not paste its contents anywhere else.")
    print("=" * 72)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

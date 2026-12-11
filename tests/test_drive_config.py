"""ingest/drive.py — credential PATHS, and the trap that turns Drive off silently.

Drive was unconfigured in production on 2026-09-30: `drive_available()` False,
no token, no service-account JSON. Every `fetch_thumbnail` returned None, so the
matcher's visual signal was dead for 100% of tickets — while 1,429 of 2,851
unlinked tickets carried a Drive reference that could have produced a poster
frame.

What makes that worth a test rather than a one-time fix: the default token path
resolves to PROJECT_ROOT/token.json, which in the container image is
/app/token.json. /app is the overlay filesystem and is REBUILT ON EVERY DEPLOY.
So a correctly-generated token placed at the default path works until the next
push and then vanishes, leaving drive_available() == False and no error
anywhere. The volume is /data — the same mount ATTRIBUTION_DB_PATH already
points at.

Pinned here:
  * the env var overrides the default, so production can put the token on /data;
  * the persistence probe answers only where the question is meaningful, and
    calls /app paths non-persistent and /data paths persistent;
  * drive_available() stays False (never raises) when nothing is configured —
    graceful degradation is the documented contract.

No network, no pytest.

    PYTHONPATH=. ./.venv/bin/python tests/test_drive_config.py
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from ingest import drive  # noqa: E402

FAILED = 0


def check(name, got, want):
    global FAILED
    ok = got == want
    if not ok:
        FAILED += 1
    print(f"  {'ok' if ok else 'FAIL'}: {name}" + ("" if ok else f" — got {got!r}, want {want!r}"))


def _clear(*names):
    for n in names:
        os.environ.pop(n, None)


print("credential paths")
_clear("GOOGLE_OAUTH_TOKEN_PATH", "GOOGLE_DRIVE_CREDENTIALS_PATH", "DRIVE_AUTH_MODE")
check("token defaults under the project root",
      drive.oauth_token_path() == ROOT / "token.json", True)

os.environ["GOOGLE_OAUTH_TOKEN_PATH"] = "/data/token.json"
check("env var overrides the default (absolute path kept)",
      str(drive.oauth_token_path()), "/data/token.json")

os.environ["GOOGLE_DRIVE_CREDENTIALS_PATH"] = "/data/drive-sa.json"
check("service-account path honours its env var",
      str(drive.configured_credentials_path()), "/data/drive-sa.json")

_clear("GOOGLE_DRIVE_CREDENTIALS_PATH")
check("no SA env var -> None (not a guessed path)",
      drive.configured_credentials_path(), None)

print("persistence probe")
# The probe is only meaningful in the container image layout.
in_container = Path("/app").is_dir()
if in_container:
    check("/app path is reported NON-persistent",
          drive.credential_path_is_persistent(Path("/app/token.json")), False)
    check("/data path is reported persistent",
          drive.credential_path_is_persistent(Path("/data/token.json")), True)
else:
    check("outside the container layout the question does not apply",
          drive.credential_path_is_persistent(Path("/app/token.json")), None)
check("no path -> no answer", drive.credential_path_is_persistent(None), None)

print("inline service-account credentials")
os.environ["DRIVE_AUTH_MODE"] = "service_account"
_clear("GOOGLE_DRIVE_CREDENTIALS_PATH")
os.environ["GOOGLE_DRIVE_CREDENTIALS_JSON"] = (
    '{"client_email":"probe@example.iam.gserviceaccount.com","type":"service_account"}')
# A JSON key file has to live on the volume to survive a redeploy, which means a
# secret on disk next to the database. Inline keeps it in a Railway variable,
# which is where this project's rules say secrets live.
check("inline JSON counts as configured", drive.drive_available(), True)
_clear("GOOGLE_DRIVE_CREDENTIALS_JSON")
check("...and removing it goes back to unconfigured", drive.drive_available(), False)
_clear("DRIVE_AUTH_MODE")

print("reads and writes have different credentials")
# THE CASE THAT MATTERS: service-account credentials added ALONE, with
# DRIVE_AUTH_MODE left at its "oauth" default. Reads must start working without
# the operator having to flip a mode — and deck WRITES must not silently break,
# because a service account cannot carry the Slides scopes.
_clear("DRIVE_AUTH_MODE", "GOOGLE_DRIVE_CREDENTIALS_PATH")
os.environ["GOOGLE_OAUTH_TOKEN_PATH"] = "/nonexistent/token.json"   # no OAuth
os.environ["GOOGLE_DRIVE_CREDENTIALS_JSON"] = (
    '{"client_email":"probe@example.iam.gserviceaccount.com","type":"service_account"}')
check("SA alone -> Drive is READABLE", drive.drive_available(), True)
check("SA alone -> Drive is NOT writable", drive.drive_write_available(), False)
check("...so deck generation reports unavailable rather than 403ing later",
      drive.drive_write_available(), False)

_clear("GOOGLE_DRIVE_CREDENTIALS_JSON")
check("neither credential -> not readable", drive.drive_available(), False)
check("neither credential -> not writable", drive.drive_write_available(), False)
_clear("DRIVE_AUTH_MODE", "GOOGLE_OAUTH_TOKEN_PATH")

print("graceful degradation")
_clear("GOOGLE_OAUTH_TOKEN_PATH")
os.environ["GOOGLE_OAUTH_TOKEN_PATH"] = "/nonexistent/token.json"
check("unconfigured oauth -> available False, no raise", drive.drive_available(), False)
os.environ["DRIVE_AUTH_MODE"] = "service_account"
_clear("GOOGLE_DRIVE_CREDENTIALS_PATH")
check("unconfigured service_account -> available False, no raise", drive.drive_available(), False)
check("fetch_thumbnail declines rather than raising when unavailable",
      drive.fetch_thumbnail("1AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"), None)
_clear("DRIVE_AUTH_MODE", "GOOGLE_OAUTH_TOKEN_PATH")

print("FAIL" if FAILED else "PASS")
sys.exit(1 if FAILED else 0)

"""READ-ONLY probe for the Kliper API — discovery only.

This script does NOT write to attribution.db and does NOT ingest anything. It
makes GET requests to figure out the API shape: which auth scheme works, which
endpoints list clips/jobs and their scheduled posts, and whether a record
carries (a) a source asset reference, (b) a Sprout post/schedule id, and
(c) an editor/creator/poster identity.

Usage:
  python scripts/kliper_probe.py
  python scripts/kliper_probe.py /clips /jobs   # also probe these extra paths

Env (.env): KLIPER_API_BASE, KLIPER_API_TOKEN
"""

from __future__ import annotations

import json
import os
import sys
from typing import Any, Optional

import requests
from dotenv import load_dotenv

load_dotenv()

BASE = (os.environ.get("KLIPER_API_BASE") or "").rstrip("/")
TOKEN = os.environ.get("KLIPER_API_TOKEN") or ""
X_API_KEY = os.environ.get("KLIPER_X_API_KEY") or ""

# Optional Cloudflare Access service token (the API may sit behind CF Zero Trust).
# Supplying these sends CF-Access-Client-Id / CF-Access-Client-Secret so requests
# get past the Access gate before the app's own Bearer auth is evaluated.
CF_CLIENT_ID = os.environ.get("KLIPER_CF_ACCESS_CLIENT_ID") or os.environ.get("CF_ACCESS_CLIENT_ID")
CF_CLIENT_SECRET = (
    os.environ.get("KLIPER_CF_ACCESS_CLIENT_SECRET") or os.environ.get("CF_ACCESS_CLIENT_SECRET")
)

TIMEOUT = 20
COMMON_HEADERS = {"Accept": "application/json", "User-Agent": "kliper-probe/1.0 (read-only)"}
if CF_CLIENT_ID and CF_CLIENT_SECRET:
    COMMON_HEADERS["CF-Access-Client-Id"] = CF_CLIENT_ID
    COMMON_HEADERS["CF-Access-Client-Secret"] = CF_CLIENT_SECRET


def is_access_gate(resp: Any) -> bool:
    """True if the response is a Cloudflare Access (Zero Trust) login challenge
    rather than the real API — these come back HTTP 200 with a sign-in HTML page."""
    if not isinstance(resp, requests.Response):
        return False
    if resp.headers.get("cf-mitigated"):
        return True
    if "html" in resp.headers.get("content-type", "").lower():
        body = resp.text[:3000].lower()
        if "cloudflare access" in body or "cf-access" in body or (
            "sign in" in body and "cloudflare" in body
        ):
            return True
    return False

# Auth schemes to try, in order. We pick the first that doesn't 401/403.
# The X-API-Key schemes go first (the API key is the most likely real credential);
# the original token-based schemes remain as fallbacks.
AUTH_VARIANTS = [
    # Server explicitly asks for an "X-Kliper-Key" header — try it first.
    ("X-Kliper-Key (alone)", {"X-Kliper-Key": X_API_KEY}, {}),
    ("X-Kliper-Key + Bearer token", {"X-Kliper-Key": X_API_KEY, "Authorization": f"Bearer {TOKEN}"}, {}),
    ("X-API-Key (alone)", {"X-API-Key": X_API_KEY}, {}),
    ("X-API-Key + Bearer token", {"X-API-Key": X_API_KEY, "Authorization": f"Bearer {TOKEN}"}, {}),
    ("Authorization: Bearer <X-API-Key>", {"Authorization": f"Bearer {X_API_KEY}"}, {}),
    ("Authorization: Bearer <token>", {"Authorization": f"Bearer {TOKEN}"}, {}),
    ("Authorization: <token>", {"Authorization": TOKEN}, {}),
    ("x-api-key header (token)", {"x-api-key": TOKEN}, {}),
    ("apikey header (token)", {"apikey": TOKEN}, {}),
    ("?api_key= (token)", {}, {"api_key": TOKEN}),
    ("?token=", {}, {"token": TOKEN}),
]

# Known-existing routes to test per auth scheme (FastAPI-style; /openapi.json
# would reveal the whole schema if we get in). Extra paths can be passed as argv.
KNOWN_ROUTES = ["/posts", "/health", "/docs", "/openapi.json"]

# Field-name / value signals we care about (lowercased substring match).
SIGNALS = {
    "(a) source asset (Drive file/folder)": [
        "drive", "gdrive", "asset", "source", "file_id", "fileid", "folder", "media_url",
    ],
    "(b) Sprout post / schedule id": [
        "sprout", "schedule", "publer", "post_id", "postid", "native_post", "external_id",
    ],
    "(c) editor / creator / poster identity": [
        "editor", "creator", "poster", "posted_by", "created_by", "author", "owner",
        "uploader", "user", "email", "assignee", "made_by",
    ],
}
VALUE_HINTS = {  # catch URLs/ids regardless of key name
    "(a) source asset (Drive file/folder)": ["drive.google.com"],
    "(b) Sprout post / schedule id": ["sproutsocial", "publer"],
}

LIST_KEYS = ["data", "results", "items", "clips", "jobs", "posts", "records", "rows", "edges"]


def url_for(path: str) -> str:
    if not path or path == "/":
        return BASE or "/"
    return BASE + (path if path.startswith("/") else "/" + path)


def get(path: str, headers: dict, params: dict) -> Any:
    try:
        return requests.get(
            url_for(path), headers={**COMMON_HEADERS, **headers}, params=params, timeout=TIMEOUT
        )
    except requests.RequestException as exc:
        return exc


def extract_list(data: Any) -> Optional[list]:
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        for lk in LIST_KEYS:
            if isinstance(data.get(lk), list):
                return data[lk]
    return None


def _short(value: Any, n: int = 80) -> str:
    s = str(value)
    return s if len(s) <= n else s[:n] + "…"


def scan_record(record: dict) -> dict[str, list[str]]:
    """Walk a record; return {signal_label: ['path = value_preview', ...]}."""
    hits: dict[str, list[str]] = {label: [] for label in SIGNALS}

    def walk(obj: Any, path: str) -> None:
        if isinstance(obj, dict):
            for key, val in obj.items():
                here = f"{path}.{key}" if path else key
                klow = key.lower()
                for label, needles in SIGNALS.items():
                    if any(n in klow for n in needles) and not isinstance(val, (dict, list)):
                        hits[label].append(f"{here} = {_short(val)}")
                if isinstance(val, str):
                    for label, needles in VALUE_HINTS.items():
                        if any(n in val.lower() for n in needles):
                            hits[label].append(f"{here} = {_short(val)}")
                walk(val, here)
        elif isinstance(obj, list):
            for i, item in enumerate(obj[:3]):
                walk(item, f"{path}[{i}]")

    walk(record, "")
    return {k: sorted(set(v)) for k, v in hits.items()}


def classify_body(resp: requests.Response) -> tuple[str, str]:
    """Classify a response body: ('access_wall'|'data'|'detail_error'|'html'|
    'empty'|'non_json'|'text', human-summary). 'data' == real JSON that is not
    just a {"detail": ...} error envelope."""
    if is_access_gate(resp):
        return ("access_wall", "Cloudflare Access login page")
    ctype = resp.headers.get("content-type", "").lower()
    if "json" in ctype:
        try:
            data = resp.json()
        except ValueError:
            return ("non_json", f"invalid json {resp.text[:60]!r}")
        if isinstance(data, dict) and "detail" in data and len(data) == 1:
            return ("detail_error", f'detail={_short(data["detail"])}')
        if isinstance(data, list):
            first = data[0] if data else None
            keys = list(first.keys()) if isinstance(first, dict) else type(first).__name__
            return ("data", f"array len={len(data)} item_keys={keys}")
        if isinstance(data, dict):
            return ("data", f"object keys={list(data.keys())[:10]}")
        return ("data", f"{type(data).__name__}={_short(data)}")
    if "html" in ctype:
        return ("html", "html page")
    body = resp.text or ""
    if not body.strip():
        return ("empty", "(empty body)")
    return ("text", f"{ctype or 'text'} {_short(body, 60)!r}")


def probe_known_routes(routes: list[str]) -> list[tuple[tuple, str, Optional[list]]]:
    """Per scheme x route: print status + body kind. Return winners — cells where
    HTTP 200 AND the body is real JSON data (not a {detail} error / login wall)."""
    print("\n" + "=" * 72)
    print(f"KNOWN-ROUTE x SCHEME MATRIX  (routes: {', '.join(routes)})")
    print("=" * 72)
    winners: list[tuple[tuple, str, Optional[list]]] = []
    for label, headers, params in AUTH_VARIANTS:
        print(f"\n  scheme: {label}")
        for route in routes:
            resp = get(route, headers, params)
            if isinstance(resp, Exception):
                print(f"    {route:15} -> ERROR {type(resp).__name__}")
                continue
            kind, summary = classify_body(resp)
            win = resp.status_code == 200 and kind == "data"
            flag = "   <== 200 + DATA" if win else ""
            print(f"    {route:15} -> HTTP {resp.status_code}  [{kind}] {summary}{flag}")
            if win:
                try:
                    winners.append(((label, headers, params), route, extract_list(resp.json())))
                except ValueError:
                    winners.append(((label, headers, params), route, None))
    return winners


def report_samples(headers: dict, params: dict, path: str, arr: list) -> None:
    """Pretty-print one full record from `arr` and run the a/b/c field scan."""
    print("\n" + "=" * 70)
    print(f"SAMPLE RECORDS from {path} (showing up to 3 of {len(arr)})")
    print("=" * 70)
    samples = [r for r in arr[:3] if isinstance(r, dict)]
    for i, rec in enumerate(samples):
        print(f"\n  record[{i}] keys: {list(rec.keys())}")
    if not samples:
        print("\nList items are not JSON objects; cannot field-scan.")
        return

    print("\n" + "-" * 70)
    print("FULL JSON of record[0]:")
    print("-" * 70)
    print(json.dumps(samples[0], indent=2, ensure_ascii=False, default=str))

    print("\n" + "=" * 70)
    print("FIELD SIGNAL REPORT (which of a/b/c are present + exact field names)")
    print("=" * 70)
    merged: dict[str, list[str]] = {lab: [] for lab in SIGNALS}
    for rec in samples:
        for k, v in scan_record(rec).items():
            merged[k].extend(v)
    for lab in SIGNALS:
        found = sorted(set(merged[lab]))
        if found:
            print(f"\n  PRESENT — {lab}")
            for f in found:
                print(f"      {f}")
        else:
            print(f"\n  ABSENT  — {lab}  (no matching field/value found)")


def main(argv: list[str]) -> int:
    if not BASE:
        print("[probe] KLIPER_API_BASE is empty in .env — cannot probe.", file=sys.stderr)
        return 2
    if not (TOKEN or X_API_KEY):
        print("[probe] KLIPER_API_TOKEN and KLIPER_X_API_KEY both empty — cannot probe.", file=sys.stderr)
        return 2

    print(f"Kliper probe (READ-ONLY). Base: {BASE}")
    print(f"  token:   {'***' + TOKEN[-4:] if len(TOKEN) >= 4 else '(unset)'}")
    print(f"  x-api:   {'***' + X_API_KEY[-4:] if len(X_API_KEY) >= 4 else '(unset)'}")
    if CF_CLIENT_ID and CF_CLIENT_SECRET:
        print("  cf access service token: present")

    # CORE: per-scheme sweep over the known routes.
    routes = KNOWN_ROUTES + [p for p in argv if p not in KNOWN_ROUTES]
    winners = probe_known_routes(routes)

    print("\n" + "=" * 72)
    if winners:
        (wlabel, wheaders, wparams), wroute, _ = winners[0]
        print(f"WINNER: scheme {wlabel!r} returned 200 + DATA on {wroute}.")
        others = {w[1] for w in winners}
        print(f"  data routes that worked: {sorted(others)}")
        print("=" * 72)
        # Prefer a list route (e.g. /posts) for sampling.
        sample = next((w for w in winners if w[2]), winners[0])
        (slabel, sheaders, sparams), spath, sarr = sample
        if sarr:
            report_samples(sheaders, sparams, spath, sarr)
        else:
            print(f"\n{wroute} returned a JSON object (not a list) — re-fetching for inspection.")
            resp = get(spath, sheaders, sparams)
            if isinstance(resp, requests.Response):
                try:
                    print(json.dumps(resp.json(), indent=2, ensure_ascii=False, default=str)[:4000])
                except ValueError:
                    print(resp.text[:2000])
        print("\nDone. Read-only probe; nothing written.")
        return 0

    # No scheme broke through.
    print("NO SCHEME returned 200 + DATA on the known routes.")
    print("=" * 72)
    gate_seen = any(
        is_access_gate(r) for r in
        (get(rt, AUTH_VARIANTS[0][1], AUTH_VARIANTS[0][2]) for rt in routes[:1])
        if isinstance(r, requests.Response)
    )
    if gate_seen:
        print("\n" + "!" * 70)
        print("Still BLOCKED BY CLOUDFLARE ACCESS — responses are the Zero Trust login page.")
        print("A Cloudflare Access SERVICE TOKEN is required in addition to the API key:")
        print("    KLIPER_CF_ACCESS_CLIENT_ID=<...>.access")
        print("    KLIPER_CF_ACCESS_CLIENT_SECRET=<...>")
        print("!" * 70)
    else:
        print("\nResponses got past any Access wall but no scheme was authorized "
              "(likely 401/403 {detail} errors above). Double-check the X-API key value/header name.")
    print("\nDone. Read-only probe; nothing written.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))

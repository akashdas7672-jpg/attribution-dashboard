"""READ-ONLY follow-up probe for the Kliper API — identity + pagination/filters.

Builds on the winning auth scheme found earlier: the bare `X-Kliper-Key` header.
This script does NOT write to attribution.db and does NOT ingest anything. It only
makes GET requests to answer two questions for the future ingester:

  1. IDENTITY  — can `approved_by_user` (a numeric id) be resolved to a person?
                 Tries /users, /users/{id}, /me, /user/{id}, /accounts.
  2. PAGINATION + FILTERS on /posts — exact cursor param name + page advance,
                 whether provider/platform/date filters are honored, total count.

Env (.env): KLIPER_API_BASE, KLIPER_X_API_KEY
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
X_API_KEY = os.environ.get("KLIPER_X_API_KEY") or ""

CF_CLIENT_ID = os.environ.get("KLIPER_CF_ACCESS_CLIENT_ID") or os.environ.get("CF_ACCESS_CLIENT_ID")
CF_CLIENT_SECRET = (
    os.environ.get("KLIPER_CF_ACCESS_CLIENT_SECRET") or os.environ.get("CF_ACCESS_CLIENT_SECRET")
)

TIMEOUT = 20
HEADERS = {
    "Accept": "application/json",
    "User-Agent": "kliper-probe/1.1 (read-only)",
    "X-Kliper-Key": X_API_KEY,
}
if CF_CLIENT_ID and CF_CLIENT_SECRET:
    HEADERS["CF-Access-Client-Id"] = CF_CLIENT_ID
    HEADERS["CF-Access-Client-Secret"] = CF_CLIENT_SECRET

LIST_KEYS = ["posts", "data", "results", "items", "clips", "jobs", "records", "rows", "users", "accounts"]


def url_for(path: str) -> str:
    if not path or path == "/":
        return BASE or "/"
    return BASE + (path if path.startswith("/") else "/" + path)


def get(path: str, params: Optional[dict] = None) -> Any:
    try:
        return requests.get(url_for(path), headers=HEADERS, params=params or {}, timeout=TIMEOUT)
    except requests.RequestException as exc:
        return exc


def _short(value: Any, n: int = 90) -> str:
    s = str(value)
    return s if len(s) <= n else s[:n] + "…"


def body_json(resp: Any) -> Optional[Any]:
    if not isinstance(resp, requests.Response):
        return None
    if "json" not in resp.headers.get("content-type", "").lower():
        return None
    try:
        return resp.json()
    except ValueError:
        return None


def classify(resp: Any) -> str:
    if isinstance(resp, Exception):
        return f"ERROR {type(resp).__name__}"
    data = body_json(resp)
    if isinstance(data, dict) and "detail" in data and len(data) == 1:
        return f"HTTP {resp.status_code} [detail] {_short(data['detail'])}"
    if data is not None:
        if isinstance(data, list):
            return f"HTTP {resp.status_code} [data] array len={len(data)}"
        if isinstance(data, dict):
            return f"HTTP {resp.status_code} [data] object keys={list(data.keys())[:12]}"
        return f"HTTP {resp.status_code} [data] {type(data).__name__}"
    ctype = resp.headers.get("content-type", "")
    return f"HTTP {resp.status_code} [{ctype.split(';')[0] or 'text'}] {_short(resp.text, 60)!r}"


def extract_list(data: Any) -> Optional[list]:
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        for lk in LIST_KEYS:
            if isinstance(data.get(lk), list):
                return data[lk]
    return None


# ---------------------------------------------------------------------------
# 1. IDENTITY
# ---------------------------------------------------------------------------

def probe_identity() -> None:
    print("\n" + "=" * 72)
    print("1. IDENTITY — resolve approved_by_user (numeric id) -> a person")
    print("=" * 72)
    candidates = ["/users", "/users/1", "/me", "/user/1", "/accounts"]
    successes: list[tuple[str, Any]] = []
    for path in candidates:
        resp = get(path)
        print(f"  {path:14} -> {classify(resp)}")
        if isinstance(resp, requests.Response) and resp.status_code == 200:
            data = body_json(resp)
            if data is not None and not (isinstance(data, dict) and set(data) == {"detail"}):
                successes.append((path, data))

    if not successes:
        print("\n  RESULT: no identity endpoint resolved (all 404 / detail-error).")
        print("  -> approved_by_user cannot be mapped to a person via these routes.")
        return

    print("\n  RESULT: identity endpoint(s) responded with data:")
    for path, data in successes:
        print("\n" + "-" * 72)
        print(f"  {path} — full record (first if list):")
        print("-" * 72)
        rec = data
        lst = extract_list(data)
        if lst:
            rec = lst[0] if lst else {}
            print(f"  (list of {len(lst)}; showing record[0])")
        print(json.dumps(rec, indent=2, ensure_ascii=False, default=str)[:2500])
        if isinstance(rec, dict):
            id_like = [k for k in rec if any(t in k.lower() for t in ("name", "email", "user", "id"))]
            print(f"\n  name/email/id-like fields: {id_like}")


# ---------------------------------------------------------------------------
# 2. PAGINATION + FILTERS
# ---------------------------------------------------------------------------

def _ids(arr: Optional[list]) -> list:
    out = []
    for r in (arr or []):
        if isinstance(r, dict):
            out.append(r.get("id") or r.get("kliper_id"))
    return out


def probe_pagination() -> None:
    print("\n" + "=" * 72)
    print("2a. PAGINATION — confirm cursor mechanism on /posts")
    print("=" * 72)

    resp1 = get("/posts")
    data1 = body_json(resp1)
    if not isinstance(data1, dict):
        print(f"  /posts did not return a JSON object: {classify(resp1)}")
        return

    print(f"  page 1: keys={list(data1.keys())}")
    arr1 = extract_list(data1)
    print(f"          count field = {data1.get('count')!r}, items = {len(arr1 or [])}")
    print(f"          next_cursor = {_short(data1.get('next_cursor'))!r}")
    ids1 = _ids(arr1)
    print(f"          first/last id on page 1: {ids1[:1]} .. {ids1[-1:]}")

    cursor = data1.get("next_cursor")
    if not cursor:
        print("\n  No next_cursor on page 1 — single page or pagination disabled.")
    else:
        # Try the most likely cursor param names; report which one advances.
        param_names = ["cursor", "next_cursor", "after", "page_token", "offset", "page"]
        print("\n  Trying cursor param names (looking for advanced/non-overlapping ids):")
        advanced = None
        for pname in param_names:
            resp2 = get("/posts", {pname: cursor})
            data2 = body_json(resp2)
            arr2 = extract_list(data2) if isinstance(data2, dict) else None
            ids2 = _ids(arr2)
            overlap = len(set(ids1) & set(ids2)) if ids2 else None
            status = resp2.status_code if isinstance(resp2, requests.Response) else "ERR"
            verdict = ""
            if ids2 and overlap == 0:
                verdict = "  <== ADVANCES (no overlap)"
                advanced = advanced or pname
            elif ids2 and overlap == len(ids1):
                verdict = "  (ignored — same page)"
            elif ids2:
                verdict = f"  (partial overlap {overlap}/{len(ids1)})"
            print(f"    ?{pname:11}= -> HTTP {status} items={len(ids2)} overlap={overlap}{verdict}")
        if advanced:
            print(f"\n  CURSOR PARAM = {advanced!r}  (page 2 ids disjoint from page 1)")
        else:
            print("\n  No tested param name advanced the page cleanly — inspect manually.")

    # Page-size probe.
    print("\n" + "=" * 72)
    print("2b. PAGE SIZE — does /posts honor a limit/per_page param?")
    print("=" * 72)
    for pname in ["limit", "per_page", "page_size", "size", "count"]:
        resp = get("/posts", {pname: 5})
        data = body_json(resp)
        arr = extract_list(data) if isinstance(data, dict) else None
        n = len(arr or [])
        status = resp.status_code if isinstance(resp, requests.Response) else "ERR"
        note = "  <== honored (==5)" if n == 5 else ("  (ignored)" if n else "")
        print(f"  ?{pname:10}=5 -> HTTP {status} items={n}{note}")


def probe_filters() -> None:
    print("\n" + "=" * 72)
    print("2c. FILTERS — does /posts accept provider / platform / date filters?")
    print("=" * 72)

    base_resp = get("/posts")
    base_data = body_json(base_resp)
    base_arr = extract_list(base_data) if isinstance(base_data, dict) else None
    base_count = base_data.get("count") if isinstance(base_data, dict) else None
    base_n = len(base_arr or [])
    print(f"  baseline /posts: count={base_count!r} items={base_n}")

    def distinct(arr: Optional[list], field: str) -> set:
        return {r.get(field) for r in (arr or []) if isinstance(r, dict) and r.get(field) is not None}

    base_providers = distinct(base_arr, "provider")
    base_platforms = distinct(base_arr, "platform")
    print(f"  baseline providers seen: {sorted(base_providers)}")
    print(f"  baseline platforms seen: {sorted(base_platforms)}")

    trials = [
        ("provider", "sprout"),
        ("provider", "publer"),
        ("platform", "youtube"),
        ("platform", "tiktok"),
        ("status", "scheduled"),
        ("updated_since", "2026-06-01"),
        ("since", "2026-06-01"),
        ("updated_after", "2026-06-01"),
        ("from", "2026-06-01"),
    ]
    print("\n  Per-filter trial (honored = result narrows to the requested value):")
    for pname, pval in trials:
        resp = get("/posts", {pname: pval})
        data = body_json(resp)
        arr = extract_list(data) if isinstance(data, dict) else None
        status = resp.status_code if isinstance(resp, requests.Response) else "ERR"
        n = len(arr or [])
        verdict = "?"
        if isinstance(resp, requests.Response) and resp.status_code != 200:
            verdict = "rejected (non-200)"
        elif pname in ("provider", "platform"):
            vals = distinct(arr, pname)
            if arr is not None and vals == {pval}:
                verdict = "HONORED (all rows match)"
            elif arr is not None and vals and pval not in vals:
                verdict = f"IGNORED (rows={sorted(vals)})"
            elif n != base_n:
                verdict = f"maybe honored (count changed {base_n}->{n}, vals={sorted(vals)})"
            else:
                verdict = "ignored (identical to baseline)"
        else:
            verdict = "honored (count changed)" if n != base_n else "ignored (== baseline)"
        print(f"    ?{pname:14}={str(pval):12} -> HTTP {status} items={n}  {verdict}")

    print("\n  Total reachable count (if exposed): "
          f"{base_count!r} on page 1 envelope.")


def main() -> int:
    if not BASE:
        print("[probe] KLIPER_API_BASE empty in .env — cannot probe.", file=sys.stderr)
        return 2
    if not X_API_KEY:
        print("[probe] KLIPER_X_API_KEY empty in .env — cannot probe.", file=sys.stderr)
        return 2

    print(f"Kliper follow-up probe (READ-ONLY, X-Kliper-Key scheme). Base: {BASE}")
    print(f"  x-api: {'***' + X_API_KEY[-4:] if len(X_API_KEY) >= 4 else '(unset)'}")

    probe_identity()
    probe_pagination()
    probe_filters()

    print("\nDone. Read-only probe; nothing written.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

"""READ-ONLY probe for the Sprout Social Reporting API — discovery only.

Does NOT write to attribution.db and does NOT build an ingester. It only makes
GET/POST(read) calls to answer four things:
  1. Does the token authenticate, and which customer can it see?
  2. CRITICAL: is the ANALYTICS scope present? (gated separately from basic API
     access) — analytics/posts SUCCESS vs a 401/403 scope error.
  3. If analytics works: pull a real post analytics result and PRETTY-PRINT it so
     every metric field + the post-id linkage is visible, and check whether our
     stored posts.sprout_post_id ties to the analytics record.
  4. Which networks actually return analytics data.

Note: Sprout's "analytics/posts" is a POST endpoint by API design (filters travel
in the body). It is a READ — it returns analytics and writes nothing.

Confirmed against the live API by this probe's development:
  * analytics/posts requires `customer_profile_id.eq(<one id>)` — `.in(...)` is
    rejected ("Request must have a customer_profile_id filter").
  * post metrics use the `lifetime.` prefix (e.g. lifetime.impressions). Bare
    names ("impressions") are "invalid"; some (video_views_unique) are
    "unauthorized" (exist but out of scope).
  * the analytics post id is `guid` (e.g. "ytvid:<videoId>"), NOT the Sprout
    message id we store in posts.sprout_post_id. The tie-back is `perma_link`.

Env (.env): SPROUT_API_TOKEN, SPROUT_CUSTOMER_ID (default 2829409).
Usage:
  python scripts/sprout_probe.py                 # read ids from the DB
  python scripts/sprout_probe.py 259999021 ...   # probe pasted ids
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional

import requests
from dotenv import load_dotenv

load_dotenv()

BASE = "https://api.sproutsocial.com/v1"
TOKEN = os.environ.get("SPROUT_API_TOKEN") or ""
CUSTOMER_ID = os.environ.get("SPROUT_CUSTOMER_ID") or "2829409"
TIMEOUT = 30
HEADERS = {
    "Authorization": f"Bearer {TOKEN}",
    "Accept": "application/json",
    "Content-Type": "application/json",
    "User-Agent": "sprout-probe/1.0 (read-only)",
}

# Post metrics use the `lifetime.` prefix. The request auto-prunes any the API
# calls "invalid" (don't exist) or "unauthorized" (out of scope) and retries.
LIFETIME_METRICS = [
    "lifetime.impressions", "lifetime.impressions_unique", "lifetime.engagements",
    "lifetime.video_views", "lifetime.reactions", "lifetime.likes",
    "lifetime.comments_count", "lifetime.shares_count",
    "lifetime.post_content_clicks", "lifetime.post_link_clicks", "lifetime.saves",
]
FIELDS = ["guid", "perma_link", "text", "post_type", "network", "internal", "created_time"]

HARDCODED_FALLBACK_IDS = ["259999021"]  # from the Kliper probe, if the DB has none

_INVALID_RE = re.compile(r"invalid metrics:\s*\[?([^\]]+?)\]?\s*$", re.IGNORECASE)
_UNAUTH_RE = re.compile(r"unauthorized metrics in request:\s*\[([^\]]+)\]", re.IGNORECASE)


# --------------------------------------------------------------------------- #
# HTTP helpers
# --------------------------------------------------------------------------- #
def get(path: str) -> Any:
    try:
        return requests.get(BASE + path, headers=HEADERS, timeout=TIMEOUT)
    except requests.RequestException as exc:
        return exc


def post(path: str, body: dict) -> Any:
    try:
        return requests.post(BASE + path, headers=HEADERS, data=json.dumps(body), timeout=TIMEOUT)
    except requests.RequestException as exc:
        return exc


def body_json(resp: Any) -> Optional[Any]:
    if not isinstance(resp, requests.Response):
        return None
    try:
        return resp.json()
    except ValueError:
        return None


def _short(value: Any, n: int = 160) -> str:
    s = str(value)
    return s if len(s) <= n else s[:n] + "…"


def _err_text(resp: Any) -> str:
    data = body_json(resp)
    if isinstance(data, dict):
        return str(data.get("error") or data.get("message") or json.dumps(data))
    return getattr(resp, "text", str(resp))


# --------------------------------------------------------------------------- #
# Read-only DB input (NO import from db/ — open the file directly, read-only)
# --------------------------------------------------------------------------- #
def read_sprout_ids_from_db(limit: int = 3) -> list[str]:
    path = Path(os.environ.get("ATTRIBUTION_DB_PATH") or "attribution.db")
    if not path.exists():
        return []
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        rows = conn.execute(
            "SELECT DISTINCT sprout_post_id FROM posts "
            "WHERE sprout_post_id IS NOT NULL LIMIT ?",
            (limit,),
        ).fetchall()
        conn.close()
        return [str(r[0]) for r in rows if r[0] is not None]
    except sqlite3.OperationalError:
        return []


# --------------------------------------------------------------------------- #
# Analytics request with metric auto-pruning
# --------------------------------------------------------------------------- #
def analytics(
    profile_id: str,
    metrics: list[str],
    date_filter: str,
    extra_filters: Optional[list[str]] = None,
    page: int = 1,
    max_prune: int = 6,
) -> dict[str, Any]:
    """POST analytics/posts for ONE profile, pruning invalid/unauthorized metrics
    and retrying. Returns {kind, http, records, used_metrics, error}.

    kind: 'success' | 'scope_error' | 'auth_error' | 'bad_filter' | 'error'
    """
    used = list(metrics)
    last_err = ""
    last_http: Optional[int] = None
    for _ in range(max_prune):
        filters = [f"customer_profile_id.eq({profile_id})", date_filter]
        if extra_filters:
            filters.extend(extra_filters)
        resp = post(f"/{CUSTOMER_ID}/analytics/posts",
                    {"filters": filters, "metrics": used, "fields": FIELDS, "page": page})
        if isinstance(resp, Exception):
            return {"kind": "error", "http": None, "records": [], "used_metrics": used,
                    "error": f"{type(resp).__name__}: {resp}"}
        last_http = resp.status_code
        data = body_json(resp)
        if resp.status_code == 200 and isinstance(data, dict):
            return {"kind": "success", "http": 200, "records": data.get("data") or [],
                    "used_metrics": used, "error": ""}
        last_err = _err_text(resp)
        # Prune metric-level rejections and retry.
        m_un = _UNAUTH_RE.search(last_err)
        m_inv = _INVALID_RE.search(last_err)
        drop: set[str] = set()
        if m_un:
            drop |= {x.strip() for x in m_un.group(1).split(",")}
        elif m_inv:
            drop |= {x.strip() for x in m_inv.group(1).split(",")}
        if drop:
            used = [x for x in used if x not in drop]
            if not used:
                break
            continue
        # Non-metric error — classify and stop.
        if resp.status_code == 401:
            return {"kind": "auth_error", "http": 401, "records": [], "used_metrics": used, "error": last_err}
        if resp.status_code == 403:
            return {"kind": "scope_error", "http": 403, "records": [], "used_metrics": used, "error": last_err}
        if resp.status_code == 400:
            return {"kind": "bad_filter", "http": 400, "records": [], "used_metrics": used, "error": last_err}
        return {"kind": "error", "http": resp.status_code, "records": [], "used_metrics": used, "error": last_err}
    return {"kind": "error", "http": last_http, "records": [], "used_metrics": used, "error": last_err}


def date_range(days: int = 90) -> str:
    end = datetime.now(timezone.utc)
    start = end - timedelta(days=days)
    fmt = "%Y-%m-%dT%H:%M:%S"
    return f"created_time.in({start.strftime(fmt)}..{end.strftime(fmt)})"


# --------------------------------------------------------------------------- #
# 1. Auth + customer
# --------------------------------------------------------------------------- #
def probe_metadata() -> list[dict]:
    print("\n" + "=" * 72)
    print("1. AUTH + CUSTOMER — does the token work and is the customer reachable?")
    print("=" * 72)

    resp = get("/metadata/client")
    data = body_json(resp)
    if isinstance(resp, requests.Response):
        print(f"  GET /metadata/client -> HTTP {resp.status_code}")
        if resp.status_code == 200 and isinstance(data, dict):
            customers = data.get("data") or []
            for c in customers:
                print(f"     customer: id={c.get('customer_id')} name={c.get('name')!r}")
            ids = {str(c.get("customer_id")) for c in customers}
            verdict = "IS" if CUSTOMER_ID in ids else "is NOT"
            print(f"  -> configured SPROUT_CUSTOMER_ID {CUSTOMER_ID} {verdict} in the token's customer list.")
        else:
            print(f"     body: {_short(_err_text(resp))}")
    else:
        print(f"  GET /metadata/client -> ERROR {type(resp).__name__}: {resp}")

    profiles: list[dict] = []
    resp = get(f"/{CUSTOMER_ID}/metadata/customer")
    data = body_json(resp)
    if isinstance(resp, requests.Response):
        print(f"\n  GET /{CUSTOMER_ID}/metadata/customer -> HTTP {resp.status_code}")
        if resp.status_code == 200 and isinstance(data, dict):
            profiles = data.get("data") or []
            by_net: dict[str, int] = {}
            for p in profiles:
                by_net[str(p.get("network_type"))] = by_net.get(str(p.get("network_type")), 0) + 1
            print(f"     {len(profiles)} profile(s) across networks: "
                  + ", ".join(f"{k}={v}" for k, v in sorted(by_net.items())))
        else:
            print(f"     body: {_short(_err_text(resp))}")
    else:
        print(f"  metadata/customer -> ERROR {type(resp).__name__}: {resp}")
    return profiles


# --------------------------------------------------------------------------- #
# 2. Analytics scope (CRITICAL)
# --------------------------------------------------------------------------- #
def probe_analytics_scope(profiles: list[dict]) -> Optional[dict]:
    """Returns the successful analytics result dict (with the profile used) or None."""
    print("\n" + "=" * 72)
    print("2. ANALYTICS SCOPE (CRITICAL — gated separately from basic API access)")
    print("=" * 72)
    if not profiles:
        print("  No profiles from metadata — cannot run the scope check.")
        return None

    dfilter = date_range(90)
    # Try profiles until one authorizes (200). A 200 with 0 posts still proves scope.
    for p in profiles[:8]:
        pid = str(p.get("customer_profile_id"))
        res = analytics(pid, LIFETIME_METRICS, dfilter)
        print(f"  POST /{CUSTOMER_ID}/analytics/posts  customer_profile_id.eq({pid}) "
              f"[{p.get('network_type')}] -> HTTP {res['http']} [{res['kind']}]")
        if res["kind"] == "success":
            res["profile"] = p
            print(f"\n  ==> SUCCESS: ANALYTICS SCOPE IS PRESENT. "
                  f"{len(res['records'])} post(s) in window; "
                  f"{len(res['used_metrics'])} authorized metric(s).")
            return res
        if res["kind"] == "auth_error":
            print(f"\n  ==> FAIL: AUTH ERROR (token invalid/expired). {_short(res['error'])}")
            return None
        if res["kind"] == "scope_error":
            print(f"     scope/permission error on this profile: {_short(res['error'])}")
        else:
            print(f"     {res['kind']}: {_short(res['error'])}")

    print("\n  ==> FAIL/INCONCLUSIVE: no sampled profile returned 200. "
          "If every profile gave 403, the analytics scope is missing.")
    return None


# --------------------------------------------------------------------------- #
# 3. Sample + id linkage
# --------------------------------------------------------------------------- #
def find_id_linkage(rec: dict, wanted: set[str]) -> list[str]:
    hits = []

    def walk(obj: Any, path: str) -> None:
        if isinstance(obj, dict):
            for k, v in obj.items():
                walk(v, f"{path}.{k}" if path else k)
        elif isinstance(obj, list):
            for i, v in enumerate(obj[:5]):
                walk(v, f"{path}[{i}]")
        elif isinstance(obj, (str, int)) and str(obj) in wanted:
            hits.append(f"{path} = {obj}")

    walk(rec, "")
    return sorted(set(hits))


def probe_sample(scope_res: dict, sprout_ids: list[str]) -> None:
    print("\n" + "=" * 72)
    print("3. SAMPLE — full analytics record (every metric field + id linkage)")
    print("=" * 72)
    profile = scope_res["profile"]
    pid = str(profile.get("customer_profile_id"))
    records = scope_res["records"]
    print(f"  sampled profile: {pid} [{profile.get('network_type')}] "
          f"name={profile.get('name') or profile.get('native_name')!r}")
    print(f"  stored sprout ids in hand (read-only input): {sprout_ids}")

    if not records:
        print("  Scope profile had 0 posts in window; not printing a record. "
              "(Scope is still confirmed above.)")
    else:
        wanted = set(sprout_ids)
        chosen = next((r for r in records if find_id_linkage(r, wanted)), records[0])
        print(f"\n  page returned {len(records)} record(s); one in full:")
        print("-" * 72)
        print(json.dumps(chosen, indent=2, ensure_ascii=False, default=str))
        print("-" * 72)
        metrics_obj = chosen.get("metrics") if isinstance(chosen, dict) else None
        if isinstance(metrics_obj, dict):
            print("  metric fields on this record (network-dependent):")
            for k in sorted(metrics_obj):
                print(f"      {k} = {metrics_obj[k]}")
        link = find_id_linkage(chosen, wanted)
        if link:
            print(f"\n  ID LINKAGE: this record carries our stored id at {link}")

    # Definitive linkage test: does our stored sprout_post_id == the analytics guid?
    print("\n  --- linkage test: is posts.sprout_post_id the analytics `guid`? ---")
    test_id = sprout_ids[0]
    res = analytics(pid, ["lifetime.impressions"], date_range(120),
                    extra_filters=[f"guid.eq({test_id})"])
    if res["kind"] == "success":
        n = len(res["records"])
        if n:
            print(f"  guid.eq({test_id}) -> {n} record(s): the stored id IS the analytics guid.")
        else:
            print(f"  guid.eq({test_id}) -> 0 records.")
            print("  => posts.sprout_post_id (the Sprout MESSAGE id) is NOT the analytics `guid`.")
            print("     analytics guids look like 'ytvid:<videoId>' / network-native ids.")
            print("     JOIN KEY for the metrics step = `perma_link` (post URL), not the message id.")
    else:
        print(f"  guid.eq test inconclusive: HTTP {res['http']} {_short(res['error'])}")


# --------------------------------------------------------------------------- #
# 4. Networks with data
# --------------------------------------------------------------------------- #
def probe_networks(profiles: list[dict]) -> None:
    print("\n" + "=" * 72)
    print("4. NETWORKS WITH DATA (one representative profile per network)")
    print("=" * 72)
    dfilter = date_range(90)
    # One representative profile per network_type.
    rep: dict[str, dict] = {}
    for p in profiles:
        net = str(p.get("network_type"))
        rep.setdefault(net, p)
    for net, p in sorted(rep.items()):
        pid = str(p.get("customer_profile_id"))
        res = analytics(pid, LIFETIME_METRICS, dfilter)
        if res["kind"] == "success":
            print(f"  {net:12} profile {pid}: {len(res['records'])} post(s) in 90d  "
                  f"[{len(res['used_metrics'])} metrics authorized]")
        else:
            print(f"  {net:12} profile {pid}: {res['kind']} HTTP {res['http']} {_short(res['error'], 60)}")


def main(argv: list[str]) -> int:
    if not TOKEN:
        print("[probe] SPROUT_API_TOKEN empty in .env — cannot probe.", file=sys.stderr)
        return 2

    print(f"Sprout probe (READ-ONLY). Base: {BASE}  customer: {CUSTOMER_ID}")
    print(f"  token: {'***' + TOKEN[-4:] if len(TOKEN) >= 4 else '(unset)'}")

    profiles = probe_metadata()
    scope_res = probe_analytics_scope(profiles)
    if scope_res is None:
        print("\nAnalytics scope not confirmed — stopping before the sample step.")
        print("\nDone. Read-only probe; nothing written.")
        return 0

    sprout_ids = [a for a in argv if a.strip()] or read_sprout_ids_from_db(3) or HARDCODED_FALLBACK_IDS
    probe_sample(scope_res, sprout_ids)
    probe_networks(profiles)

    print("\nDone. Read-only probe; nothing written.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))

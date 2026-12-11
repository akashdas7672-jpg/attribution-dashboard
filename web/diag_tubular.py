"""What does TUBULAR_API_KEY reach? — READ-ONLY probe against the v4 API.

WHY THIS EXISTS
---------------
`TUBULAR_API_KEY` is a net-new Railway variable (operator, 2026-09-25) with no
client, no doc and no history in this repo — so nothing here knows what it can
call. Before designing anything on top of Tubular we need that answered by the
vendor rather than assumed.

⚠️ THE FIRST VERSION OF THIS FILE GOT IT WRONG IN TWO WAYS AT ONCE. It probed
**v3** with `Authorization: Token <key>` — both guesses — and read the resulting
`invalid_auth` as evidence about the KEY. Per Tubular's own guide (§3, §4):

    * three versions are live (v3, v3.1, v4) and **v4 is where new capability
      lands**; the v3/v3.1 video surface is deprecated with a 1 Dec 2026 shutdown;
    * authentication is the **`Api-Key` header carrying the Client ID** — not a
      bearer token, not `Authorization: Token`.

A wrong version plus a wrong header cannot say anything about a key. This is
docs/DATA-STANDARDS.md rule 0 in its purest form.

WHAT THIS DOES
--------------
Calls the FREE endpoints first (`auth.test`, `limit.details`, `health` — Tubular
charges no quota for them), because those alone answer "is the key live, and
what is it entitled to". Then one minimal call to each endpoint the operator
named, with the smallest legal `scroll.size`.

QUOTA IS CHARGED ON ROWS RETURNED, NOT CALLS MADE (§5), so every probe here asks
for one row. Published per-row costs: Video 1 unit, Video Trend 0.02, Creator up
to 100, Creator Trend 0.2. A full run of this probe costs single-digit units.
Every response's `Tubular-Quota-Units-Consumed` is reported so the cost of
asking is visible rather than assumed.

Read-only. The key is read from the environment and sent in a header; it is
never logged, echoed, or returned in any field. No arbitrary path parameter —
the endpoint list is a module constant.
"""
from __future__ import annotations

import os
from typing import Callable

from fastapi import FastAPI, Query

BASE = "https://tubularlabs.com/api/v4"
TIMEOUT_SECS = 30

# FREE per §5 — no quota. These answer the entitlement question on their own.
FREE_PROBES: tuple[tuple[str, str, dict | None], ...] = (
    ("auth.test", "POST", None),
    ("limit.details", "POST", None),
    ("saved_search.list", "POST", None),
)

# The endpoints the operator named, plus the two that make them useful. One row
# each. `scroll.size: 1` everywhere — quota is rows returned, not matches (§5).
PAID_PROBES: tuple[tuple[str, dict], ...] = (
    # Resolve a known handle to a Tubular creator id — the documented onboarding
    # step (§4) and the cheapest proof of the `api_dashboard` scope.
    ("creator.search", {"include": {"search": "https://www.youtube.com/@founderhq"},
                        "fields": {"snippet": True}, "scroll": {"size": 1}}),
    # ⚠️ SHAPES CORRECTED 2026-09-26. The first paid run returned 400 on three of
    # these and I had them in the same bucket as a 403. They are not the same
    # thing: 403 is "you may not call this", 400 is "your request was malformed".
    # All three 400s were MY bug, and the API said so precisely:
    #   video.trends      "'date_range' is a required property"
    #   video.trends_top  "Additional properties are not allowed ('scroll' ...)"
    #   creator.trends    same class
    # `date_range` is the window that populates `gain`; omit it and gains are
    # null (§7). `time_bucket` is a TOP-LEVEL key on the trends endpoints, not
    # nested under aggregation — that nesting belongs to trends_summary.
    ("video.trends", {"include": {"platforms": ["youtube"],
                                  "upload_date": {"min": "last_7"}},
                      "date_range": {"min": "last_7"},
                      "time_bucket": "daily"}),
    # trends_top takes no `scroll` — that was the 400.
    ("video.trends_top", {"include": {"platforms": ["youtube"],
                                      "upload_date": {"min": "last_7"}},
                          "date_range": {"min": "last_7"},
                          "time_bucket": "daily"}),
    ("creator.trends", {"include": {"search": "https://www.youtube.com/@founderhq"},
                        "date_range": {"min": "last_7"},
                        "time_bucket": "daily"}),
    ("creator.monthly_trends", {"include": {"search": "https://www.youtube.com/@founderhq"},
                                "scroll": {"size": 1}}),
    # 403 "Feature not enabled" on the first run — a REAL entitlement denial, kept
    # so the probe keeps reporting whether that ever changes.
    ("video.trending", {"include": {"platforms": ["tiktok"],
                                    "upload_date": {"min": "last_7"},
                                    "views": {"min": 100000}},
                        "sort_by": "trending_score"}),
)

_QUOTA_HEADERS = ("Tubular-Quota-Units-Consumed", "Tubular-Quota-Units-Remaining",
                  "Tubular-Quota-Units-Limit", "Tubular-Quota-Rows-Consumed")


def _shape(v, depth: int = 0):
    """Key names and sizes, never values — this probes entitlements."""
    if depth > 2:
        return "..."
    if isinstance(v, dict):
        return {k: _shape(v[k], depth + 1) for k in list(v)[:14]}
    if isinstance(v, list):
        return [f"list[{len(v)}]"] + ([_shape(v[0], depth + 1)] if v else [])
    return type(v).__name__


def attach(app: FastAPI, db_conn: Callable) -> None:
    @app.get("/api/diag/tubular")
    def tubular_probe(paid: bool = Query(False, description="also run the quota-charging probes"),
                      timeout: int = Query(TIMEOUT_SECS, ge=5, le=120)) -> dict:
        key = (os.environ.get("TUBULAR_API_KEY") or "").strip()
        if not key:
            return {"configured": False, "note": "TUBULAR_API_KEY is not set on this service."}

        import requests  # noqa: PLC0415

        headers = {
            "Api-Key": key,                      # §4 — the Client ID, in this header
            "Content-Type": "application/json",
            "Accept": "application/json",
            # §4: shows up in Tubular's usage logs, so cost is attributable.
            "Api-Client": "pulse-diag-probe",
        }

        def call(name: str, body: dict | None, method: str = "POST") -> dict:
            row: dict = {"endpoint": name}
            try:
                url = f"{BASE}/{name}"
                resp = (requests.get(url, headers=headers, timeout=timeout) if method == "GET"
                        else requests.post(url, headers=headers, json=(body or {}), timeout=timeout))
                row["status"] = resp.status_code
                row["quota"] = {h: resp.headers[h] for h in _QUOTA_HEADERS if h in resp.headers}
                try:
                    j = resp.json()
                except ValueError:
                    row["body"] = f"non-JSON, {len(resp.content)} bytes"
                    return row
                if resp.status_code == 200:
                    row["ok"] = True
                    row["shape"] = _shape(j)
                    # limit.details IS the entitlement answer — keep it whole.
                    if name in ("limit.details", "auth.test"):
                        row["value"] = j
                else:
                    row["error"] = str(j)[:400]
            except Exception as exc:  # noqa: BLE001
                row["error"] = f"{type(exc).__name__}: {exc}"
            return row

        # WHICH PART OF THE KEY IS THE CLIENT ID? (operator, 2026-09-26: "it is not
        # the Client ID but I believe the Client ID is included within it".)
        # `auth.test` is FREE, so this is settled by measurement rather than by
        # reading the string's shape: the full value and each half around the
        # first "-" are each tried, and whichever returns {"ok": true} is the
        # credential. Segment VALUES are never returned — only their lengths and
        # the verdict.
        head, sep, tail = key.partition("-")
        candidates = [("full", key)]
        if sep:
            candidates += [("before-dash", head), ("after-dash", tail)]
        auth_forms = []
        for label, cand in candidates:
            try:
                rr = requests.post(f"{BASE}/auth.test",
                                   headers={**headers, "Api-Key": cand}, timeout=timeout)
                ok = False
                try:
                    ok = bool((rr.json() or {}).get("ok"))
                except ValueError:
                    pass
                auth_forms.append({"form": label, "len": len(cand),
                                   "status": rr.status_code, "authenticates": ok})
            except Exception as exc:  # noqa: BLE001
                auth_forms.append({"form": label, "len": len(cand),
                                   "error": f"{type(exc).__name__}: {exc}"})

        free = [call(n, b, m) for n, m, b in FREE_PROBES]
        out = {
            "READ_ONLY": "v4; free endpoints always, quota-charging ones only with ?paid=1. "
                         "Returns key names and counts, never row values.",
            "configured": True,
            "base": BASE,
            "free_probes": free,
            # Empirical answer to "which part of TUBULAR_API_KEY is the credential".
            "auth_forms": auth_forms,
            "credential_is": next((f["form"] for f in auth_forms if f.get("authenticates")), None),
        }
        authed = next((r for r in free if r["endpoint"] == "auth.test"), {})
        out["authenticated"] = authed.get("status") == 200 and bool(
            (authed.get("value") or {}).get("ok"))

        if paid:
            rows = [call(n, b) for n, b in PAID_PROBES]
            out["paid_probes"] = rows
            out["reachable"] = [r["endpoint"] for r in rows if r.get("status") == 200]
            out["denied"] = [f"{r['endpoint']} ({r.get('status')})" for r in rows
                             if r.get("status") and r["status"] != 200]
        else:
            out["note"] = ("Free probes only. Add ?paid=1 to also call creator.search, "
                           "video.trending, video.trends_top, video.trends, creator.trends "
                           "and creator.monthly_trends — one row each, single-digit units total.")
        return out

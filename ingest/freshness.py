"""Grok same-day freshness gate for plays — confirm / veto / enrich, NEVER originate.

WHY THIS EXISTS: the trend feed is once-daily T+1 forever, so "act before it
pops" is bounded by yesterday's snapshot. When a play composes from a
spiking/building trend, ONE bounded Grok Live Search call (xAI Agent Tools
x_search — the pattern validated in the 2026-07-13 xAI recon) asks whether the
trend is still live on X today, stamping the play:
  confirmed — still rising, with cited example X posts
  stale     — already peaked (the play renders demoted, reason shown)
  unchecked — the default; flag off, budget spent, or ANY error. The gate
              degrades, it never blocks — plays ship unchecked.

DISCIPLINE (structural, tested):
  * This module only ever UPDATEs existing play rows — it cannot INSERT a play.
    Plays are born only from the audited matcher pipeline.
  * Everything Grok-derived is PROVISIONAL: discovery + citations, never
    measurement (the recon verdict). The UI labels it so, with the citations.
  * Hard budget: MAX_CALLS_PER_DAY across all plays, counted from the
    play_freshness_calls log; every call is logged with an estimated cost.

Flag: PLAY_FRESHNESS_CHECK_ENABLED (default OFF).
Key: XAI_API_KEY, falling back to TWITTER_API_KEY (the legacy var name on
pulse — an xAI key despite the name; rename pending per the xAI recon).
"""
from __future__ import annotations

import json
import os
import re
import sys
from datetime import datetime, timezone
from typing import List, Optional, Tuple

_FLAG = "PLAY_FRESHNESS_CHECK_ENABLED"
MAX_CALLS_PER_DAY = 10          # hard cap; ~$0.40/day worst case at the est. cost
EST_COST_USD = 0.038            # measured in the xAI recon ($0.005/tool-call + tokens)
_API_URL = "https://api.x.ai/v1/responses"
_MODEL = "grok-4-fast"
_TIMEOUT_S = 25

_X_URL = re.compile(r"https?://(?:x|twitter)\.com/[^\s\"'<>)\]]+", re.I)


def enabled() -> bool:
    return (os.environ.get(_FLAG, "") or "").strip().lower() in ("1", "true", "yes", "on")


def _api_key() -> Optional[str]:
    return (os.environ.get("XAI_API_KEY") or os.environ.get("TWITTER_API_KEY") or None)


def calls_today(conn) -> int:
    today = datetime.now(timezone.utc).date().isoformat()
    try:
        return conn.execute("SELECT COUNT(*) FROM play_freshness_calls "
                            "WHERE called_on = ?", (today,)).fetchone()[0]
    except Exception:  # noqa: BLE001 — table absent on an older DB
        return MAX_CALLS_PER_DAY  # can't count -> can't spend


def _ask_grok(trend_name: str, key: str) -> Tuple[str, str, List[str]]:
    """One bounded Live Search call. Returns (verdict, reason, example_urls).
    Raises on anything unusable — the caller logs and degrades to 'unchecked'."""
    import urllib.request  # noqa: PLC0415 — stdlib, no new dependency

    today = datetime.now(timezone.utc).date().isoformat()
    prompt = (
        f"Today is {today}. Using X search, determine whether the trend "
        f"\"{trend_name}\" is still active or rising on X *today*, or has already "
        f"peaked. Respond with ONLY a JSON object: "
        f'{{"verdict": "confirmed" or "stale", "reason": "<one sentence>", '
        f'"examples": ["<up to 3 X post URLs from today>"]}}'
    )
    body = json.dumps({
        "model": _MODEL,
        "input": prompt,
        "tools": [{"type": "x_search"}],
    }).encode("utf-8")
    req = urllib.request.Request(
        _API_URL, data=body, method="POST",
        headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=_TIMEOUT_S) as resp:
        payload = json.loads(resp.read().decode("utf-8"))

    text = _output_text(payload)
    # NON-greedy: the verdict object is flat (its only nesting is an array), so
    # the first {...} is the JSON — greedy matching would swallow through any
    # trailing prose that happens to contain a brace and corrupt a good verdict.
    m = re.search(r"\{.*?\}", text, re.S)
    if not m:
        raise ValueError(f"no JSON in Grok output: {text[:120]!r}")
    obj = json.loads(m.group(0))
    verdict = (obj.get("verdict") or "").strip().lower()
    if verdict not in ("confirmed", "stale"):
        raise ValueError(f"unusable verdict {verdict!r}")
    examples = [u for u in (obj.get("examples") or []) if _X_URL.match(str(u))][:3]
    # Citations from the response envelope count too — Grok's x_search returns
    # real permalinks; keep whichever surface provided them.
    if not examples:
        examples = _X_URL.findall(json.dumps(payload))[:3]
    return verdict, str(obj.get("reason") or "")[:280], examples


def _output_text(payload: dict) -> str:
    """The assistant text out of an Agent-Tools /v1/responses envelope,
    defensively — the shape has shifted between xAI releases."""
    for item in payload.get("output") or []:
        for part in item.get("content") or []:
            if isinstance(part, dict) and part.get("text"):
                return str(part["text"])
    return str(payload.get("output_text") or "")


def _our_post_ids(conn, urls: List[str]) -> dict:
    """Map cited X URLs to our own posts where the status id matches
    posts.native_post_id — 'this citation is one of OUR posts' is a stronger
    receipt than a bare link."""
    out = {}
    for u in urls:
        m = re.search(r"/status(?:es)?/(\d+)", u)
        if not m:
            continue
        row = conn.execute(
            "SELECT post_id FROM posts WHERE platform='x' AND native_post_id=?",
            (m.group(1),)).fetchone()
        if row:
            out[u] = row["post_id"]
    return out


def check_plays(conn) -> dict:
    """Stamp freshness on FRESH, still-unchecked plays whose momentum qualifies
    for act-now (spiking/building — the only plays where same-day matters).

    The eligible set is derived FROM THE PLAYS TABLE, not from whatever the
    composer touched this pass — so a play whose earlier check errored (still
    'unchecked') is retried on the next run while budget remains, and an
    incremental composer can never silently starve the gate.
    Budgeted, logged, and quiet: any failure leaves the play 'unchecked'."""
    from ingest.plays import ACT_NOW_MOMENTUM  # noqa: PLC0415

    tally = {"checked": 0, "confirmed": 0, "stale": 0, "skipped": 0, "errors": 0}
    if not enabled():
        return tally
    marks = ",".join("?" for _ in ACT_NOW_MOMENTUM)
    eligible = conn.execute(
        f"SELECT trend_id, report_date, trend_name FROM plays "
        f"WHERE status='fresh' AND freshness='unchecked' "
        f"  AND LOWER(TRIM(COALESCE(momentum,''))) IN ({marks}) "
        f"ORDER BY score DESC, report_date DESC", tuple(ACT_NOW_MOMENTUM)).fetchall()
    if not eligible:
        return tally
    key = _api_key()
    if not key:
        print("[freshness] flag on but no XAI_API_KEY/TWITTER_API_KEY — "
              "plays ship unchecked.", file=sys.stderr)
        tally["skipped"] = len(eligible)
        return tally

    now = datetime.now(timezone.utc)
    spent = calls_today(conn)   # counted once; incremented locally per logged call
    for row in eligible:
        trend_id, report_date = row["trend_id"], row["report_date"]
        if spent >= MAX_CALLS_PER_DAY:
            print(f"[freshness] daily budget ({MAX_CALLS_PER_DAY}) spent — "
                  "remaining plays ship unchecked.", file=sys.stderr)
            tally["skipped"] += 1
            continue

        verdict = reason = None
        examples: List[str] = []
        err = None
        try:
            verdict, reason, examples = _ask_grok(row["trend_name"] or trend_id, key)
        except Exception as exc:  # noqa: BLE001 — degrade, never block
            err = f"{type(exc).__name__}: {exc}"[:280]
            tally["errors"] += 1

        conn.execute(
            "INSERT INTO play_freshness_calls "
            "(called_at, called_on, trend_id, report_date, verdict, cost_usd, error) "
            "VALUES (?,?,?,?,?,?,?)",
            (now.isoformat(), now.date().isoformat(), trend_id, report_date,
             verdict, EST_COST_USD, err))
        spent += 1

        if verdict:
            evidence = {
                "provisional": True,
                "source": "grok-live-search",
                "reason": reason,
                "examples": examples,
                "our_posts": _our_post_ids(conn, examples),
            }
            conn.execute(
                "UPDATE plays SET freshness=?, freshness_checked_at=?, "
                "freshness_evidence=? WHERE trend_id=? AND report_date=?",
                (verdict, now.isoformat(), json.dumps(evidence, ensure_ascii=False),
                 trend_id, report_date))
            tally["checked"] += 1
            tally[verdict] += 1
    conn.commit()
    return tally

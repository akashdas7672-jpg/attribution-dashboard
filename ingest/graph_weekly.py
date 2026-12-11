"""Weekly ACCOUNT-level uniques from the Meta Graph -> profile_weekly_insights.

The deck's account-basis figures (W27 numbers-QA item 9) need two numbers no daily pull
can provide, because uniques cannot be summed across days:

  * reach            — Graph metric `reach`, period=week: trailing-7-day unique accounts
                       reached. The value whose end_time date equals a Sun–Sat week's
                       SATURDAY is exactly that week's unique reach — verified against the
                       team's manual table (W26 = 9,062,242, digit-exact).
  * accounts_engaged — Graph rejects period=week for this metric, so the stored figure is
                       the RANGE TOTAL of daily uniques (metric_type=total_value,
                       since=week_start, until=week_end+1). That is ALSO exactly what the
                       team's manual "Accounts Engaged" row is — verified digit-exact on
                       W24/W25/W26 (751,197 / 684,376 / 677,122).

READ-ONLY against the Graph; writes only our own SQLite (profile_weekly_insights, keyed by
the Sprout profile id so the deck joins it via MAIN_PROFILE_BY_PLATFORM). Honest no-op
(rc=0) when META_SYSTEM_USER_TOKEN is absent — the hosted-style Graph degrade: local decks
then blank the Graph-only figures rather than fabricating them.

v1 scope: the flagship Instagram account (FB account-level reach is a later decision — its
post-level actuals already ride A.I.R.). The IG business-account id is discovered once via
/me/accounts (matching IG_USERNAME) and can be pinned with META_IG_USER_ID to skip the
lookup.

Run:
    python -m ingest.graph_weekly                 # last 14 complete Sun–Sat weeks
    python -m ingest.graph_weekly --weeks 20      # deeper backfill
"""
from __future__ import annotations

import argparse
import os
import sys
from datetime import date, datetime, timedelta, timezone
from typing import Optional

import requests

from db import db

GRAPH = "https://graph.facebook.com/v23.0"
SOURCE_SYSTEM = "meta_graph"
DEFAULT_WEEKS = 14           # covers the 10-week trend window + margin
IG_USERNAME = "founderhq"      # the flagship account (slide-1/8 profile)
# The Sprout profile id the row is keyed by — MUST match web/deck.py
# MAIN_PROFILE_BY_PLATFORM["instagram"] so the deck's join finds it.
IG_SPROUT_PROFILE_ID = "7540728"


# --- Sun–Sat week helpers (the team convention; single definition lives in web/deck.py —
# --- duplicated minimally here because ingest modules do not import web.*) ---------------
def _week_start(d: date) -> date:
    return d - timedelta(days=(d.weekday() + 1) % 7)   # the Sunday on/before d


def _last_complete_weeks(today: date, n: int) -> list[tuple[str, str]]:
    """[(sunday, saturday)] for the n most recent COMPLETE Sun–Sat weeks, newest first."""
    cur_start = _week_start(today)
    out = []
    for i in range(1, n + 1):
        s = cur_start - timedelta(weeks=i)
        out.append((s.isoformat(), (s + timedelta(days=6)).isoformat()))
    return out


# --------------------------------------------------------------------------- #
def _get(path: str, token: str, **params) -> dict:
    resp = requests.get(f"{GRAPH}/{path}", params={"access_token": token, **params}, timeout=30)
    data = resp.json() if resp.content else {}
    if "error" in data:
        raise RuntimeError(f"Graph {path}: {data['error'].get('message', resp.status_code)}")
    resp.raise_for_status()
    return data


def _ig_user_id(token: str) -> Optional[str]:
    """The flagship IG business-account id: META_IG_USER_ID override, else discovered via
    /me/accounts (paged) by username match. None (with a stderr note) when undiscoverable."""
    pinned = (os.environ.get("META_IG_USER_ID") or "").strip()
    if pinned:
        return pinned
    after = None
    while True:
        params = {"fields": "instagram_business_account{id,username}", "limit": "100"}
        if after:
            params["after"] = after
        data = _get("me/accounts", token, **params)
        for page in data.get("data", []):
            ig = page.get("instagram_business_account") or {}
            if (ig.get("username") or "").lower() == IG_USERNAME:
                return str(ig["id"])
        after = ((data.get("paging") or {}).get("cursors") or {}).get("after")
        if not after:
            return None


def _weekly_reach(token: str, ig_id: str, weeks: list[tuple[str, str]]) -> dict[str, int]:
    """{week_end: unique reach} via period=week, chunked under Graph's 30-day since..until cap
    ("There cannot be more than 30 days between since and until" — hit at 14-week backfill).
    The value whose end_time DATE equals the week's Saturday is that Sun–Sat week."""
    want = {end for _s, end in weeks}
    out: dict[str, int] = {}
    ends = sorted(end for _s, end in weeks)
    lo = date.fromisoformat(ends[0]) - timedelta(days=1)
    hi = date.fromisoformat(ends[-1]) + timedelta(days=2)
    step = timedelta(days=28)
    a = lo
    while a < hi:
        b = min(a + step, hi)
        data = _get(f"{ig_id}/insights", token, metric="reach", period="week",
                    since=a.isoformat(), until=b.isoformat())
        for v in (data.get("data") or [{}])[0].get("values", []):
            day = (v.get("end_time") or "")[:10]
            if day in want and v.get("value") is not None:
                out[day] = int(v["value"])
        a = b
    return out


def _weekly_totals(token: str, ig_id: str, start: str, end: str) -> dict[str, Optional[int]]:
    """The week's RANGE TOTALS in one call (until is exclusive, so week_end + 1):
    accounts_engaged (sum of daily uniques — Graph offers no weekly-unique for it) and
    total_interactions (digit-matches the team's manual "Content Interactions" on settled
    weeks, within 0.03% on W24-W26)."""
    until = (date.fromisoformat(end) + timedelta(days=1)).isoformat()
    data = _get(f"{ig_id}/insights", token, metric="accounts_engaged,total_interactions",
                metric_type="total_value", period="day", since=start, until=until)
    out: dict[str, Optional[int]] = {"accounts_engaged": None, "total_interactions": None}
    for block in data.get("data") or []:
        v = (block.get("total_value") or {}).get("value")
        if block.get("name") in out and v is not None:
            out[block["name"]] = int(v)
    return out


def _upsert(conn, row: dict) -> None:
    conn.execute(
        """
        INSERT INTO profile_weekly_insights (profile_id, week_start, source_system, week_end,
            platform, reach, accounts_engaged, total_interactions, captured_at)
        VALUES (:profile_id, :week_start, :source_system, :week_end,
            :platform, :reach, :accounts_engaged, :total_interactions, :captured_at)
        ON CONFLICT(profile_id, week_start, source_system) DO UPDATE SET
            week_end           = excluded.week_end,
            platform           = excluded.platform,
            reach              = COALESCE(excluded.reach, profile_weekly_insights.reach),
            accounts_engaged   = COALESCE(excluded.accounts_engaged,
                                          profile_weekly_insights.accounts_engaged),
            total_interactions = COALESCE(excluded.total_interactions,
                                          profile_weekly_insights.total_interactions),
            captured_at        = excluded.captured_at
        """,
        row,
    )


def run(weeks: int = DEFAULT_WEEKS, dry_run: bool = False) -> int:
    token = (os.environ.get("META_SYSTEM_USER_TOKEN") or "").strip()
    if not token:
        print("[graph_weekly] META_SYSTEM_USER_TOKEN not set — skipping (weekly account "
              "uniques stay absent; the deck blanks those figures honestly).")
        return 0
    try:
        ig_id = _ig_user_id(token)
    except Exception as exc:  # noqa: BLE001 — discovery failure must not fail the sync
        print(f"[graph_weekly] IG account discovery failed: {exc}", file=sys.stderr)
        return 0
    if not ig_id:
        print(f"[graph_weekly] no IG business account named @{IG_USERNAME} reachable by this "
              "token — skipping.", file=sys.stderr)
        return 0

    today = datetime.now(timezone.utc).date()
    targets = _last_complete_weeks(today, weeks)
    try:
        reach_by_end = _weekly_reach(token, ig_id, targets)
    except Exception as exc:  # noqa: BLE001
        print(f"[graph_weekly] weekly reach fetch failed: {exc}", file=sys.stderr)
        reach_by_end = {}

    now_iso = datetime.now(timezone.utc).isoformat(timespec="seconds")
    written = engaged_ok = reach_ok = 0
    conn = None
    if not dry_run:
        db.init_db()
        conn = db.get_connection()
    try:
        for start, end in targets:
            reach = reach_by_end.get(end)
            try:
                totals = _weekly_totals(token, ig_id, start, end)
            except Exception as exc:  # noqa: BLE001 — one week's miss never kills the run
                print(f"[graph_weekly] totals fetch failed for {start}: {exc}", file=sys.stderr)
                totals = {"accounts_engaged": None, "total_interactions": None}
            engaged = totals["accounts_engaged"]
            if reach is None and engaged is None and totals["total_interactions"] is None:
                continue
            reach_ok += reach is not None
            engaged_ok += engaged is not None
            row = {"profile_id": IG_SPROUT_PROFILE_ID, "week_start": start,
                   "source_system": SOURCE_SYSTEM, "week_end": end, "platform": "instagram",
                   "reach": reach, "accounts_engaged": engaged,
                   "total_interactions": totals["total_interactions"], "captured_at": now_iso}
            if dry_run:
                print(f"  DRY {start}..{end} reach={reach} engaged={engaged}")
            else:
                _upsert(conn, row)
            written += 1
        if conn is not None:
            conn.commit()
    finally:
        if conn is not None:
            conn.close()
    print(f"[graph_weekly] {'would write' if dry_run else 'wrote'} {written} week-row(s) "
          f"(reach on {reach_ok}, engaged on {engaged_ok}) for @{IG_USERNAME}.")
    return 0


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Weekly IG account uniques (reach / accounts_engaged) "
                                                 "from the Meta Graph into profile_weekly_insights.")
    parser.add_argument("--weeks", type=int, default=DEFAULT_WEEKS,
                        help=f"How many complete Sun–Sat weeks back (default {DEFAULT_WEEKS}).")
    parser.add_argument("--dry-run", action="store_true", help="Print rows; write nothing.")
    args = parser.parse_args(argv)
    return run(weeks=args.weeks, dry_run=args.dry_run)


if __name__ == "__main__":
    raise SystemExit(main())

"""Pull DAILY follower snapshots from Sprout /analytics/profiles -> profile_metrics.

READ-ONLY against Sprout. Writes only the local SQLite DB (profile_metrics). Powers the
weekly deck's slide-1 total followers + slide-8 WoW Followers %.

Confirmed API shape (recon 2026-06-29, see scripts):
  - POST /v1/{customer}/analytics/profiles (a READ; filters in the body).
  - DATE RANGE syntax is `reporting_period.in(START...END)` — THREE dots, date-only
    (NOTE: analytics/posts uses `created_time.in(START..END)`, two dots — different!).
  - dimensions ["customer_profile_id", "reporting_period.by(day)"] -> one row PER DAY:
      {"dimensions": {"customer_profile_id": 7540728,
                      "reporting_period.by(day)": "2026-06-08"},
       "metrics": {"lifetime_snapshot.followers_count": 11682482,
                   "net_follower_growth": 3273}}
  - followers_count is a cumulative daily snapshot (present on every network).
  - net_follower_growth is the day's net — NULL on YouTube (it doesn't report it); the deck
    uses the followers_count snapshot diff, so a null net growth never blocks the WoW %.

Profiles: data/sprout_profiles.csv (reused via ingest.sprout). ALL profiles are pulled.
Backfill once with --days 90 to seed history (Sprout honors the range), then the daily
sync appends recent days (idempotent: PK (profile_id, captured_at, source_system)).

Usage:
  python -m ingest.sprout_profiles --dry-run               # per-profile summary, write nothing
  python -m ingest.sprout_profiles --days 90               # backfill ~90 days of history
  python -m ingest.sprout_profiles                          # default lookback, write
"""
from __future__ import annotations

import argparse
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional

import requests

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from db import db  # noqa: E402
from ingest import sprout  # noqa: E402  (reuse config, profiles CSV, platform map, _num)

SOURCE_SYSTEM = "sprout"
# 100-day lookback: every sync re-covers the deck's 10-week trend window (+ margin), so the
# account-level daily columns backfill continuously (idempotent day-keyed upserts).
DEFAULT_DAYS = 100
# followers snapshot/net + ACCOUNT-level daily activity: impressions (== the account's total
# daily views incl. Stories on IG — the weekly sum reproduced the team's manual "Views" to
# 0.001% in the W27 numbers-QA) and engagements (daily interactions).
PROFILE_METRICS = ["net_follower_growth", "lifetime_snapshot.followers_count",
                   "impressions", "engagements"]
DIMENSIONS = ["customer_profile_id", "reporting_period.by(day)"]


def _date_filter(start: str, end: str) -> str:
    # THREE dots, date-only — the profiles endpoint's range syntax (NOT posts' two-dot form).
    return f"reporting_period.in({start}...{end})"


BASE_METRICS = ["net_follower_growth", "lifetime_snapshot.followers_count"]


def fetch_series(client: "sprout.SproutClient", customer_id: str, profile_id: str,
                 start: str, end: str) -> list[dict]:
    """The daily rows for one profile over [start, end]. Raises on a non-200 (the caller
    records the profile as failed and keeps going). The IG probe showed this endpoint OMITS
    unknown metrics rather than rejecting them, but defensively: if a network DOES reject the
    account-activity metrics, retry once with the followers-only base set so a new column can
    never break the followers history that slide 1/8 depend on."""
    def _fetch(metrics: list) -> "requests.Response":
        body = {
            "filters": [f"customer_profile_id.eq({profile_id})", _date_filter(start, end)],
            "metrics": metrics,
            "dimensions": DIMENSIONS,
        }
        return client._post(f"/{customer_id}/analytics/profiles", body)  # reuse auth + 429 retry

    resp = _fetch(PROFILE_METRICS)
    if resp.status_code != 200 and PROFILE_METRICS != BASE_METRICS:
        resp = _fetch(BASE_METRICS)   # degrade: keep followers even if activity metrics reject
    if resp.status_code != 200:
        raise RuntimeError(f"HTTP {resp.status_code}: {(resp.text or '')[:160]}")
    try:
        data = resp.json()
    except ValueError as exc:
        raise RuntimeError(f"non-json 200 body: {exc}")
    return [r for r in (data.get("data") or []) if isinstance(r, dict)]


def build_row(record: dict, profile: dict) -> Optional[dict[str, Any]]:
    """One daily analytics record -> a profile_metrics row, or None if it has no day."""
    dims = record.get("dimensions") or {}
    metrics = record.get("metrics") or {}
    day = (dims.get("reporting_period.by(day)") or "")[:10] or None
    if not day:
        return None
    fc = sprout._num(metrics.get("lifetime_snapshot.followers_count"))
    ng = sprout._num(metrics.get("net_follower_growth"))
    im = sprout._num(metrics.get("impressions"))
    en = sprout._num(metrics.get("engagements"))
    return {
        "profile_id": str(profile["id"]),
        "captured_at": day,
        "source_system": SOURCE_SYSTEM,
        "platform": sprout.platform_for(profile.get("network")),
        "handle": profile.get("name") or None,
        "followers_count": int(fc) if fc is not None else None,
        "net_follower_growth": int(ng) if ng is not None else None,
        "impressions": int(im) if im is not None else None,
        "engagements": int(en) if en is not None else None,
    }


def _upsert(conn, row: dict) -> None:
    conn.execute(
        """
        INSERT INTO profile_metrics (profile_id, captured_at, source_system, platform, handle,
            followers_count, net_follower_growth, impressions, engagements)
        VALUES (:profile_id, :captured_at, :source_system, :platform, :handle,
            :followers_count, :net_follower_growth, :impressions, :engagements)
        ON CONFLICT(profile_id, captured_at, source_system) DO UPDATE SET
            platform            = excluded.platform,
            handle              = excluded.handle,
            followers_count     = excluded.followers_count,
            net_follower_growth = excluded.net_follower_growth,
            impressions         = excluded.impressions,
            engagements         = excluded.engagements
        """,
        row,
    )


def run(days: int = DEFAULT_DAYS, dry_run: bool = False,
        limit_profiles: Optional[int] = None,
        csv_path: str = sprout.DEFAULT_PROFILES_CSV,
        client: Optional["sprout.SproutClient"] = None,
        profiles: Optional[list[dict]] = None) -> int:
    cfg = sprout.load_config()
    if client is None:
        client = sprout.SproutClient(cfg["token"], cfg["customer_id"])
    if profiles is None:
        profiles = sprout.load_profiles(csv_path)
    if limit_profiles is not None:
        profiles = profiles[:limit_profiles]

    end = datetime.now(timezone.utc).date()
    start = end - timedelta(days=days)
    s_iso, e_iso = start.isoformat(), end.isoformat()
    print(f"{'DRY-RUN: ' if dry_run else ''}Sprout profiles over {days}d "
          f"({s_iso}...{e_iso}) for {len(profiles)} profile(s); customer {cfg['customer_id']}.")

    conn = None
    if not dry_run:
        db.init_db()
        conn = db.get_connection()

    ok = failed = total_rows = 0
    try:
        for profile in profiles:
            try:
                records = fetch_series(client, cfg["customer_id"], profile["id"], s_iso, e_iso)
            except (RuntimeError, requests.RequestException) as exc:
                failed += 1
                print(f"  [{profile['network']}] {profile['id']} {profile['name'][:28]:28} "
                      f"— FETCH ERROR: {exc}", file=sys.stderr)
                continue
            rows = [r for r in (build_row(rec, profile) for rec in records) if r]
            latest = rows[-1] if rows else None
            ok += 1
            total_rows += len(rows)
            if dry_run:
                fc = latest["followers_count"] if latest else None
                ng = latest["net_follower_growth"] if latest else None
                print(f"  [{profile['network']:20}] {profile['id']} {(profile['name'] or '')[:24]:24} "
                      f"days={len(rows):>3} latest_followers={fc!r} latest_net_growth={ng!r}")
            else:
                for row in rows:
                    _upsert(conn, row)
        if conn is not None:
            conn.commit()
    finally:
        if conn is not None:
            conn.close()

    verb = "would write" if dry_run else "wrote"
    print("\n" + "=" * 64)
    print(f"SUMMARY ({'dry-run' if dry_run else 'write'})")
    print(f"  profiles processed   : {ok} ok, {failed} failed")
    print(f"  {verb} daily rows     : {total_rows}")
    print("=" * 64)
    return 0


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Ingest Sprout daily follower snapshots into profile_metrics (read-only against Sprout)."
    )
    parser.add_argument("--days", type=int, default=DEFAULT_DAYS, help="Lookback window in days (default 30; use 90 to backfill).")
    parser.add_argument("--dry-run", action="store_true", help="Print per-profile summaries; touch no DB.")
    parser.add_argument("--limit-profiles", type=int, default=None, help="Only process the first N profiles.")
    parser.add_argument("--csv", default=sprout.DEFAULT_PROFILES_CSV, help="Path to the profiles CSV.")
    args = parser.parse_args(argv)
    try:
        return run(days=args.days, dry_run=args.dry_run,
                   limit_profiles=args.limit_profiles, csv_path=args.csv)
    except sprout.ConfigError as exc:
        print(f"[sprout_profiles] {exc}", file=sys.stderr)
        return 2
    except requests.HTTPError as exc:
        print(f"[sprout_profiles] Sprout API error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

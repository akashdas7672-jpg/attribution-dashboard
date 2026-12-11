"""One-off backfill of posts.content_category from Sprout — writes EXACTLY one column.

WHY THIS EXISTS RATHER THAN "just widen the daily pull":
  The hosted daily job is `sprout.run()` with the 90-day default (web/syncjob.py), so it
  organically fills content_category only for posts published inside that rolling window
  — 755 of the 1,070 LinkedIn posts on 2026-07-27. The other 315 are older than 90 days
  and the daily job will NEVER reach them; that shortfall grows by a day every day.
  A wider run of the normal pull WOULD reach them, but `write_plan` also upserts the
  content row, rewrites posts.ingested_at, and appends a post_metrics snapshot for every
  post it sees. This script deliberately does none of that.

WHAT IT WRITES: `UPDATE posts SET content_category = ?` — one column, on rows that
already exist. Nothing else. In particular it NEVER:
  - inserts a posts or content row (a Sprout post absent from our DB is REPORTED, skipped)
  - touches post_metrics (no snapshot day can be created, refreshed, or destroyed)
  - touches ingested_at, published_at, post_format or any other column

IDEMPOTENT + NON-DESTRUCTIVE: the UPDATE is guarded by `AND content_category IS NULL`, so
a re-run is a no-op and an already-populated value is never overwritten — re-running after
a partial/interrupted run simply finishes the remainder.

READ-ONLY against Sprout (POST /analytics/posts is its query endpoint — the same call
ingest/sprout.py already makes). The only thing written is our own SQLite.

Usage:
  ./.venv/bin/python scripts/backfill_content_category.py                 # dry-run
  ./.venv/bin/python scripts/backfill_content_category.py --apply
  ./.venv/bin/python scripts/backfill_content_category.py --network twitter --apply
"""

from __future__ import annotations

import argparse
import sys
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from db import db  # noqa: E402
from ingest import sprout  # noqa: E402

# The LinkedIn corpus starts 2026-03-10; Sprout serves content_category well before that
# (verified back to Jun 2025), so this default covers it with room to spare.
DEFAULT_SINCE = "2026-03-01"


def backfill(
    network: str = "linkedin",
    since: str = DEFAULT_SINCE,
    until: Optional[str] = None,
    apply: bool = False,
    csv_path: str = sprout.DEFAULT_PROFILES_CSV,
    client: Optional[sprout.SproutClient] = None,
    profiles: Optional[list[dict]] = None,
) -> int:
    cfg = sprout.load_config()
    if client is None:
        client = sprout.SproutClient(cfg["token"], cfg["customer_id"])
    if profiles is None:
        profiles = [p for p in sprout.load_profiles(csv_path)
                    if p["network"].strip().lower() == network.strip().lower()]
    if not profiles:
        print(f"[backfill] no profiles with network={network!r} in {csv_path}", file=sys.stderr)
        return 2

    end = datetime.now(timezone.utc) if until is None else datetime.fromisoformat(until).replace(tzinfo=timezone.utc)
    start = datetime.fromisoformat(since).replace(tzinfo=timezone.utc)
    fmt = "%Y-%m-%dT%H:%M:%S"
    date_filter = f"created_time.in({start.strftime(fmt)}..{end.strftime(fmt)})"

    print(f"{'' if apply else 'DRY-RUN: '}content_category backfill — network={network}, "
          f"{len(profiles)} profile(s), {since} .. {end.strftime('%Y-%m-%d')}")

    db.init_db()
    conn = db.get_connection()
    seen = no_category = not_in_db = already_set = updated = failed = 0
    seen_values = Counter()     # everything Sprout served in the window
    landed_values = Counter()   # only the rows this run actually wrote (the honest one)
    unmatched_sample: list[str] = []
    try:
        for profile in profiles:
            try:
                for record in client.iter_profile_posts(
                    profile["id"], sprout.LIFETIME_METRICS, date_filter
                ):
                    # Derive post_id through the REAL mapping so the join key can never
                    # drift from what the ingest wrote. Only two of its outputs are used.
                    plan = sprout.build_plan(record, profile, "1970-01-01T00:00:00+00:00")
                    if not plan["valid"]:
                        continue
                    seen += 1
                    post_id = plan["post_id"]
                    category = plan["post"]["content_category"]
                    if category is None:
                        no_category += 1
                        continue
                    seen_values[category] += 1
                    row = conn.execute(
                        "SELECT content_category FROM posts WHERE post_id = ?", (post_id,)
                    ).fetchone()
                    if row is None:
                        not_in_db += 1
                        if len(unmatched_sample) < 5:
                            unmatched_sample.append(post_id)
                        continue
                    if row["content_category"] is not None:
                        already_set += 1
                        continue
                    if apply:
                        # The IS NULL guard makes this idempotent and non-destructive:
                        # a re-run updates nothing, and an existing value is never lost.
                        cur = conn.execute(
                            "UPDATE posts SET content_category = ? "
                            "WHERE post_id = ? AND content_category IS NULL",
                            (category, post_id),
                        )
                        updated += cur.rowcount
                        if cur.rowcount:
                            landed_values[category] += 1
                    else:
                        updated += 1
                        landed_values[category] += 1
                if apply:
                    conn.commit()
                print(f"  [{profile['network']}] {profile['id']} {profile['name'][:30]:30} "
                      f"seen={seen} updated={updated}")
            except sprout.SproutPageError as exc:
                # One profile's fetch failing must not roll back the profiles already done.
                # Sprout 504s on wide windows are real (seen during the 2026-07-27 local
                # verification), so this path is load-bearing, not theoretical.
                failed += 1
                if apply:
                    conn.commit()
                print(f"  [{profile['network']}] {profile['id']} — FETCH ERROR: {exc}",
                      file=sys.stderr)
    except BaseException:
        conn.rollback()
        raise
    finally:
        conn.close()

    print("\n" + "=" * 64)
    print(f"BACKFILL SUMMARY ({'applied' if apply else 'dry-run'})")
    print(f"  posts seen from Sprout : {seen}")
    print(f"  carrying a category    : {seen - no_category}")
    print(f"  no category served     : {no_category}")
    print(f"  not in our DB (skipped): {not_in_db}" +
          (f"  e.g. {unmatched_sample}" if unmatched_sample else ""))
    print(f"  already had a value    : {already_set}")
    print(f"  {'UPDATED' if apply else 'WOULD UPDATE'}                : {updated}")
    print(f"  values over ALL seen   : {dict(seen_values.most_common())}")
    print(f"  values ON WRITTEN ROWS : {dict(landed_values.most_common())}")
    print("=" * 64)
    if not apply:
        print("Dry-run: nothing was written. Re-run with --apply to write.")
    if failed:
        # A partial apply must NOT look like success to an unattended caller. Whatever
        # committed stays committed; the IS NULL guard makes a re-run resume the rest.
        print(f"PARTIAL: {failed} profile(s) failed to fetch. Rows already written are "
              f"kept — re-run the same command to finish the remainder.", file=sys.stderr)
        return 1
    return 0


def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--network", default="linkedin", help="Sprout network to backfill (default linkedin).")
    ap.add_argument("--since", default=DEFAULT_SINCE, help=f"Window start YYYY-MM-DD (default {DEFAULT_SINCE}).")
    ap.add_argument("--until", default=None, help="Window end YYYY-MM-DD (default: now).")
    ap.add_argument("--apply", action="store_true", help="Write. Without this it is a dry-run.")
    ap.add_argument("--csv", default=sprout.DEFAULT_PROFILES_CSV, help="Path to the profiles CSV.")
    args = ap.parse_args(argv)
    try:
        return backfill(network=args.network, since=args.since, until=args.until,
                        apply=args.apply, csv_path=args.csv)
    except sprout.ConfigError as exc:
        print(f"[backfill] {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())

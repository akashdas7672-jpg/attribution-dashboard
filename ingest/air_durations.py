"""Live-post video duration for posts we ALREADY hold, from A.I.R.

THE GAP THIS CLOSES
-------------------
`ingest/air_posts.py` only INSERTS A.I.R. rows whose post_key we do not already
have — 17,711 of 88,604 in the 2025-01-01 preview. The other 57,262 are
`already_held`: the same real post, arriving from Sprout first. A.I.R. knows the
runtime of many of those, and until now nothing copied it, so
`posts.duration_secs` was populated ONLY on A.I.R.-originated rows.

That made the duration signal cover a slice of the corpus instead of the corpus.
The ticket side (Google Drive, ingest/drive_durations.py) is probed for every
ticket regardless of which corpus its eventual match came from, so the pairing
failed asymmetrically: a ticket with a perfectly good Drive duration scored no
duration bonus purely because its candidate happened to be a Sprout row.

WHY THIS IS NOT PART OF air_posts
---------------------------------
Different verbs and different risk. `air_posts` INSERTS rows and is flag-gated
because it changes the size of the corpus. This UPDATEs one nullable column on
rows that already exist, creates nothing, and cannot affect any count. It follows
the pattern of the other A.I.R. ENRICHMENT ingests (air_meta, air_insights):
no flag, a clean no-op when AIR_DATABASE_URL is unset. One fewer flag is one
fewer thing to drift.

WHAT IT WILL NOT DO
-------------------
  * It never OVERWRITES. `WHERE duration_secs IS NULL` — a value already on the
    row (from air_posts, or a future native probe) wins. This pass can only ever
    fill a hole.
  * It never invents. A.I.R.'s column defaults to 0 ("never populated") and the
    FB/TikTok backfills write -1 ("probe attempted and failed"); both are read as
    NULL by `air_posts.air_duration`, which this module reuses rather than
    re-implementing.
  * It never widens scope. Matching is on `post_key` — the same canonical id the
    dedup index uses — so a row can only be enriched by the A.I.R. record for the
    SAME real post. No handle matching, no fuzzy join, no window.

    Note that this deliberately reaches posts of EVERY tier and portfolio we
    already hold, not just the FounderHQ flagship: air_posts' portfolio filter
    governs what may ENTER the corpus, and a post already in the corpus has
    already passed whatever gate admitted it. Declining to fill its duration
    would not make anything safer, it would only make the signal patchier.

    python -m ingest.air_durations --dry-run
"""
from __future__ import annotations

import argparse
import os
import sys

from db import db
from web import duration as duration_rule
from web.post_key import post_key


def _dsn() -> str:
    return (os.environ.get("AIR_DATABASE_URL") or "").strip()


def _fetch(dsn: str, since: str) -> list:
    """(post_url, duration_seconds) for A.I.R. rows carrying a real duration."""
    import psycopg2  # local import: optional path
    import psycopg2.extras

    conn = psycopg2.connect(dsn, connect_timeout=20)
    try:
        conn.set_session(readonly=True, autocommit=True)
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_name = 'post_performance'"
            )
            have = {r["column_name"] for r in cur.fetchall()}
            if "duration_seconds" not in have:
                # Reported, not raised: A.I.R. dropping the column is a reason to
                # stop enriching, not a reason to fail the whole sync.
                return []
            where = "duration_seconds IS NOT NULL AND duration_seconds > 0 AND post_url IS NOT NULL"
            params: list = []
            if "published_at" in have:
                where += " AND published_at >= %s"
                params.append(since)
            cur.execute(
                f"SELECT post_url, duration_seconds FROM post_performance WHERE {where}",
                params,
            )
            return [dict(r) for r in cur.fetchall()]
    finally:
        conn.close()


def run(since: str = "2025-01-01", dry_run: bool = False) -> dict:
    """Fill posts.duration_secs from A.I.R. where ours is NULL. Never overwrites."""
    stats: dict = {"since": since, "dry_run": dry_run, "air_rows": 0,
                   "keyed": 0, "unkeyable": 0, "matched": 0, "updated": 0,
                   "already_had": 0, "skipped": None}
    dsn = _dsn()
    if not dsn:
        stats["skipped"] = "AIR_DATABASE_URL is not set"
        print("[air_durations] AIR_DATABASE_URL not set — skipping (no-op).")
        return stats

    rows = _fetch(dsn, since)
    stats["air_rows"] = len(rows)
    if not rows:
        stats["skipped"] = "A.I.R. returned no duration-bearing rows"
        print("[air_durations] no duration-bearing A.I.R. rows — nothing to do.")
        return stats

    # key -> seconds. Last writer wins on a collision; A.I.R. rows sharing a
    # post_key are the same real post, so the values agree or the source is
    # inconsistent in a way this pass cannot arbitrate.
    by_key: dict = {}
    for r in rows:
        secs = duration_rule.secs(r.get("duration_seconds"))
        if secs is None:
            continue
        k = post_key(r.get("post_url"))
        if not k:
            stats["unkeyable"] += 1
            continue
        by_key[k] = secs
    stats["keyed"] = len(by_key)
    print(f"[air_durations] {len(rows)} A.I.R. rows -> {len(by_key)} keyed durations "
          f"({stats['unkeyable']} unkeyable)")

    conn = db.get_connection()
    try:
        held = conn.execute(
            "SELECT post_key, post_id, duration_secs FROM posts "
            "WHERE post_key IS NOT NULL"
        ).fetchall()
        todo = []
        for h in held:
            secs = by_key.get(h["post_key"])
            if secs is None:
                continue
            stats["matched"] += 1
            if h["duration_secs"] is not None:
                stats["already_had"] += 1
                continue
            todo.append((secs, h["post_id"]))
        stats["updated"] = len(todo)
        if not dry_run and todo:
            conn.executemany(
                "UPDATE posts SET duration_secs = ? WHERE post_id = ? "
                "AND duration_secs IS NULL",
                todo,
            )
            conn.commit()
    finally:
        conn.close()

    verb = "would fill" if dry_run else "filled"
    print(f"[air_durations] matched {stats['matched']} held post(s); "
          f"{verb} {stats['updated']}; {stats['already_had']} already had one.")
    return stats


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--since", default="2025-01-01")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()
    run(since=args.since, dry_run=args.dry_run)
    return 0


if __name__ == "__main__":
    sys.exit(main())

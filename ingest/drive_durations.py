"""Ticket creative runtime, probed from Google Drive.

WHAT AND WHY
------------
The matcher's strongest non-text signal is duration. A.I.R. carries the LIVE
post's runtime; this supplies the TICKET's, so the two can be compared. Clip
length is close to an identity — A.I.R. weights a ±2s agreement at 0.10 for
FounderHQ (link_posts.py:204, FV_DURATION_TOL_SECS) — and a ticket has no other
way to produce one: the hook is text, the format is a label, but the runtime is
physical and it survives every rewrite of the caption.

It costs one field on a Drive `files.get` we already know how to make. No
download, no transcode: `videoMediaMetadata.durationMillis` is Drive's own probe
of the uploaded media.

NULL IS NOT ZERO, AND THIS MODULE IS WHERE THAT IS DECIDED
----------------------------------------------------------
Drive populates the field only after its own media processing completes, and
only for recognised video mime types. So "absent" is the common case, not the
error case. `drive.parse_duration_millis` already maps zero/negative/unparseable
to None, and `duration_bonus` returns 0.0 for a missing side — the signal can add
confidence to a genuine length match and can never subtract it from anything.

`drive_probed_at` is stamped even when the probe finds nothing. Without it, every
ticket whose asset is a JPEG would be re-probed on every run, forever — the pass
would never converge and Drive would be hit for no information.

BOUNDED BY CONSTRUCTION
-----------------------
Drive is a per-user-quota API and this walks a backlog, so the pass is capped
three ways: MAX_PER_RUN files, REQUEST_DELAY_S between calls, and RECHECK_DAYS
before an already-probed ticket is revisited. A run that hits the cap simply
resumes next sync — there is no state to keep beyond the stamp.

Gated by DRIVE_DURATIONS_ENABLED. Unset -> clean no-op.

    python -m ingest.drive_durations --dry-run
"""
from __future__ import annotations

import argparse
import os
import sys
import time
from datetime import datetime, timedelta, timezone
from typing import Optional

from db import db
from ingest import drive
from web import duration as duration_rule

# Newest-first, because a ticket that just reached `complete` is the one a
# reviewer is about to look at. The backlog can wait a few runs.
#
# 400 is the NIGHTLY default: bounded by design, so a first enable cannot walk a
# whole corpus against a per-user-quota API in one unattended pass. But a one-off
# CATCH-UP is a real operation — after the 2026-09-26 fix the backlog was 2,630
# tickets, which is ~7 nights at this cap, and the duration signal stays starved
# the whole time. DRIVE_DURATIONS_MAX_PER_RUN raises it for that catch-up without
# editing code (and without making the nightly pass unbounded by default).
#
# The ceiling is Drive's, not ours: ~1,000 requests / 100s per user, and
# REQUEST_DELAY_S below already paces well inside it.
MAX_PER_RUN = int(os.environ.get("DRIVE_DURATIONS_MAX_PER_RUN") or "400")
REQUEST_DELAY_S = 0.2
# A probed ticket is not re-probed for this long. Drive metadata for a finished
# upload does not change; the only reason to revisit is a MISS that might now
# have finished processing.
RECHECK_DAYS = 30


def enabled() -> bool:
    return (os.environ.get("DRIVE_DURATIONS_ENABLED") or "").strip().lower() \
        in ("1", "true", "yes", "on")


def _cutoff_iso(days: int) -> str:
    return (datetime.now(timezone.utc) - timedelta(days=days)).isoformat(timespec="seconds")


def pending(conn, limit: int = MAX_PER_RUN, recheck_days: int = RECHECK_DAYS) -> list:
    """Tickets carrying a Drive link that need a probe.

    Skips anything already probed inside the recheck window — INCLUDING misses,
    which is the point: a ticket whose asset is a static image has no duration
    and never will, and retrying it every run is pure quota burn.
    """
    # EVERY PLACE A TICKET'S ASSET CAN LIVE, not just source_drive_url.
    # Measured 2026-09-26 over 1,224 unlinked tickets: 142 carry a resolvable
    # asset FILE id, 16 carry a folder link — but duration was present on ONE.
    # This query used to look only at `source_drive_url LIKE '%drive.google%'`,
    # so a ticket whose asset is a bare file id in primary_asset_file_id or
    # source_drive_file_id was never probed at all. The matcher's own resolver
    # (matcher/suggest_links.asset_file_id) already reads all three; the duration
    # pass covered less than the thing it feeds, which is why the signal looked
    # wired and produced nothing.
    return conn.execute(
        """
        SELECT content_id, source_drive_url, primary_asset_file_id, source_drive_file_id
        FROM content
        WHERE (primary_asset_file_id IS NOT NULL
               OR source_drive_file_id IS NOT NULL
               OR (source_drive_url IS NOT NULL AND source_drive_url LIKE '%drive.google%'))
          AND drive_duration_secs IS NULL
          AND (drive_probed_at IS NULL OR drive_probed_at < ?)
        ORDER BY COALESCE(date_done, created_at) DESC, content_id
        LIMIT ?
        """,
        (_cutoff_iso(recheck_days), limit),
    ).fetchall()


def _bump(d: dict, key: str) -> None:
    d[key] = d.get(key, 0) + 1


def _file_id_for(row) -> tuple[Optional[str], str]:
    """The Drive FILE id to probe, and where it came from.

    Same precedence as matcher/suggest_links.asset_file_id, so the duration pass
    and the matcher can never disagree about which file a ticket's asset IS.
    A FOLDER link resolves to its video child (resolve_folder_asset) — a folder
    has no duration of its own, and 16 of the measured tickets are folder links.
    """
    for col in ("primary_asset_file_id", "source_drive_file_id"):
        try:
            v = (row[col] or "").strip()
        except (KeyError, IndexError):
            v = ""
        if v:
            return v, col
    url = ""
    try:
        url = (row["source_drive_url"] or "").strip()
    except (KeyError, IndexError):
        pass
    if url:
        fid = drive.extract_file_id(url)
        if fid:
            return fid, "url"
    return None, "none"


def _folder_video_child(folder_id: str) -> Optional[str]:
    """The video file inside a Drive FOLDER link, or None. Largest video wins —
    the same rule ingest.backfill_content.classify_asset applies, so the duration
    pass probes the file the matcher treats as the asset."""
    kids = [k for k in drive.list_folder_children(folder_id)
            if str(k.get("mimeType") or "").startswith("video/")]
    if not kids:
        return None
    kids.sort(key=lambda k: int(k.get("size") or 0), reverse=True)
    return kids[0].get("id")


def run(dry_run: bool = False, limit: int = MAX_PER_RUN) -> dict:
    """Probe pending tickets. Returns a stats dict; never raises on a Drive error.

    THE WRITE FLAG GATES WRITES, NOT COUNTING — a dry run reports what it would
    probe without touching Drive or the database, so the size of the backlog is
    knowable before anything is enabled.
    """
    stats: dict = {"dry_run": dry_run, "pending": 0, "probed": 0, "with_duration": 0,
                   "no_duration": 0, "errors": 0, "unresolvable": 0,
                   "folder_resolved": 0, "gone": 0, "by_origin": {}, "by_note": {}, "skipped": None}
    if not dry_run and not enabled():
        stats["skipped"] = "DRIVE_DURATIONS_ENABLED is not set"
        print("[drive_durations] DRIVE_DURATIONS_ENABLED is not set — skipping.")
        return stats
    if not drive.drive_available():
        stats["skipped"] = "Drive is not configured"
        print("[drive_durations] Drive not configured — skipping (no-op).")
        return stats

    conn = db.get_connection()
    try:
        rows = pending(conn, limit)
        stats["pending"] = len(rows)
        print(f"[drive_durations] {len(rows)} ticket(s) to probe (cap {limit})")
        if dry_run:
            return stats

        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        for i, r in enumerate(rows):
            if i:
                time.sleep(REQUEST_DELAY_S)
            fid, origin = _file_id_for(r)
            stats["by_origin"][origin] = stats["by_origin"].get(origin, 0) + 1
            if not fid:
                # Stamped WITH a reason: nothing was asked of Drive, so there is no
                # transient failure to retry, and an unstamped row would be re-walked
                # every run forever without ever producing a request.
                stats["unresolvable"] += 1
                _bump(stats["by_note"], duration_rule.MISS_UNRESOLVABLE)
                conn.execute(
                    "UPDATE content SET drive_probed_at = ?, drive_probe_note = ? "
                    "WHERE content_id = ?",
                    (now, duration_rule.MISS_UNRESOLVABLE, r["content_id"]),
                )
                conn.commit()          # see COMMIT PER ROW below
                continue
            meta = drive.get_file_duration_secs(fid)
            # A FOLDER carries no duration. Resolve it to the video child the
            # matcher would have used, then probe that. The two folder outcomes are
            # recorded SEPARATELY: `folder_no_child` means the resolver found
            # nothing to probe, `folder_child_no_duration` means it resolved and
            # Drive still had no duration — only the first implicates the resolver.
            note = None
            if meta.get("secs") is None and (meta.get("mime") or "").endswith(".folder"):
                child = _folder_video_child(fid)
                if child:
                    stats["folder_resolved"] += 1
                    meta = drive.get_file_duration_secs(child)
                    if meta.get("secs") is None and not meta.get("error"):
                        note = duration_rule.MISS_FOLDER_CHILD_NO_DURATION
                else:
                    note = duration_rule.MISS_FOLDER_NO_CHILD
            stats["probed"] += 1
            if meta.get("error"):
                stats["errors"] += 1
                err = str(meta["error"])
                if duration_rule.http_error_is_permanent(err):
                    # 404/403 is an ANSWER, not a failure to retry: the file is gone
                    # or will never be readable, so it can never produce a duration.
                    # Stamped, so it leaves the pending set. Measured 2026-09-26: 67
                    # of these in one full pass, and 4 rows spun on them for five
                    # consecutive passes doing nothing, because every error was
                    # treated as transient.
                    _bump(stats["by_note"], duration_rule.MISS_HTTP_GONE)
                    stats["gone"] += 1
                    conn.execute(
                        "UPDATE content SET drive_probed_at = ?, drive_probe_note = ? "
                        "WHERE content_id = ?",
                        (now, duration_rule.MISS_HTTP_GONE, r["content_id"]),
                    )
                    conn.commit()
                    continue
                # A TRANSIENT error is NOT stamped — it must not mark the ticket
                # probed and exclude it from the next pass. No note either, for the
                # same reason: an unstamped row must look untouched.
                _bump(stats["by_note"], "error:" + err)
                continue
            secs = meta.get("secs")
            if secs is None:
                stats["no_duration"] += 1
                note = note or duration_rule.MISS_NO_VIDEO_METADATA
            else:
                stats["with_duration"] += 1
                note = duration_rule.HIT
            _bump(stats["by_note"], note)
            conn.execute(
                "UPDATE content SET drive_duration_secs = ?, drive_probed_at = ?, "
                "drive_probe_note = ? WHERE content_id = ?",
                (secs, now, note, r["content_id"]),
            )
            # COMMIT PER ROW — the write lock must NEVER be held across a network
            # call. sqlite3 opens a transaction on the first UPDATE and holds it
            # until commit, so committing once after the loop held the database's
            # single write lock for the WHOLE batch: ~17 minutes at 400 rows, since
            # every iteration waits on Drive. Measured 2026-09-26 on the live
            # volume: an external catch-up pass doing exactly this starved the app's
            # own transcript-cron sync, and `trend_corpus` and `plays` both failed
            # with "database is locked" (busy_timeout is 5s, the batch held it for
            # minutes). One row's UPDATE is microseconds, so per-row commits cost
            # nothing next to a ~1s Drive round trip and cap lock-hold at that.
            #
            # This also makes a killed run keep its work instead of rolling the
            # whole batch back, which is what a resumable, bounded pass needs.
            conn.commit()
        conn.commit()          # no-op when the loop committed; correct when it ran zero rows
    finally:
        conn.close()

    print(f"[drive_durations] probed {stats['probed']}: "
          f"{stats['with_duration']} with a duration, "
          f"{stats['no_duration']} without (stamped so they are not re-probed), "
          f"{stats['errors']} errors ({stats['gone']} permanent 404/403, stamped; "
          f"the rest NOT stamped — retried next run); "
          f"origins {stats['by_origin']}, {stats['folder_resolved']} folder(s) resolved "
          f"to a video child, {stats['unresolvable']} with no resolvable file id; "
          f"notes {stats['by_note']}")
    return stats


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--dry-run", action="store_true", help="count only, probe nothing")
    ap.add_argument("--limit", type=int, default=MAX_PER_RUN)
    args = ap.parse_args()
    run(dry_run=args.dry_run, limit=args.limit)
    return 0


if __name__ == "__main__":
    sys.exit(main())

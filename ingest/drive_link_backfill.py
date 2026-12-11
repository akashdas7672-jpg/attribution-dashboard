"""Recover Drive links that are already in ClickUp but missing from our DB.

WHY THIS EXISTS. web/syncjob.py runs the ClickUp ingest with
skip_drive_resolve=True on the hosted path, documented there as "Drive
resolution stays a local/occasional job". That was written when Drive was
unconfigured on the deployment; the service account came online 2026-09-30 and
the premise expired, but the flag did not. Measured 2026-10-01 on the pending
review queue: 23 of 30 sampled assetless visual tickets (77%) had a Drive link
sitting in the ClickUp "Final Asset Link" custom field — the exact field the
ingest already reads — while content.source_drive_url was NULL. Running the
EXISTING resolver against three of them returned the URL on all three.

So this writes no new parsing. It calls ingest.clickup.resolve_drive_link, the
same function the ingest uses, against tickets whose link we never stored.

SAFETY.
  * FILLS NULLS ONLY. The UPDATE is gated on source_drive_url IS NULL/'' so a
    value already present — including one a human corrected — can never be
    overwritten or regressed.
  * ClickUp is READ-ONLY here. The only writes are to Pulse's own database.
  * Chunked + checkpointed + config-fenced, so a dropped session costs one chunk
    and a resume continues. A checkpoint written under different parameters is
    not inherited: "done" means "done under THESE parameters".
  * Bounded: --limit caps the run, and resolve_drive_link makes up to 2 extra
    ClickUp calls per ticket, so cost is proportional and visible in the log.

SCOPE. --scope queue  : tickets with a pending link_suggestion (makes the review
                        queue usable first)
       --scope corpus : every clickup/main ticket missing a link
Text-format tickets are excluded by default (they have no creative by design);
--include-text overrides.

    python -m ingest.drive_link_backfill --scope queue --chunk-size 25
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from typing import Optional

from db import db
from ingest import clickup
from ingest.progress import Checkpoint
from ingest.title_candidates import matchable_orphan_where
from web import vocab

TEXT_FORMATS = ("text", "status")


def _targets(conn, scope: str, include_text: bool, limit: Optional[int],
             statuses=vocab.SCOPE_ASSET_EXPECTED) -> list:
    """Tickets that are IN SCOPE, still UNLINKED, and missing their Drive link.

    The population is not "every ticket". It is the matcher's own population,
    taken from matchable_orphan_where() rather than re-derived here, so the two
    can never drift: `complete` + `ready to post` (vocab.SCOPE_ASSET_EXPECTED),
    origin clickup / pipeline main, a known platform label, and — the part that
    matters most — NOT EXISTS a post on the ticket. A ticket a human already
    linked is finished work; spending ClickUp calls to re-probe its asset buys
    nothing and risks touching a resolved row.

    On top of that: only rows whose source_drive_url is NULL/'' are selected, so
    a ticket that already has a link is never even fetched from ClickUp.
    """
    where = [matchable_orphan_where(statuses),
             "(source_drive_url IS NULL OR source_drive_url = '')",
             "clickup_task_id IS NOT NULL"]
    if not include_text:
        where.append("LOWER(COALESCE(title_format,'')) NOT IN %s"
                     % str(tuple(TEXT_FORMATS)))
    if scope == "queue":
        where.append("EXISTS (SELECT 1 FROM link_suggestions s "
                     "WHERE s.content_id = content.content_id AND s.status = 'pending')")
    sql = ("SELECT content_id, clickup_task_id, title FROM content "
           f"WHERE {' AND '.join(where)} "
           "ORDER BY date_done DESC, content_id")
    if limit:
        sql += f" LIMIT {int(limit)}"
    return conn.execute(sql).fetchall()


def run(scope: str = "queue", chunk_size: int = 25, limit: Optional[int] = None,
        include_text: bool = False, resume: bool = True, dry_run: bool = False,
        checkpoint: Optional[str] = None, statuses=vocab.SCOPE_ASSET_EXPECTED) -> dict:
    # Each ticket costs up to 3 ClickUp calls, so the ITEM is the unit of
    # durability: banking per chunk means a stall or a scale-to-zero loses
    # everything since the last chunk boundary. See ingest/progress.
    cfg = {"scope": scope, "limit": limit, "include_text": include_text,
           "chunk_size": chunk_size, "statuses": sorted(statuses)}
    cp = Checkpoint("drive_link_backfill", cfg, resume=resume, path=checkpoint,
                    flush_every_s=0.0)
    totals = cp.totals
    for k, v in (("resolved", 0), ("written", 0), ("no_link", 0), ("errors", 0),
                 ("skipped_nonnull", 0)):
        totals.setdefault(k, v)
    totals.setdefault("by_source", {})
    note = cp.note

    conn = db.get_connection()
    try:
        rows = _targets(conn, scope, include_text, limit, statuses)
        by_id = {r["content_id"]: r for r in rows}
        todo = [by_id[i] for i in cp.todo(list(by_id))]
        print(f"[drive-backfill] scope={scope} targets={len(rows)} todo={len(todo)} "
              f"chunk_size={chunk_size} dry_run={dry_run} resumed_from={len(cp.done)}"
              + (f" | {note}" if note else ""), flush=True)
        token = os.environ.get("CLICKUP_API_TOKEN")
        if not token:
            print("[drive-backfill] no CLICKUP_API_TOKEN — nothing to do", file=sys.stderr)
            return totals
        client = clickup.ClickUpClient(token)

        for i in range(0, len(todo), chunk_size):
            batch = todo[i:i + chunk_size]
            print(f"[drive-backfill] chunk {i // chunk_size + 1} ({len(batch)})...", flush=True)
            for r in batch:
                cid, tid = r["content_id"], r["clickup_task_id"]
                try:
                    task = client.get_task(str(tid)) or {}
                    url, src = clickup.resolve_drive_link(task, client)
                except Exception as exc:  # noqa: BLE001 — one bad task never aborts the run
                    totals["errors"] += 1
                    print(f"[drive-backfill] {tid}: FAILED {exc!r}", file=sys.stderr, flush=True)
                    cp.mark(cid)
                    continue
                if not url:
                    totals["no_link"] += 1
                    cp.mark(cid)
                    continue
                totals["resolved"] += 1
                totals["by_source"][src] = totals["by_source"].get(src, 0) + 1
                if not dry_run:
                    # FILLS NULLS ONLY — never regresses a value already present.
                    cur = conn.execute(
                        "UPDATE content SET source_drive_url = ?, drive_link_source = ? "
                        "WHERE content_id = ? "
                        "  AND (source_drive_url IS NULL OR source_drive_url = '')",
                        (url, src, cid))
                    if cur.rowcount:
                        totals["written"] += 1
                    else:
                        totals["skipped_nonnull"] += 1
                cp.mark(cid)
            if not dry_run:
                conn.commit()
            cp.save()
            print(f"[drive-backfill] chunk done | done {len(cp.done)}/{len(rows)} "
                  f"resolved={totals['resolved']} written={totals['written']} "
                  f"no_link={totals['no_link']} errors={totals['errors']}", flush=True)
    finally:
        conn.close()
    totals = dict(totals)
    totals["targets"] = len(rows)
    totals["measured_total"] = len(cp.done)
    totals["checkpoint_write_failures"] = cp.write_failures
    return totals


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--scope", choices=("queue", "corpus"), default="queue")
    ap.add_argument("--chunk-size", type=int, default=25)
    ap.add_argument("--limit", type=int, default=None)
    ap.add_argument("--include-text", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--no-resume", action="store_true")
    a = ap.parse_args()
    out = run(scope=a.scope, chunk_size=a.chunk_size, limit=a.limit,
              include_text=a.include_text, resume=not a.no_resume, dry_run=a.dry_run)
    print("=== DRIVE LINK BACKFILL ===")
    print(json.dumps(out, indent=2, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main())

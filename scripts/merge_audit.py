"""Hosted-audit pull-merge — review-accept stamps survive manual DB pushes.

The manual DB-sync runbook (docs/DEPLOY-RAILWAY.md) replaces /data/attribution.db
WHOLESALE with the Mac's snapshot. Everything else the hosted app writes either
lives OUTSIDE the data DB on purpose (dismissals + review state in
review_state.db, sync state in sync_state.json) or is regenerated from its
source of truth by the next ingest (write-through mirrors re-land from
ClickUp). The ONE exception: the review-accept audit stamps
(accepted_by_user / accepted_at on match_proposals, added 2026-06-11 when the
admin tier was flattened) exist ONLY in the hosted DB — ClickUp records that
the Live Link was set, not WHO clicked accept.

So, BEFORE every push, the runbook runs (step 0b):

    npx -y @railway/cli ssh -- python -m scripts.merge_audit extract \
        > /tmp/hosted-audit.json
    ./.venv/bin/python -m scripts.merge_audit apply /tmp/hosted-audit.json

extract  — the hosted DB's stamps as JSON on stdout. A fresh deployment (no
           table, no columns, no stamps) prints an empty set; never an error.
apply    — merge into the LOCAL db (must run BEFORE the snapshot): fills
           orphans with no local stamp; when BOTH sides carry one, the
           EARLIEST accepted_at wins — the first accept is the event of
           record, later re-stamps never rewrite history. Idempotent.

Both ends run THIS module (the deployed image ships scripts/), so the two
sides can never disagree about the format.
"""
from __future__ import annotations

import json
import sqlite3
import sys
from datetime import datetime
from typing import Optional

from db import db

FORMAT_VERSION = 1


def _has_audit_columns(conn) -> bool:
    present = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='match_proposals'"
    ).fetchone()
    if not present:
        return False
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(match_proposals)")}
    return {"accepted_by_user", "accepted_at"} <= cols


def _ensure_audit_columns(conn) -> None:
    for col in ("accepted_by_user TEXT", "accepted_at TEXT"):
        try:
            conn.execute(f"ALTER TABLE match_proposals ADD COLUMN {col}")
        except sqlite3.OperationalError:
            pass  # already migrated


def _ts(value: Optional[str]) -> Optional[datetime]:
    """Parse a stamp timestamp; None for unparseable (treated as LATER, so a
    well-formed stamp always beats a malformed one)."""
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None


def extract(conn) -> list[dict]:
    """One record per stamped orphan — the earliest stamp on the case (rows are
    duplicated across proposal ranks; MIN(accepted_at) is the event of record)."""
    if not _has_audit_columns(conn):
        return []
    rows = conn.execute(
        "SELECT orphan_content_id, accepted_by_user, MIN(accepted_at) AS accepted_at "
        "FROM match_proposals WHERE accepted_at IS NOT NULL "
        "GROUP BY orphan_content_id ORDER BY orphan_content_id"
    ).fetchall()
    return [{"orphan_content_id": r["orphan_content_id"],
             "accepted_by_user": r["accepted_by_user"],
             "accepted_at": r["accepted_at"]} for r in rows]


def apply(conn, stamps: list[dict]) -> dict:
    """Merge extracted stamps into this DB. Returns a summary dict.

    Per orphan: no local stamp -> the hosted one lands; both stamped -> the
    EARLIEST accepted_at wins (ties keep local). Stamps the orphan's every
    proposal row, exactly like the accept endpoint does."""
    summary = {"received": len(stamps), "filled": 0, "hosted_won": 0,
               "local_kept": 0, "unknown_orphan": 0}
    if not stamps:
        return summary
    present = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='match_proposals'"
    ).fetchone()
    if not present:
        summary["unknown_orphan"] = len(stamps)
        return summary
    _ensure_audit_columns(conn)
    for s in stamps:
        oid = s.get("orphan_content_id")
        row = conn.execute(
            "SELECT MIN(accepted_at) AS at FROM match_proposals WHERE orphan_content_id = ?",
            (oid,),
        ).fetchone()
        exists = conn.execute(
            "SELECT 1 FROM match_proposals WHERE orphan_content_id = ? LIMIT 1", (oid,)
        ).fetchone()
        if not exists:
            summary["unknown_orphan"] += 1
            continue
        local_at, hosted_at = _ts(row["at"]), _ts(s.get("accepted_at"))
        if row["at"] is None:
            verdict = "filled"
        elif hosted_at and local_at and hosted_at < local_at:
            verdict = "hosted_won"
        elif hosted_at and local_at is None:
            verdict = "hosted_won"  # malformed local stamp loses to a well-formed one
        else:
            summary["local_kept"] += 1
            continue
        conn.execute(
            "UPDATE match_proposals SET accepted_by_user = ?, accepted_at = ? "
            "WHERE orphan_content_id = ?",
            (s.get("accepted_by_user"), s.get("accepted_at"), oid))
        summary[verdict] += 1
    conn.commit()
    return summary


def main(argv: Optional[list] = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if not args or args[0] not in ("extract", "apply"):
        print(__doc__, file=sys.stderr)
        return 2
    conn = db.get_connection()
    try:
        if args[0] == "extract":
            print(json.dumps({"version": FORMAT_VERSION, "stamps": extract(conn)}))
            return 0
        raw = open(args[1]).read() if len(args) > 1 else sys.stdin.read()
        payload = json.loads(raw)
        if payload.get("version") != FORMAT_VERSION:
            print(f"[merge_audit] unknown format version: {payload.get('version')}",
                  file=sys.stderr)
            return 2
        summary = apply(conn, payload.get("stamps") or [])
        print(json.dumps(summary))
        # unknown orphans are a WARNING (a proposals re-run changed the case set),
        # never a hard failure — the push can proceed with eyes open.
        if summary["unknown_orphan"]:
            print(f"[merge_audit] WARNING: {summary['unknown_orphan']} stamped orphan(s) "
                  "not present locally — a cascade re-run changed the case set; their "
                  "stamps are in the JSON file if you need them.", file=sys.stderr)
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    raise SystemExit(main())

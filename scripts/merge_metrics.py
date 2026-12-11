"""Hosted-metrics pull-merge — Sprout snapshots survive the manual DB push.

Sibling of scripts/merge_audit.py, for the OTHER thing the hosted app now writes
that a wholesale push would destroy: the daily Sprout metric snapshots.

Since 2026-07-10 the Sprout snapshot runs on the Railway container (web/scheduler.py),
not the Mac launchd. So the accumulated daily post_metrics(source_system='sprout')
history lives on the HOSTED volume. The manual DB-sync runbook (docs/DEPLOY-RAILWAY.md)
replaces /data/attribution.db WHOLESALE with the Mac's snapshot — which would wipe
every day the container captured since the last push. Unlike write-through mirrors
(re-land from ClickUp) or review stamps (merge_audit), a missed snapshot day CANNOT
be regenerated: Sprout only returns current lifetime values, never past days.

So, BEFORE every push, the runbook runs (step 0b, right after merge_audit):

    LOCAL_MAX=$(sqlite3 attribution.db \
        "SELECT COALESCE(MAX(captured_at),'1970-01-01') FROM post_metrics WHERE source_system='sprout'")
    npx -y @railway/cli ssh -- python -m scripts.merge_metrics extract --since "$LOCAL_MAX" \
        > /tmp/hosted-metrics.json
    ./.venv/bin/python -m scripts.merge_metrics apply /tmp/hosted-metrics.json

extract --since <captured_at> — the hosted sprout snapshot rows NEWER than the local
    max, plus the posts + content rows they reference (so the metrics never orphan a
    missing FK on apply). A fresh/empty hosted DB prints an empty payload, never errors.
apply — INSERT OR IGNORE into the LOCAL db in FK order (content -> posts -> metrics).
    post_metrics is append-only keyed on (post_id, captured_at, source_system), so the
    merge is pure insert-if-absent: idempotent, no conflict resolution, local rows
    untouched. Run BEFORE the WAL snapshot so the push round-trips the merged history.

Both ends run THIS module (the image ships scripts/), so the format can never diverge.
"""
from __future__ import annotations

import json
import sqlite3
import sys
from typing import Optional

from db import db

FORMAT_VERSION = 1
_CHUNK = 800  # SQLite param-limit-safe IN() batches


def _columns(conn, table: str) -> list[str]:
    return [r["name"] for r in conn.execute(f"PRAGMA table_info({table})")]


def _dump_where(conn, table: str, where: str, params: tuple) -> dict:
    cols = _columns(conn, table)
    rows = conn.execute(
        f"SELECT {','.join(cols)} FROM {table} WHERE {where}", params).fetchall()
    return {"columns": cols, "rows": [list(r) for r in rows]}


def _dump_in(conn, table: str, key: str, values: list) -> dict:
    """Rows whose `key` is in `values` (chunked to dodge the SQLite param cap)."""
    cols = _columns(conn, table)
    out: list[list] = []
    vals = [v for v in values if v is not None]
    for i in range(0, len(vals), _CHUNK):
        chunk = vals[i:i + _CHUNK]
        ph = ",".join("?" * len(chunk))
        out.extend(list(r) for r in conn.execute(
            f"SELECT {','.join(cols)} FROM {table} WHERE {key} IN ({ph})", chunk))
    return {"columns": cols, "rows": out}


def _col(dump: dict, name: str) -> list:
    """Values of one column across a dump's rows (empty if the column is absent)."""
    if name not in dump["columns"]:
        return []
    i = dump["columns"].index(name)
    return [r[i] for r in dump["rows"]]


def extract(conn, since: str) -> dict:
    """Hosted sprout snapshot rows AT-OR-AFTER `since`, with the posts + content they
    reference. `since` compares against the ISO captured_at string (lexical == chrono).

    `>=`, NOT `>`: captured_at is day-anchored to UTC midnight and a day's rows land
    incrementally (sprout.py commits per profile, ON CONFLICT DO UPDATE), so the Mac
    and the container can BOTH hold the boundary day `since` with the container a
    SUPERSET (e.g. at rollout, while the launchd still captures the same day). A `>`
    filter would drop the whole boundary day and the wholesale push would then delete
    the container's extra rows for it — an un-regenerable loss (adversarial-review
    finding). Re-including the boundary day is free: apply() is INSERT OR IGNORE, so
    rows the Mac already holds are no-ops and only the container-only rows at that
    captured_at are recovered. (Shared keys keep the Mac's value — see apply().)"""
    metrics = _dump_where(
        conn, "post_metrics",
        "source_system = 'sprout' AND captured_at >= ?", (since,))
    pids = sorted(set(_col(metrics, "post_id")))
    posts = _dump_in(conn, "posts", "post_id", pids)
    cids = sorted(set(_col(posts, "content_id")) - {None})
    content = _dump_in(conn, "content", "content_id", cids)
    return {"version": FORMAT_VERSION, "since": since,
            "content": content, "posts": posts, "metrics": metrics}


def _load(conn, table: str, dump: dict) -> int:
    """INSERT OR IGNORE a dump into `table`, intersecting its columns with the local
    table's (schema-drift safe). Returns rows actually inserted."""
    if not dump or not dump.get("rows"):
        return 0
    local = set(_columns(conn, table))
    cols = [c for c in dump["columns"] if c in local]
    if not cols:
        return 0
    idx = [dump["columns"].index(c) for c in cols]
    ph = ",".join("?" * len(cols))
    sql = f"INSERT OR IGNORE INTO {table} ({','.join(cols)}) VALUES ({ph})"
    inserted = 0
    for r in dump["rows"]:
        cur = conn.execute(sql, [r[i] for i in idx])
        inserted += cur.rowcount if cur.rowcount and cur.rowcount > 0 else 0
    return inserted


def apply(conn, payload: dict) -> dict:
    """Merge an extract payload into this DB, in FK order. Idempotent.

    INSERT OR IGNORE, not REPLACE: a (post_id, captured_at, source_system) the local
    DB already holds keeps its LOCAL value — the merge only ADDS container-only rows,
    it never overwrites a Mac-side value. The one residual: on a boundary day both
    sides partially captured, a shared key keeps the Mac's (possibly earlier-in-day)
    value rather than the container's fresher one. This is transient — it exists only
    while the launchd still runs alongside the container; decommission it (ops/README)
    and the container is the sole capturer, so every merged day is container-only with
    no shared keys. Velocity reads the latest two days, so a single stale boundary day
    washes out immediately."""
    summary = {
        "content_inserted": _load(conn, "content", payload.get("content") or {}),
        "posts_inserted": _load(conn, "posts", payload.get("posts") or {}),
        "metrics_inserted": _load(conn, "post_metrics", payload.get("metrics") or {}),
        "metrics_received": len((payload.get("metrics") or {}).get("rows") or []),
    }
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
            since = "1970-01-01"
            if "--since" in args:
                since = args[args.index("--since") + 1]
            print(json.dumps(extract(conn, since)))
            return 0
        raw = open(args[1]).read() if len(args) > 1 else sys.stdin.read()
        payload = json.loads(raw)
        if payload.get("version") != FORMAT_VERSION:
            print(f"[merge_metrics] unknown format version: {payload.get('version')}",
                  file=sys.stderr)
            return 2
        summary = apply(conn, payload)
        print(json.dumps(summary))
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    raise SystemExit(main())

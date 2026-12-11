"""Sync-step writer: anchor landed trend_report_items to Founder's corpus -> trend_corpus_matches.

READ-ONLY against every external system. Reads our own trend_report_items (kind='trend')
and the frozen transcript index + content hooks; writes ONLY the local trend_corpus_matches
table, one row per (report_date, trend_id) — the same grain as trend_report_items.

Idempotent + declarative: for each report_date processed it DELETEs that date's match rows
and re-derives from the current items, so a re-run yields identical state and a superseded
trend (dropped from a re-uploaded day) loses its stale match. The transcript corpus is
frozen (2026-03-31), so matching is a pure function of the trend_name.

GRACEFUL: absent trend tables, an empty report set, or a missing transcript index each
produce a clean rc=0 no-op (never fails the sync). DOWNSTREAM-DARK: nothing reads the
table yet — the sync integration (web/syncjob.py) is gated by TREND_CORPUS_MATCH_ENABLED
and the precision audit governs any future surfacing.

Usage:
  python -m ingest.trend_corpus --dry-run           # match + summarize, write nothing
  python -m ingest.trend_corpus                      # write trend_corpus_matches (all dates)
  python -m ingest.trend_corpus --date 2026-07-10    # only that report_date
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import List, Optional

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from db import db  # noqa: E402
from matcher.trend_corpus.anchors import load_alias_table  # noqa: E402
from matcher.trend_corpus.corpus_index import CorpusIndex, load_content_hooks  # noqa: E402
from matcher.trend_corpus.match import match_trend  # noqa: E402

_FLAG = "TREND_CORPUS_MATCH_ENABLED"


def enabled() -> bool:
    """The sync integration is off unless explicitly enabled (the matcher may run in a
    manual/full sync, but should not silently start on deploy before the audit clears).
    The CLI ignores this — it always runs — so audits/manual runs are unaffected."""
    return (os.environ.get(_FLAG, "") or "").strip().lower() in ("1", "true", "yes", "on")


def _fetch_items(conn, report_date: Optional[str]) -> List[dict]:
    try:
        sql = ("SELECT report_date, trend_id, trend_name FROM trend_report_items "
               "WHERE kind='trend' AND trend_name IS NOT NULL AND TRIM(trend_name) <> ''")
        params: tuple = ()
        if report_date:
            sql += " AND report_date = ?"
            params = (report_date,)
        return [dict(r) for r in conn.execute(sql, params).fetchall()]
    except Exception:  # noqa: BLE001 — table absent on an older DB
        return []


def run(dry_run: bool = False, report_date: Optional[str] = None) -> int:
    db.init_db()  # ensures trend_corpus_matches exists (CREATE IF NOT EXISTS)
    conn = db.get_connection()
    try:
        items = _fetch_items(conn, report_date)
        if not items:
            print("[trend_corpus] no trend_report_items to match "
                  "(absent/empty) — nothing written (clean no-op).", file=sys.stderr)
            return 0

        try:
            index = CorpusIndex().ensure()
        except FileNotFoundError as exc:
            print(f"[trend_corpus] transcript index unavailable ({exc}) — "
                  "no matching this run (clean no-op).", file=sys.stderr)
            return 0

        hooks = load_content_hooks(conn)
        table = load_alias_table()

        now = datetime.now(timezone.utc).isoformat()
        rows = []
        tally = {"A": 0, "B": 0, "abstain": 0}
        for it in items:
            r = match_trend(it["trend_name"], index, hooks, table)
            tally[r.tier] = tally.get(r.tier, 0) + 1
            rows.append((it["report_date"], it["trend_id"], r.tier, r.claim,
                         json.dumps(r.anchors, ensure_ascii=False),
                         json.dumps(r.evidence_bundle(), ensure_ascii=False),
                         r.abstain_reason, r.coverage_through, now))
        index.close()

        print(f"{'DRY-RUN: ' if dry_run else ''}trend_corpus: matched {len(rows)} item(s) "
              f"across {len({it['report_date'] for it in items})} report-date(s) -> "
              f"{tally['A']} Tier A / {tally['B']} Tier B / {tally['abstain']} abstain.")
        if dry_run:
            print("DRY-RUN: nothing written.")
            return 0

        dates = sorted({it["report_date"] for it in items})
        conn.executemany("DELETE FROM trend_corpus_matches WHERE report_date = ?",
                         [(d,) for d in dates])
        conn.executemany(
            """INSERT OR REPLACE INTO trend_corpus_matches
               (report_date, trend_id, tier, claim, anchors, evidence,
                abstain_reason, coverage_through, matched_at)
               VALUES (?,?,?,?,?,?,?,?,?)""", rows)
        conn.commit()
        print(f"wrote {len(rows)} trend_corpus_matches row(s) "
              f"(downstream-dark; audit-gated).")
        return 0
    finally:
        conn.close()


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(
        description="Anchor landed trend_report_items to Founder's corpus (read-only against "
                    "external systems; writes only trend_corpus_matches).")
    ap.add_argument("--dry-run", action="store_true", help="Match + summarize; write nothing.")
    ap.add_argument("--date", dest="report_date", default=None,
                    help="Only match this report_date (default: all landed dates).")
    args = ap.parse_args(argv)
    return run(dry_run=args.dry_run, report_date=args.report_date)


if __name__ == "__main__":
    raise SystemExit(main())

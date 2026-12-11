"""Ingest the Daily Trend Report JSON -> trend_reports + trend_report_items.

READ-ONLY against every external system (the JSON is a local file drop / browser
upload). The report comes from the external TT/X trend-watch task, which has NO
access to Founder's material — so by design it emits trends only: unmatched_trends
is the PRIMARY array, and briefs[] may arrive empty indefinitely (both shapes
are tolerated). Corpus anchoring happens on OUR side, where the transcript FTS
and caption corpus live — never inside the scheduled prompt.

Semantics:
  * report_date is the idempotency key — re-ingesting a date REPLACES that
    date's report row + items (a same-day re-upload supersedes), other days are
    untouched, so the store ACCUMULATES day-over-day.
  * a trend `id` is STABLE across days: the same id on consecutive report_dates
    is a CONTINUING trend, and each day it charts adds one row — that is the
    momentum history.
  * schema_version-aware: only KNOWN_SCHEMA_VERSIONS are accepted; anything
    else is refused honestly (never guessed at). The upload endpoint turns that
    refusal into a 422; this module's drop-dir sweep skips-with-warning instead
    (files land pre-validated via the endpoint; a hand-dropped junk file just
    doesn't ingest).

GRACEFUL like the other drops: a missing dir, an unreadable file, or an invalid
payload is skipped with a warning and NEVER errors the pipeline.

Usage:
  python -m ingest.trend_report --dry-run     # parse + summarize, write nothing
  python -m ingest.trend_report               # replace-by-date into the store
  python -m ingest.trend_report --dir PATH    # a non-default drop directory
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator, Optional

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from db import db  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent

# The payload versions this build understands. A new version means the external
# task changed shape — bump this ONLY together with validate_payload/extract_report.
KNOWN_SCHEMA_VERSIONS = (1,)

_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _default_drop_dir() -> Path:
    """The JSON drop directory: TREND_REPORTS_DIR override, else the persistent
    volume on hosted, else the repo's data/trend_reports/ (db.volume_path —
    the one shared resolution rule)."""
    return db.volume_path("TREND_REPORTS_DIR", "trend_reports",
                          ROOT / "data" / "trend_reports")


DEFAULT_DROP_DIR = _default_drop_dir()


def validate_payload(obj) -> list[str]:
    """Every problem with a would-be report, as honest human-readable strings
    (empty list == valid). An unknown schema_version short-circuits: we can't
    meaningfully validate a shape we don't know."""
    if not isinstance(obj, dict):
        return ["payload is not a JSON object"]
    sv = obj.get("schema_version")
    if isinstance(sv, bool) or not isinstance(sv, int) or sv not in KNOWN_SCHEMA_VERSIONS:
        known = ", ".join(str(v) for v in KNOWN_SCHEMA_VERSIONS)
        return [f"unknown schema_version {sv!r} — this build understands version(s) {known} "
                "and refuses to guess at a different shape"]
    errs: list[str] = []
    rd = obj.get("report_date")
    if not isinstance(rd, str) or not _DATE_RE.match(rd):
        errs.append(f"report_date must be a YYYY-MM-DD string (got {rd!r})")
    else:
        try:
            datetime.strptime(rd, "%Y-%m-%d")
        except ValueError:
            errs.append(f"report_date {rd!r} is not a real calendar date")
    if "quiet_day" in obj and not isinstance(obj["quiet_day"], bool):
        errs.append(f"quiet_day must be a boolean (got {obj['quiet_day']!r})")
    if not isinstance(obj.get("briefs", []), list):
        errs.append("briefs must be an array (empty is fine — expected, even)")
    trends = obj.get("unmatched_trends", [])
    if not isinstance(trends, list):
        errs.append("unmatched_trends must be an array")
        trends = []
    seen: set[str] = set()
    for i, t in enumerate(trends):
        where = f"unmatched_trends[{i}]"
        if not isinstance(t, dict):
            errs.append(f"{where} is not an object")
            continue
        tid = t.get("id")
        if not isinstance(tid, str) or not tid.strip():
            errs.append(f"{where}.id must be a non-empty string "
                        "(it is the day-over-day continuity key)")
        elif tid.strip() in seen:
            errs.append(f"{where}.id {tid!r} appears twice in one report — "
                        "ids must be unique per day")
        else:
            seen.add(tid.strip())
        name = t.get("trend_name")
        if not isinstance(name, str) or not name.strip():
            errs.append(f"{where}.trend_name must be a non-empty string")
        for key in ("platforms", "evidence_links"):
            v = t.get(key)
            if v is not None and (not isinstance(v, list)
                                  or any(not isinstance(x, str) for x in v)):
                errs.append(f"{where}.{key} must be an array of strings")
        for key in ("why_now", "momentum"):
            v = t.get(key)
            if v is not None and not isinstance(v, str):
                errs.append(f"{where}.{key} must be a string")
    return errs


def extract_report(obj: dict, source_file: Optional[str]) -> tuple[dict, list[dict]]:
    """(report_row, item_rows) from a VALIDATED payload. Trends map to columns
    (plus verbatim raw); briefs — whose shape is unsettled and may stay empty
    forever — get best-effort columns and the verbatim object in raw, and can
    never block the trends they arrive with."""
    trends = obj.get("unmatched_trends") or []
    briefs = obj.get("briefs") or []
    report = {
        "report_date": obj["report_date"],
        "schema_version": obj["schema_version"],
        "quiet_day": 1 if obj.get("quiet_day") else 0,
        "briefs_count": len(briefs),
        "trends_count": len(trends),
        "source_file": source_file,
    }
    items: list[dict] = []
    used: set[tuple[str, str]] = set()  # (kind, trend_id) — PK safety net for odd briefs

    def _add(kind: str, tid: str, name, platforms, why_now, momentum, links, raw_obj) -> None:
        while (kind, tid) in used:      # only reachable for degenerate brief ids
            tid += "+"
        used.add((kind, tid))
        items.append({
            "report_date": report["report_date"],
            "trend_id": tid,
            "kind": kind,
            "trend_name": name,
            "platforms": json.dumps(platforms or [], ensure_ascii=False),
            "why_now": why_now,
            "momentum": momentum,
            "evidence_links": json.dumps(links or [], ensure_ascii=False),
            "raw": json.dumps(raw_obj, ensure_ascii=False, sort_keys=True),
        })

    for t in trends:
        _add("trend", t["id"].strip(), t["trend_name"].strip(), t.get("platforms"),
             t.get("why_now"), t.get("momentum"), t.get("evidence_links"), t)
    for i, b in enumerate(briefs):
        b = b if isinstance(b, dict) else {"value": b}
        bid = b.get("id")
        bid = bid.strip() if isinstance(bid, str) and bid.strip() else f"brief-{i + 1}"
        name = next((b[k] for k in ("trend_name", "title", "name")
                     if isinstance(b.get(k), str) and b[k].strip()), None)
        plat = b.get("platforms") if isinstance(b.get("platforms"), list) else None
        _add("brief", bid, name, plat,
             b.get("why_now") if isinstance(b.get("why_now"), str) else None,
             b.get("momentum") if isinstance(b.get("momentum"), str) else None,
             b.get("evidence_links") if isinstance(b.get("evidence_links"), list) else None,
             b)
    return report, items


# The report-mirror ADAPTER (ingest/trend_mirror.py) lands its derived contract
# payloads here as auto_trend_report_<date>.json. PRECEDENCE RULE (signed off
# 2026-07-16): an adapter file YIELDS to any other file for the same date —
# a manually dropped/uploaded contract day always wins, whatever it is named.
# Enforced structurally in iter_payloads' sort key (adapter files first, so any
# other same-date file overwrites them in build_reports' last-wins dict), not
# by incidental alphabetics.
ADAPTER_FILE_PREFIX = "auto_trend_report_"


def iter_payloads(drop_dir: Path) -> Iterator[tuple[str, object]]:
    """(file_name, parsed_json) for every *.json in the drop dir — adapter
    files first, then everything else, each group sorted by name. Within
    build_reports' last-file-wins-per-date dict this makes ANY non-adapter
    file beat the adapter's derivation for its date (see ADAPTER_FILE_PREFIX).
    Missing dir / no files yields nothing; an unreadable or non-JSON file is
    skipped with a warning."""
    if not drop_dir.is_dir():
        print(f"[trend_report] drop dir {drop_dir} absent — no reports this run "
              "(not an error).", file=sys.stderr)
        return
    files = sorted(drop_dir.glob("*.json"),
                   key=lambda f: (0 if f.name.startswith(ADAPTER_FILE_PREFIX) else 1, f.name))
    if not files:
        print(f"[trend_report] no *.json in {drop_dir} — nothing to ingest.", file=sys.stderr)
        return
    for f in files:
        try:
            yield f.name, json.loads(f.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            print(f"[trend_report] cannot parse {f.name} ({type(exc).__name__}: {exc}) "
                  "— skipped.", file=sys.stderr)


def build_reports(drop_dir: Path,
                  only_dates: Optional[set] = None) -> tuple[dict[str, tuple[dict, list[dict]]], dict]:
    """{report_date: (report_row, item_rows)} for every valid payload in the
    drop dir (last file wins per date; adapter files yield — see iter_payloads)
    + a stats dict. Invalid payloads are counted and skipped, never guessed at.
    only_dates limits the RESULT to those report_dates (the whole dir is still
    read so same-date precedence stays intact) — the mirror pipeline uses it to
    land one day without rewriting every historical day's rows."""
    reports: dict[str, tuple[dict, list[dict]]] = {}
    stats = {"files": 0, "invalid": 0, "trends": 0, "briefs": 0}
    for fname, obj in iter_payloads(drop_dir):
        stats["files"] += 1
        errs = validate_payload(obj)
        if errs:
            head = "; ".join(errs[:3]) + ("; …" if len(errs) > 3 else "")
            print(f"[trend_report] {fname}: invalid ({head}) — skipped.", file=sys.stderr)
            stats["invalid"] += 1
            continue
        report, items = extract_report(obj, fname)
        reports[report["report_date"]] = (report, items)
    if only_dates is not None:
        reports = {d: v for d, v in reports.items() if d in only_dates}
    stats["trends"] = sum(r["trends_count"] for r, _ in reports.values())
    stats["briefs"] = sum(r["briefs_count"] for r, _ in reports.values())
    return reports, stats


def replace_report(conn, report: dict, items: list[dict], now_iso: str) -> None:
    """Supersede one report_date: that date's items are replaced wholesale, the
    report row is upserted. Runs inside the caller's transaction."""
    conn.execute("DELETE FROM trend_report_items WHERE report_date = ?",
                 (report["report_date"],))
    conn.execute(
        """
        INSERT INTO trend_reports (report_date, schema_version, quiet_day, briefs_count,
                                   trends_count, source_file, ingested_at)
        VALUES (:report_date, :schema_version, :quiet_day, :briefs_count, :trends_count,
                :source_file, :ingested_at)
        ON CONFLICT(report_date) DO UPDATE SET
          schema_version = excluded.schema_version,
          quiet_day      = excluded.quiet_day,
          briefs_count   = excluded.briefs_count,
          trends_count   = excluded.trends_count,
          source_file    = excluded.source_file,
          ingested_at    = excluded.ingested_at
        """,
        {**report, "ingested_at": now_iso},
    )
    conn.executemany(
        """
        INSERT INTO trend_report_items (report_date, trend_id, kind, trend_name, platforms,
                                        why_now, momentum, evidence_links, raw)
        VALUES (:report_date, :trend_id, :kind, :trend_name, :platforms,
                :why_now, :momentum, :evidence_links, :raw)
        """,
        items,
    )


def run(dry_run: bool = False, drop_dir: Optional[Path] = None,
        only_dates: Optional[set] = None) -> int:
    """Sweep the drop dir, replace-by-date into the store. Returns 0 on a clean
    parse (a missing drop or an invalid file is a warned no-op, NOT a failure) —
    only an unexpected DB error returns non-zero. only_dates scopes the write
    to those report_dates (precedence still computed dir-wide)."""
    drop = Path(drop_dir) if drop_dir else _default_drop_dir()  # resolve fresh (volume-aware)
    reports, stats = build_reports(drop, only_dates=only_dates)
    print(f"{'DRY-RUN: ' if dry_run else ''}trend_report: {stats['files']} file(s) -> "
          f"{len(reports)} report day(s) ({stats['trends']} trends / {stats['briefs']} briefs); "
          f"skipped {stats['invalid']} invalid.")
    if dry_run:
        print("DRY-RUN: nothing written.")
        return 0
    db.init_db()  # ensures trend_reports/_items exist (CREATE IF NOT EXISTS)
    conn = db.get_connection()
    try:
        now_iso = datetime.now(timezone.utc).isoformat()
        for rd in sorted(reports):
            report, items = reports[rd]
            replace_report(conn, report, items, now_iso)
        conn.commit()
    finally:
        conn.close()
    print(f"wrote/replaced {len(reports)} report day(s) in trend_reports.")
    return 0


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Ingest Daily Trend Report JSON drops into trend_reports/_items "
                    "(read-only against external systems; the JSON is a local drop)."
    )
    parser.add_argument("--dry-run", action="store_true",
                        help="Parse + summarize the drop dir; write nothing.")
    parser.add_argument("--dir", dest="drop_dir", default=None,
                        help=f"Drop directory of daily *.json (default: {DEFAULT_DROP_DIR}).")
    args = parser.parse_args(argv)
    return run(dry_run=args.dry_run, drop_dir=args.drop_dir)


if __name__ == "__main__":
    raise SystemExit(main())

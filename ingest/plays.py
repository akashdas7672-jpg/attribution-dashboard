"""Plays composer — trend_corpus_matches × trend_report_items → plays.

The first consumer of the audited matcher. A play is a JUXTAPOSED intelligence
unit: trend context (verbatim), Founder material (the match's claim + evidence
bundle, archival labeling intact), an asset path, and optionally ONE
platform-matched driver suggestion snapshot. Elements stay separately labeled —
never fused into a recommendation; the human composes.

DISCIPLINE INHERITED, NOT RESTATED: tier and evidence come straight from
trend_corpus_matches (audit record docs/trend-corpus-audit-2026-07-14/). The
evidence bar is the only filter — every Tier A/B match composes a play, no cap.

ASSET PATH (measured over the 26 audited A/B matches): the timestamped YouTube
watch-link is PRIMARY — 26/26 matches carry one. A ClickUp ticket (6/26) and a
Drive link (2/26) are BONUS rungs that raise the score when present; their
absence is normal, not a gap, and the UI must not present it as one.

STATUS MODEL (recorded, never deleted):
  fresh      — composed from a non-fading trend, still on the latest feed
  aged_out   — reason born_fading | trend_fading | dropped_off_feed
  acted / dismissed — MANUAL only (web/plays.py status endpoint); recomposition
               and aging never touch a manual status.
Age-out is evaluated ONLY against days that have a landed report row: a quiet
day (report exists, zero trends) ages fresh plays out; a missing upload does not.

READ-ONLY against every external system; writes only our own plays table.
Idempotent per (trend_id, report_date).
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import List, Optional

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from db import db  # noqa: E402
from ingest.trend_corpus import enabled  # noqa: E402,F401 — same gate: plays derive from matches

# Momentum → weight AT COMPOSITION. The feed stores momentum verbatim (not an
# enum); unknown values are CONSERVATIVE: ranked like 'sustained', and — because
# act-now keys on the literal strings, not this table — never act-now.
MOMENTUM_WEIGHTS = {"spiking": 3.0, "building": 2.0, "sustained": 1.0, "fading": 0.0}
MOMENTUM_UNKNOWN_WEIGHT = 1.0
TIER_WEIGHTS = {"A": 2.0, "B": 1.0}
ASSET_TICKET_BONUS = 0.25
ASSET_DRIVE_BONUS = 0.5

# Recomposition horizon, anchored to the DATA's latest report date (never the
# wall clock — reproducible re-runs). Matches older than this are settled
# history: their plays keep their rows, statuses, and evidence untouched.
COMPOSE_WINDOW_DAYS = 60

# The strings that qualify a fresh play for the act-now strip. Literal on
# purpose: an unrecognized momentum value must never read as urgent.
ACT_NOW_MOMENTUM = ("spiking", "building")


def week_start(d: date) -> date:
    """Sunday of the Sun–Sat team week (mirrors web/deck.py::_week_start)."""
    return d - timedelta(days=(d.weekday() + 1) % 7)


def _parse_date(s: str) -> Optional[date]:
    try:
        return date(int(s[0:4]), int(s[5:7]), int(s[8:10]))
    except (ValueError, IndexError, TypeError):
        return None


def score_play(momentum: Optional[str], tier: str,
               has_ticket: bool, has_drive: bool) -> float:
    m = MOMENTUM_WEIGHTS.get((momentum or "").strip().lower(), MOMENTUM_UNKNOWN_WEIGHT)
    t = TIER_WEIGHTS.get(tier, 1.0)
    a = 1.0 + (ASSET_TICKET_BONUS if has_ticket else 0.0) + (ASSET_DRIVE_BONUS if has_drive else 0.0)
    return round(m * t * a, 4)


def _asset_paths(evidence: dict) -> tuple[Optional[str], Optional[str], Optional[str]]:
    """(watch_url, clickup_url, drive_url) from a match evidence bundle.
    watch_url comes from the TOP channel_material item — the Tier A title video,
    or Tier B's first corroborating passage — always timestamped."""
    cm = evidence.get("channel_material") or []
    pk = evidence.get("published_packaging") or []
    watch = cm[0].get("watch_url") if cm else None
    clickup = next((p.get("clickup_url") for p in pk
                    if p.get("has_ticket") and p.get("clickup_url")), None)
    drive = next((p.get("source_drive_url") for p in pk
                  if p.get("source_drive_url")), None)
    return watch, clickup, drive


def _driver_snapshot(platforms: List[str], drivers_payload: Optional[dict]
                     ) -> tuple[Optional[str], Optional[str], Optional[str]]:
    """ONE platform-matched driver suggestion, snapshotted at composition.

    Snapshot (id + text + as-of date), not a live reference: driver findings
    churn weekly and a play is a dated intelligence unit — a past brief must
    not silently mutate. Platform-matched only: a finding is attached ONLY if
    its platform is one the trend is actually moving on; no match → honestly
    no driver note (an X-only trend gets none while X has no findings)."""
    if not drivers_payload or not drivers_payload.get("enabled"):
        return None, None, None
    wanted = {(p or "").strip().lower() for p in platforms}
    candidates = [f for f in drivers_payload.get("findings") or []
                  if (f.get("platform") or "").lower() in wanted and f.get("suggestion")]
    if not candidates:
        return None, None, None
    best = max(candidates, key=lambda f: (
        f.get("confidence") or 0,
        # None-safe WITHOUT `or` — a factor of 0.0 is a maximal effect, not a
        # missing one, and `0.0 or 1.0` would rank it as no-effect.
        abs((1.0 if f.get("factor") is None else f["factor"]) - 1.0)))
    as_of = (drivers_payload.get("anchor_date")
             or datetime.now(timezone.utc).date().isoformat())
    return best.get("id"), best.get("suggestion"), as_of


def _load_drivers_payload(conn) -> Optional[dict]:
    """The current driver findings, via the same engine the Drivers tab uses.
    Deferred import (web.drivers ↔ web.api at call time) and fully graceful:
    flag off, engine error — anything short of a payload means no driver notes
    this run, never a failed compose."""
    try:
        from web import drivers as web_drivers  # noqa: PLC0415
        if not web_drivers._enabled():
            return None
        return web_drivers.compute(conn, datetime.now(timezone.utc).date())
    except Exception:  # noqa: BLE001 — driver notes are optional garnish
        return None


def compose(conn, drivers_payload: Optional[dict] = None,
            now_iso: Optional[str] = None) -> dict:
    """Compose/refresh plays from every Tier A/B match, then run the aging pass.

    Returns a tally dict. Idempotent: recomposition refreshes derived fields but
    preserves manual statuses (acted/dismissed), aging-pass verdicts, and the
    freshness stamp. The match SELECT is windowed to the recent horizon
    (anchored to the DATA's latest report date, not the wall clock, so re-runs
    are reproducible) — older plays' derived fields are stable by definition
    and their history must never be rewritten wholesale every sync."""
    now = now_iso or datetime.now(timezone.utc).isoformat()

    rows = conn.execute(f"""
        SELECT m.report_date, m.trend_id, m.tier, m.claim, m.evidence,
               m.coverage_through,
               i.trend_name, i.platforms, i.momentum, i.why_now, i.evidence_links
        FROM trend_corpus_matches m
        JOIN trend_report_items i
          ON i.report_date = m.report_date AND i.trend_id = m.trend_id
         AND i.kind = 'trend'
        WHERE m.tier IN ('A', 'B')
          AND m.report_date >= date(
                (SELECT MAX(report_date) FROM trend_reports),
                '-{COMPOSE_WINDOW_DAYS} days')
    """).fetchall()

    existing = {(r["trend_id"], r["report_date"]): dict(r) for r in conn.execute(
        "SELECT trend_id, report_date, created_at, status, status_reason, status_at,"
        "       status_by, freshness, freshness_checked_at, freshness_evidence FROM plays")}

    # A manual mark FOLLOWS its trend across days: the same continuing trend_id
    # charting again tomorrow composes a NEW (trend_id, report_date) row, and the
    # brief renders the latest row — without inheritance, yesterday's "acted"
    # would silently vanish and the play would re-enter act-now un-acted.
    latest_manual: dict = {}
    for (tid, rd_), prev in sorted(existing.items(), key=lambda kv: kv[0][1]):
        if prev["status"] in ("acted", "dismissed"):
            latest_manual[tid] = prev

    tally = {"composed": 0, "preserved_manual": 0, "born_fading": 0, "aged_out": 0}
    composed_fresh: list[tuple[str, str]] = []

    for r in rows:
        key = (r["trend_id"], r["report_date"])
        prev = existing.get(key)
        evidence = json.loads(r["evidence"] or "{}")
        platforms = json.loads(r["platforms"] or "[]")
        watch, clickup, drive = _asset_paths(evidence)
        d_ref, d_note, d_as_of = _driver_snapshot(platforms, drivers_payload)
        momentum = (r["momentum"] or "").strip().lower() or None
        rd = _parse_date(r["report_date"])
        wk = week_start(rd).isoformat() if rd else r["report_date"]
        inherited = latest_manual.get(r["trend_id"])

        if prev and prev["status"] in ("acted", "dismissed"):
            status, reason = prev["status"], prev["status_reason"]
            status_at, status_by = prev["status_at"], prev["status_by"]
            tally["preserved_manual"] += 1
        elif inherited is not None and (prev is None or prev["status"] == "fresh"):
            # New day, same continuing trend, already acted/dismissed -> inherit.
            status, reason = inherited["status"], inherited["status_reason"]
            status_at, status_by = inherited["status_at"], inherited["status_by"]
            tally["preserved_manual"] += 1
        elif momentum == "fading":
            status, reason, status_at, status_by = "aged_out", "born_fading", now, None
            tally["born_fading"] += 1
        elif prev and prev["status"] == "aged_out" and prev["status_reason"] in (
                "trend_fading", "dropped_off_feed"):
            # An aging-pass verdict is history — recomposition must not resurrect
            # it. (born_fading is NOT preserved here: it re-derives from momentum,
            # so a same-day report correction can honestly revise it.)
            status, reason = prev["status"], prev["status_reason"]
            status_at, status_by = prev["status_at"], prev["status_by"]
        else:
            status, reason, status_at, status_by = "fresh", None, now, None

        conn.execute(
            """INSERT OR REPLACE INTO plays
               (trend_id, report_date, week_start, created_at, tier, trend_name,
                platforms, momentum, why_now, evidence_links, claim, evidence,
                coverage_through, asset_watch_url, asset_clickup_url,
                asset_drive_url, driver_ref, driver_note, driver_as_of, score,
                status, status_reason, status_at, status_by,
                freshness, freshness_checked_at, freshness_evidence)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (r["trend_id"], r["report_date"], wk,
             (prev or {}).get("created_at") or now,
             r["tier"], r["trend_name"], r["platforms"], r["momentum"],
             r["why_now"], r["evidence_links"], r["claim"], r["evidence"],
             r["coverage_through"], watch, clickup, drive,
             d_ref, d_note, d_as_of,
             score_play(momentum, r["tier"], bool(clickup), bool(drive)),
             status, reason, status_at, status_by,
             (prev or {}).get("freshness") or "unchecked",
             (prev or {}).get("freshness_checked_at"),
             (prev or {}).get("freshness_evidence")))
        tally["composed"] += 1
        if status == "fresh":
            composed_fresh.append(key)

    # ---- aging pass: evaluated ONLY against days that have a landed report row.
    latest = conn.execute("SELECT MAX(report_date) FROM trend_reports").fetchone()[0]
    if latest:
        on_latest = {r["trend_id"]: (r["momentum"] or "").strip().lower()
                     for r in conn.execute(
                         "SELECT trend_id, momentum FROM trend_report_items "
                         "WHERE report_date = ? AND kind = 'trend'", (latest,))}
        for p in conn.execute("SELECT trend_id, report_date FROM plays "
                              "WHERE status = 'fresh'").fetchall():
            tid = p["trend_id"]
            if tid not in on_latest:
                reason = "dropped_off_feed"
            elif on_latest[tid] == "fading":
                reason = "trend_fading"
            else:
                continue
            conn.execute("UPDATE plays SET status='aged_out', status_reason=?, "
                         "status_at=? WHERE trend_id=? AND report_date=? "
                         "AND status='fresh'", (reason, now, tid, p["report_date"]))
            tally["aged_out"] += 1
            # Prune the EXACT aged key — a sibling report_date of the same trend
            # that stayed fresh must keep its freshness-check eligibility.
            composed_fresh = [k for k in composed_fresh
                              if k != (tid, p["report_date"])]

    conn.commit()
    tally["fresh_keys"] = composed_fresh
    return tally


def run(dry_run: bool = False) -> int:
    """Sync-step entrypoint (mirrors ingest/trend_corpus.py). Graceful: absent
    tables or zero matches are a clean rc=0 no-op — never fails the sync."""
    db.init_db()
    conn = db.get_connection()
    try:
        try:
            n_matches = conn.execute(
                "SELECT COUNT(*) FROM trend_corpus_matches WHERE tier IN ('A','B')"
            ).fetchone()[0]
        except Exception:  # noqa: BLE001 — table absent on an older DB
            print("[plays] trend tables absent — nothing composed (clean no-op).",
                  file=sys.stderr)
            return 0
        if dry_run:
            print(f"DRY-RUN: {n_matches} Tier A/B match(es) would compose plays; "
                  "nothing written.")
            return 0

        # NOTE: compose() runs even at zero matches — the AGING pass inside it
        # must still retire fresh plays whose trend left the feed. Gating it on
        # match count would freeze the act-now strip the day matches dry up.
        tally = compose(conn, drivers_payload=_load_drivers_payload(conn)
                        if n_matches else None)

        # Grok freshness gate — flag-gated (default OFF), budgeted, degrades to
        # 'unchecked' on any error. Confirm/veto/enrich only; it derives its own
        # eligible set from the plays table (never from what this pass touched).
        try:
            from ingest import freshness  # noqa: PLC0415
            freshness.check_plays(conn)
        except Exception as exc:  # noqa: BLE001 — the gate never blocks composition
            print(f"[plays] freshness gate skipped ({exc})", file=sys.stderr)

        print(f"plays: composed {tally['composed']} "
              f"({tally['preserved_manual']} manual statuses preserved, "
              f"{tally['born_fading']} born fading, {tally['aged_out']} aged out).")
        return 0
    finally:
        conn.close()


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(
        description="Compose plays from audited trend→corpus matches "
                    "(writes only the local plays table).")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args(argv)
    return run(dry_run=args.dry_run)


if __name__ == "__main__":
    raise SystemExit(main())

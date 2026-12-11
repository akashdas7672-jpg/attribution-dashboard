"""Assertions that only mean something against the LIVE system.

CI checks code shape. The job ledger (web/job_health) checks that each phase did
work. Neither can see a system that is running, succeeding, and wrong — which is
what Pulse was for five weeks while the matcher's visual signal never fired,
and for months while Drive links went unresolved. Both states were green
everywhere a green was rendered.

So these are the few facts that cannot be true if the system is healthy, checked
against production data rather than fixtures. Each is here because something
actually broke this way:

  asset_coverage      the matcher had a 13% asset-bearing population and nobody
                      noticed for five weeks; it is 93% now. A collapse means
                      Drive, the service account, or the sync phase has stopped.
  reviewable_queue    612 tickets carry an above-tau proposal. Zero means the
                      matcher is running and proposing nothing — the shape the
                      old "suggested" count hid.
  drive_link_gap      the resolve phase is capped per run; a gap that grows past
                      the cap for days means it is not keeping up, which is how
                      the backlog built in the first place.
  job_health          no phase FAILED, STALE, or EMPTY (see web/job_health).

INCONCLUSIVE IS NOT PASS. A.I.R.'s canary refuses to report success unless it
actually sampled, because comparing one worker against itself is exactly what
the broken code did for 79% of reads. The same rule holds here: a check that
could not be evaluated returns "inconclusive" and the overall verdict is
inconclusive, never ok. Silence must never read as health — that is the whole
disease this file treats.
"""
from __future__ import annotations

from typing import Optional

from ingest import predicates as _P

# Floors, not targets. Each sits far below the measured value on 2026-10-01 so a
# normal fluctuation never pages anyone; crossing one means something BROKE.
MIN_ASSET_COVERAGE = 0.50      # measured 0.933
MIN_ABOVE_TAU = 1              # measured 612
MAX_DRIVE_LINK_GAP = 600       # measured 24 in-queue; the phase caps at 200/run


def _check(name, ok, detail, value=None, floor=None) -> dict:
    return {"check": name, "status": ("ok" if ok else "red"), "detail": detail,
            "value": value, "floor": floor}


def _inconclusive(name, exc) -> dict:
    return {"check": name, "status": "inconclusive", "value": None, "floor": None,
            "detail": f"could not evaluate: {type(exc).__name__}: {exc}"}


def run(conn, now: Optional[object] = None) -> dict:
    checks = []

    try:
        from ingest.title_candidates import matchable_orphan_where  # noqa: PLC0415
        from web import vocab  # noqa: PLC0415

        w = matchable_orphan_where(vocab.SCOPE_ASSET_EXPECTED)
        total = conn.execute(f"SELECT COUNT(*) FROM content WHERE {w}").fetchone()[0]
        withasset = conn.execute(
            f"SELECT COUNT(*) FROM content WHERE {w} AND source_drive_url IS NOT NULL "
            "AND source_drive_url <> ''").fetchone()[0]
        if not total:
            checks.append({"check": "asset_coverage", "status": "inconclusive",
                           "value": None, "floor": MIN_ASSET_COVERAGE,
                           "detail": "no matchable tickets to measure"})
        else:
            cov = withasset / total
            checks.append(_check(
                "asset_coverage", cov >= MIN_ASSET_COVERAGE,
                f"{withasset}/{total} matchable tickets carry a Drive asset ({cov:.1%})",
                round(cov, 4), MIN_ASSET_COVERAGE))
    except Exception as exc:  # noqa: BLE001
        checks.append(_inconclusive("asset_coverage", exc))

    try:
        n = conn.execute(
            "SELECT COUNT(DISTINCT content_id) FROM link_suggestions "
            f"WHERE {_P.visible_sql('link_suggestions')} "
            f"AND band = '{_P.BAND_SUGGESTED}'").fetchone()[0]
        checks.append(_check("reviewable_queue", n >= MIN_ABOVE_TAU,
                             f"{n} tickets carry an above-tau proposal", n, MIN_ABOVE_TAU))
    except Exception as exc:  # noqa: BLE001
        checks.append(_inconclusive("reviewable_queue", exc))

    try:
        from ingest.drive_link_backfill import _targets  # noqa: PLC0415

        gap = len(_targets(conn, "corpus", False, None))
        checks.append(_check("drive_link_gap", gap <= MAX_DRIVE_LINK_GAP,
                             f"{gap} in-scope unlinked tickets still missing a Drive link",
                             gap, MAX_DRIVE_LINK_GAP))
    except Exception as exc:  # noqa: BLE001
        checks.append(_inconclusive("drive_link_gap", exc))

    try:
        from web import job_health as JH  # noqa: PLC0415

        rep = JH.report(conn)
        bad = [j["job"] for j in rep["jobs"] if j["verdict"] in ("FAILED", "STALE", "EMPTY")]
        checks.append(_check("job_health", not bad,
                             ("every phase OK" if not bad else f"not OK: {', '.join(bad)}"),
                             rep["overall"], "ok"))
    except Exception as exc:  # noqa: BLE001
        checks.append(_inconclusive("job_health", exc))

    red = [c for c in checks if c["status"] == "red"]
    unknown = [c for c in checks if c["status"] == "inconclusive"]
    # ORDER MATTERS. A red is a red even if something else was inconclusive; but
    # an all-green run with an unevaluated check is NOT a pass.
    overall = "red" if red else ("inconclusive" if unknown else "ok")
    return {"overall": overall, "checked": len(checks),
            "red": [c["check"] for c in red],
            "inconclusive": [c["check"] for c in unknown],
            "checks": checks}

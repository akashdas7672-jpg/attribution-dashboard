"""Second Chances — weekly chance summary over CONFIRMED chains. Read-only.

One grain: the CHANCE ROW — a confirmed-chain member at publish-order
position >= 2. Definitions are locked by docs/sc-views-recon-2026-08-07
(reviewed 2026-08-08) and are not re-derived here:

  * a chance "happened" at the retry post's published_at, bucketed to the
    ET calendar day (db.db.week_day — the deck's week convention v2) and
    Sunday-Saturday weeks;
  * chain position comes from confirmed pairs only (the same
    _confirmed_components the card surface groups by, so the two surfaces
    can never disagree on membership or moment ids);
  * North Star is VIEWS_TARGETS (second_chances.py:66) with the Instagram
    trial bar applied per leg (:81, :662) — FOUR outcomes, never collapsed:
    hit / miss / no_target / unreported. A NULL effective-views figure is
    unreported, NEVER a miss; a RECORDED ZERO is also unreported (the
    surface's zero-honesty rule: a flat 0 is a measurement gap, not an
    audience) and additionally counted in `zero` so the distinct state
    stays visible.

The counts are a FLOOR: chains exist only where a human confirmed a pair,
so recent weeks rise retroactively as the pairing queue is worked. The
payload carries the live pending-pair count so the UI can say so with a
real number, never a hardcoded one.

No editor attribution of any kind reaches this payload (same prohibition
as the card surface).
"""
from __future__ import annotations

import sqlite3
from datetime import date, datetime, timedelta, timezone
from typing import Callable, Optional
from zoneinfo import ZoneInfo

from fastapi import FastAPI, Query

from db import db as dbmod
from web import second_chances as sc

_ET = ZoneInfo("America/New_York")
POSITION_CAP = 5          # 5 renders as "5th+"
DEFAULT_WEEKS = 8
_CHUNK = 300


def _week_start(day_iso: str) -> Optional[str]:
    """Sunday (ISO date) of the Sun-Sat week containing an ET calendar day.
    week_day() degrades a malformed stamp to its 10-char prefix rather than
    raising; the same rule holds here — a bad row skips, it never takes the
    whole strip down (review finding #1: one malformed published_at anywhere
    in any confirmed chain must not 500 the surface)."""
    try:
        d = date.fromisoformat(day_iso)
    except ValueError:
        return None
    return (d - timedelta(days=(d.weekday() + 1) % 7)).isoformat()


def _compact(n) -> str:
    """Honest compact notation: one decimal under 10 units (1.3M, 6.4K),
    integers above (642K, 131K), raw under 1,000. Display rounding only —
    the exact figure rides the hover, and the just-under guard (>=99.5% of
    goal) fires BEFORE this ever renders a miss as its goal."""
    for div, suf in ((1_000_000, "M"), (1_000, "K")):
        if n >= div * 0.9995:              # 999.5K promotes to 1.0M, never "1,000K"
            v = n / div
            out = f"{v:.1f}{suf}" if v < 10 else f"{round(v):,}{suf}"
            return out.replace("10.0", "10") if out.startswith("10.0") else out
    return f"{n:,}"


def stat_sentence(outcome: str, views, target, trial: bool,
                  prior_views) -> str:
    """The tile's ONLY stat, in plain language — served so the UI cannot grow
    a second computation path. ABSOLUTE numbers ambient-wide (operator,
    2026-08-09): misses read "131K of its 1M goal"; hits KEEP the multiple
    form ("6.4× its 100K goal — hit" — multiples read naturally; stated
    choice) with "hit its 1M goal" under 1.05×. The just-under guard
    (>=99.5%) outranks compact display so a miss can never read as its goal
    reached. Unreported/zero are sentences, never a 0 or a gap."""
    goal = None
    if target is not None:
        size = (f"{target / 1_000_000:g}M" if target >= 1_000_000
                else f"{target / 1_000:g}K")
        goal = f"{size} {'trial bar' if trial else 'goal'}"
    if outcome == "unreported":
        return ("recorded 0 — figure suspect" if views == 0
                else "— views not reported yet")
    if outcome == "no_target":
        if prior_views and views:
            r = views / prior_views
            if r >= 1.05:
                return f"{r:.1f}× what the last attempt got"
            if r >= 1:
                return "about what the last attempt got"
            if r >= 0.995:
                return "just under what the last attempt got"
            # display-collision guard (review #2): when both sides compact to
            # the SAME string with a real gap ("1.0M of the last attempt's
            # 1.0M"), fall back to exact figures — never displayed parity.
            cv, cp = _compact(views), _compact(prior_views)
            if cv == cp:
                return f"{views:,} of the last attempt's {prior_views:,}"
            return f"{cv} of the last attempt's {cp}"
        return "no target for this platform"
    if outcome == "hit":
        r = views / target
        return (f"{r:.1f}× its {goal} — hit" if r >= 1.05
                else f"hit its {goal}")
    # miss: absolute compact. The just-under guard is DISPLAY-equality-based,
    # not ratio-only (review HIGH: 89,549 of a 90K goal compacts to "90K" —
    # the K-band rounding window is ±500 absolute, wider than 0.5% of the
    # one sub-100K target): a miss must never display as its goal string.
    size = goal.split(" ")[0]
    disp = _compact(views)
    if views / target >= 0.995 or disp == size:
        return f"just under its {goal}"
    return f"{disp} of its {goal}"


def _empty_bucket() -> dict:
    return {"total": 0, "hit": 0, "miss": 0, "no_target": 0,
            "unreported": 0, "zero": 0}


def compute_weekly(conn: sqlite3.Connection, as_of_day: str, *,
                   weeks: int = DEFAULT_WEEKS,
                   position: Optional[int] = None,
                   platform: Optional[str] = None,
                   outcome: Optional[str] = None) -> dict:
    """The weekly summary + the chance rows behind it (one grain, no second
    computation for the UI to disagree with). `as_of_day` is an ET calendar
    day (injected for reproducibility, like sc.compute's as_of)."""
    members, _prov, _conf = sc._confirmed_components(conn)

    ids = sorted({m for mem in members.values() for m in mem})
    detail: dict[str, dict] = {}
    from web import api  # noqa: PLC0415 — request-time, mirrors sc.compute
    # Origin rides along when the provenance migration has landed; a DB that
    # predates it (the api.py:192 contract — the API must serve correctly
    # against a pre-init_db copy) degrades to origin-less rows, never a 500.
    has_sc_origin = any(r[1] == "sc_origin" for r in conn.execute(
        "PRAGMA table_info(content)"))
    origin_sel = "ct.sc_origin AS sc_origin" if has_sc_origin else "NULL AS sc_origin"
    # media_liveness (the SC surface's own probe cache) marks removed/
    # unavailable posts — the honest "not live" signal we HAVE. Unprobed
    # posts count live (no fabricated deaths); probed-dead ones don't.
    has_liveness = bool(conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='media_liveness'"
    ).fetchone())
    for i in range(0, len(ids), _CHUNK):
        chunk = ids[i:i + _CHUNK]
        ph = ",".join("?" * len(chunk))
        for r in conn.execute(
            f"""{api.LATEST_METRICS_CTE}
            SELECT p.post_id, p.platform, p.published_at,
                   {api.EFFECTIVE_VIEWS_SQL} AS eff_views,
                   {origin_sel},
                   {"ml.status AS live_status" if has_liveness else "NULL AS live_status"}
            FROM posts p LEFT JOIN lm ON lm.post_id = p.post_id
            LEFT JOIN content ct ON ct.content_id = p.content_id
                 AND ct.origin = 'clickup'
            {"LEFT JOIN media_liveness ml ON ml.post_id = p.post_id" if has_liveness else ""}
            WHERE p.post_id IN ({ph})""", chunk):
            detail[r["post_id"]] = dict(r)

    # window: the `weeks` most recent Sun-Sat weeks, newest containing as_of
    cur_start = date.fromisoformat(_week_start(as_of_day))
    week_starts = [(cur_start - timedelta(days=7 * i)).isoformat()
                   for i in range(weeks)]
    window_lo = week_starts[-1]

    # the BAND's trial window, verbatim (trailing 90d excluding the last 14):
    # tile sentences and the card's trial chip must never name different bars
    # for the same post (review #5). Chances outside that window judge on the
    # main bar — exactly as the band's own legs do.
    as_of_d = date.fromisoformat(as_of_day)
    trial_ids = sc._instagram_trial_ids(
        conn, (as_of_d - timedelta(days=90)).isoformat(),
        (as_of_d - timedelta(days=14)).isoformat())

    all_rows = []
    for root, mem in members.items():
        ms = [detail[m] for m in mem if m in detail and detail[m]["published_at"]]
        ms.sort(key=lambda d: d["published_at"])
        for i, d in enumerate(ms):
            if i == 0:
                continue                       # position 1 = the original run
            day = dbmod.week_day(d["published_at"])
            if not day:
                continue
            ws = _week_start(day)
            if ws is None:
                continue
            pos = min(i + 1, POSITION_CAP)
            tgt = sc.VIEWS_TARGETS.get(d["platform"])
            is_trial = d["platform"] == "instagram" and d["post_id"] in trial_ids
            if is_trial:
                tgt = sc.TRIAL_VIEWS_TARGET_INSTAGRAM
            v = d["eff_views"]
            if v is None or v == 0:
                # zero-honesty outranks target-absence: a recorded 0 is a
                # measurement gap on EVERY platform (review #3 — it must
                # never reach the vs-prior form as a fake real figure).
                oc, is_zero = "unreported", v == 0
            elif tgt is None:
                oc, is_zero = "no_target", False
            elif v >= tgt:
                oc, is_zero = "hit", False
            else:
                oc, is_zero = "miss", False
            # same-channel prior only (the band's rule — cross-channel raw
            # comparisons lie); feeds the vs-prior sentence when no target.
            prior = next((p2["eff_views"] for p2 in reversed(ms[:i])
                          if p2["platform"] == d["platform"] and p2["eff_views"]), None)
            all_rows.append({
                "moment_id": root, "post_id": d["post_id"],
                "platform": d["platform"], "position": pos,
                "week_start": ws, "day": day, "outcome": oc,
                "zero": is_zero, "target": tgt, "views": v,
                "trial": is_trial,
                "origin": d.get("sc_origin"),
                "stat_sentence": stat_sentence(oc, v, tgt, is_trial, prior),
                "in_window": window_lo <= ws <= week_starts[0],
                # published AND not probe-confirmed dead (unprobed = live;
                # never a fabricated death) — meaningful once drafted-
                # unpublished tickets and removals exist, honest today.
                "live": bool(d["published_at"]) and (d.get("live_status")
                        not in ("removed", "unavailable")),
            })

    # the all-time bar: UNfiltered, unwindowed — context, not a query result
    alltime = {
        "chances": len(all_rows),
        "live": sum(1 for r in all_rows if r["live"]),
        "hits": sum(1 for r in all_rows if r["outcome"] == "hit"),
    }
    rows = [r for r in all_rows if r["in_window"]]

    if position is not None:
        rows = [r for r in rows if r["position"] == min(position, POSITION_CAP)]
    if platform:
        rows = [r for r in rows if r["platform"] == platform]
    if outcome:
        rows = [r for r in rows if r["outcome"] == outcome]

    weeks_out = []
    by_week = {ws: {} for ws in week_starts}
    for r in rows:
        by_week[r["week_start"]].setdefault(r["position"], _empty_bucket())
        b = by_week[r["week_start"]][r["position"]]
        b["total"] += 1
        b[r["outcome"]] += 1
        if r["zero"]:
            b["zero"] += 1
    for ws in week_starts:                     # newest first by construction
        positions = {str(p): b for p, b in sorted(by_week[ws].items())}
        totals = _empty_bucket()
        for b in by_week[ws].values():
            for k in totals:
                totals[k] += b[k]
        weeks_out.append({
            "week_start": ws,
            "week_end": (date.fromisoformat(ws) + timedelta(days=6)).isoformat(),
            "partial": ws == week_starts[0] and as_of_day <= (
                date.fromisoformat(ws) + timedelta(days=6)).isoformat(),
            "positions": positions, "totals": totals,
        })

    try:
        pending = conn.execute(
            "SELECT COUNT(*) FROM moment_pairs WHERE decision IS NULL"
        ).fetchone()[0]
    except sqlite3.Error:
        pending = None                          # absent table: floor note degrades
    try:
        # The SECOND gate on recent weeks. The matcher (moment_pairs_backfill)
        # is a manual one-off, not a cron: with the queue at zero, recent weeks
        # stay empty until it runs again, because nothing has been PROPOSED —
        # confirming cannot raise them. Naming only the pending count implied
        # the opposite (diagnosed 2026-08-19: 502 cohort posts published from
        # Aug 2 had zero proposals, and the last run was 2026-07-30).
        last_matched = conn.execute(
            "SELECT MAX(created_at) FROM moment_pairs").fetchone()[0]
    except sqlite3.Error:
        last_matched = None

    return {
        "as_of": as_of_day, "weeks": weeks_out, "rows": rows,
        # every chance, unwindowed and UNfiltered — the tile rail's source
        # (sentences + origins for old chances too); `rows` stays the windowed,
        # filterable slice the weekly table sums (the #61 contract).
        "rows_all": all_rows,
        "alltime": alltime,
        # True when any server-side filter shaped `rows` — universal-sounding
        # copy (the no-hit banner) must not render over a filtered slice.
        "rows_filtered": bool(position is not None or platform or outcome),
        "pending_pairs": pending,
        "last_matched_at": last_matched,
        "floor_note": _floor_note(pending, last_matched),
    }


def _floor_note(pending, last_matched) -> str:
    """Both gates on the counts, named honestly — served, never re-derived."""
    parts = ["Counts include confirmed chains only."]
    if pending is not None:
        parts.append(f"{pending} pair{'' if pending == 1 else 's'} pending review")
    if last_matched:
        parts.append(f"last matched {_short_day(last_matched)}")
    if len(parts) > 1:
        return (parts[0] + " " + " · ".join(parts[1:])
                + " — new chances appear after the next matcher run.")
    # both gates unreadable (absent table): the sentence still has to stand
    return parts[0] + " New chances appear after the next matcher run."


def _short_day(ts: str) -> str:
    """'2026-07-30T14:13:30Z' -> 'Jul 30'. The raw stamp on a dashboard line
    reads like noise; the month-day is the operator-legible form."""
    try:
        return date.fromisoformat(str(ts)[:10]).strftime("%b %-d")
    except ValueError:
        return str(ts)[:10]


def attach(app: FastAPI, db_conn: Callable) -> None:
    """Wire GET /api/second-chances/weekly. Injection mirrors
    second_chances.attach — no import cycle."""

    @app.get("/api/second-chances/weekly")
    def sc_weekly(weeks: int = Query(DEFAULT_WEEKS, ge=1, le=26),
                  position: Optional[int] = Query(None, ge=2, le=POSITION_CAP),
                  platform: Optional[str] = Query(None),
                  outcome: Optional[str] = Query(None)) -> dict:
        if outcome is not None and outcome not in (
                "hit", "miss", "no_target", "unreported"):
            return {"error": f"unknown outcome {outcome!r}", "weeks": [],
                    "rows": [], "pending_pairs": None}
        as_of = datetime.now(timezone.utc).astimezone(_ET).date().isoformat()
        with db_conn() as conn:
            return compute_weekly(conn, as_of, weeks=weeks, position=position,
                                  platform=platform, outcome=outcome)

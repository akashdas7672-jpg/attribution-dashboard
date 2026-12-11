"""/api/plays — the weekly brief + act-now feed + status writes.

Read side: the Ideas tab's "This week's plays" (Sun–Sat team weeks), the
act-now strip (fresh ∧ momentum literally spiking/building), the archive of
past weeks, and the accountability rows. Every JSON column is parsed
server-side so the client renders objects, never re-parses strings.

Write side: ONE endpoint — manual mark-as-acted / dismissed / undo. VDOM-local
(writes only our own plays table, like deck_shoutouts), stamped with the
signed-in session email for the audit trail. Aging and composition remain the
composer's job; this endpoint can never create or delete a play.

Honest empty states, not padding: a week with nothing says how many trends
were tracked and that none cleared the evidence bar; a deployment whose trend
tables have never landed says that instead of rendering zeros as facts.
"""
from __future__ import annotations

import json
from datetime import date, datetime, timedelta, timezone
from typing import Optional

from fastapi import HTTPException, Request
from pydantic import BaseModel

from ingest.plays import ACT_NOW_MOMENTUM, week_start

_ARCHIVE_WEEKS = 8
_JSON_FIELDS = ("platforms", "evidence_links", "evidence", "freshness_evidence")
_MANUAL_STATUSES = ("acted", "dismissed", "fresh")   # fresh = undo a manual mark


def _row_to_play(r) -> dict:
    p = dict(r)
    for f in _JSON_FIELDS:
        try:
            p[f] = json.loads(p[f]) if p[f] else None
        except (TypeError, ValueError):
            p[f] = None
    return p


def _dedupe_latest(rows: list[dict]) -> list[dict]:
    """One card per trend: the LATEST report's play wins the render; earlier
    rows remain in the archive/history (decision 2 of the slice-1 recon)."""
    latest: dict[str, dict] = {}
    for p in rows:
        cur = latest.get(p["trend_id"])
        if cur is None or p["report_date"] > cur["report_date"]:
            latest[p["trend_id"]] = p
    return sorted(latest.values(), key=lambda p: (-p["score"], p["trend_id"]))


class PlayStatusBody(BaseModel):
    trend_id: str
    report_date: str
    status: str


def attach(app, db_conn, session_email) -> None:
    """Injection mirrors web/deck.py / web/drivers.py — no import cycle."""

    @app.get("/api/plays")
    def plays_brief(scope: Optional[str] = None) -> dict:
        today = datetime.now(timezone.utc).date()
        with db_conn() as conn:
            if scope == "act_now":
                # The Overview chip's slice: fresh rows only (a small set by
                # construction) — it must never pay for the whole brief's
                # archive weeks and evidence bundles.
                try:
                    fresh = [_row_to_play(r) for r in conn.execute(
                        "SELECT * FROM plays WHERE status='fresh' "
                        "ORDER BY report_date DESC")]
                except Exception:  # noqa: BLE001 — trend tables never landed
                    return {"tables_present": False, "act_now": []}
                return {"tables_present": True, "act_now": _dedupe_latest(
                    [p for p in fresh
                     if p["freshness"] != "stale"
                     and (p["momentum"] or "").strip().lower() in ACT_NOW_MOMENTUM])}

            try:
                rows = [_row_to_play(r) for r in conn.execute(
                    "SELECT * FROM plays ORDER BY report_date DESC")]
                # The brief's week is anchored to the DATA — the week of the
                # latest LANDED report, not the wall clock. The feed is T+1, so
                # on a Sunday "this week" (of today) is always empty and would
                # render an abstain over a brief full of Saturday's fresh plays.
                latest_rd = conn.execute(
                    "SELECT MAX(report_date) FROM trend_reports").fetchone()[0]
                wk = week_start(date.fromisoformat(latest_rd)) if latest_rd \
                    else week_start(today)
                tracked = conn.execute(
                    "SELECT COUNT(DISTINCT trend_id) FROM trend_report_items "
                    "WHERE kind='trend' AND report_date >= ? AND report_date <= ?",
                    (wk.isoformat(), (wk + timedelta(days=6)).isoformat())).fetchone()[0]
                feed_days = conn.execute(
                    "SELECT COUNT(*) FROM trend_reports").fetchone()[0]
            except Exception:  # noqa: BLE001 — trend tables never landed here
                return {"tables_present": False, "week": _week_info(week_start(today)),
                        "plays": [], "act_now": [], "archive": [],
                        "accountability": [], "tracked": 0,
                        "note": ("No trend feed has landed on this deployment — "
                                 "plays compose from the daily trend report once "
                                 "uploads begin.")}

            this_week = [p for p in rows if p["week_start"] == wk.isoformat()]
            # Act-now: fresh, LITERALLY spiking/building, and not vetoed by the
            # freshness gate — a Grok 'stale' verdict demotes the card in the
            # brief; letting it keep an ACT NOW badge would undo the veto.
            act_now = [p for p in rows
                       if p["status"] == "fresh"
                       and p["freshness"] != "stale"
                       and (p["momentum"] or "").strip().lower() in ACT_NOW_MOMENTUM]

            past = [p for p in rows if p["week_start"] < wk.isoformat()]
            weeks: dict[str, list] = {}
            for p in past:
                weeks.setdefault(p["week_start"], []).append(p)
            archive = [{"week": _week_info(date.fromisoformat(w)),
                        "plays": _dedupe_latest(weeks[w])}
                       for w in sorted(weeks, reverse=True)[:_ARCHIVE_WEEKS]]

            return {
                "tables_present": True,
                "feed_days": feed_days,
                "week": _week_info(wk),
                "tracked": tracked,
                "plays": _dedupe_latest(this_week),
                "act_now": _dedupe_latest(act_now),
                "archive": archive,
                # Accountability rows render from PAST weeks only — a play gets
                # its blunt line once its week is over, not while it's live.
                "accountability": [
                    {"trend_id": p["trend_id"], "report_date": p["report_date"],
                     "trend_name": p["trend_name"], "tier": p["tier"],
                     "week_start": p["week_start"], "status": p["status"],
                     "status_reason": p["status_reason"], "status_by": p["status_by"]}
                    for w in archive for p in w["plays"]],
            }

    @app.post("/api/plays/status")
    def set_play_status(body: PlayStatusBody, request: Request) -> dict:
        status = (body.status or "").strip().lower()
        if status not in _MANUAL_STATUSES:
            raise HTTPException(status_code=422,
                                detail=f"status must be one of {_MANUAL_STATUSES}")
        who = session_email(request)
        now = datetime.now(timezone.utc).isoformat()
        reason = "manual" if status in ("acted", "dismissed") else "manual_undo"
        # Short-lived READ-WRITE connection (the deck_shoutouts write pattern):
        # the app's shared db_conn runs PRAGMA query_only, so the one VDOM-local
        # write opens its own connection and closes it immediately.
        from db import db as dbmod  # noqa: PLC0415 — write path only
        conn = dbmod.get_connection()
        try:
            if status == "fresh":
                # "fresh" is strictly the UNDO of a manual mark. An auto-aged
                # play must not be resurrectable from the UI — the composer
                # would just re-age it next sync, an inconsistent flicker.
                cur = conn.execute(
                    "UPDATE plays SET status=?, status_reason=?, status_at=?, status_by=? "
                    "WHERE trend_id=? AND report_date=? AND status IN ('acted','dismissed')",
                    (status, reason, now, who, body.trend_id, body.report_date))
                if cur.rowcount == 0:
                    exists = conn.execute(
                        "SELECT 1 FROM plays WHERE trend_id=? AND report_date=?",
                        (body.trend_id, body.report_date)).fetchone()
                    raise HTTPException(
                        status_code=409 if exists else 404,
                        detail="only a manual acted/dismissed mark can be undone"
                        if exists else "no such play")
            else:
                cur = conn.execute(
                    "UPDATE plays SET status=?, status_reason=?, status_at=?, status_by=? "
                    "WHERE trend_id=? AND report_date=?",
                    (status, reason, now, who, body.trend_id, body.report_date))
                if cur.rowcount == 0:
                    raise HTTPException(status_code=404, detail="no such play")
            conn.commit()
            row = conn.execute("SELECT status, status_reason, status_at, status_by "
                               "FROM plays WHERE trend_id=? AND report_date=?",
                               (body.trend_id, body.report_date)).fetchone()
            return dict(row)
        finally:
            conn.close()


def _week_info(wk: date) -> dict:
    end = wk + timedelta(days=6)
    # Manual day formatting — strftime's no-pad "%-d" is a glibc/BSD extension.
    label = f"{wk.strftime('%b')} {wk.day} – {end.strftime('%b')} {end.day}"
    return {"start": wk.isoformat(), "end": end.isoformat(), "label": label}

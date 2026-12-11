"""Lightweight usage visibility — who's actually using the app.

Small, not surveillance-grade: one row per email with first/last seen, a login
count, and four action counters (tickets created / accepts / dismissals /
syncs). Lives in its OWN sqlite file on the volume (usage.db beside
sync_state.json), deliberately NOT in attribution.db — it is hosted-born state
that must survive the manual DB-sync runbook's wholesale pushes, the same
reasoning that put dismissals in review_state.db.

Populate:
  * record_login(email)  — the OAuth callback (a real sign-in event).
  * touch(email)         — any authenticated /api/* activity, throttled to at
                           most one write per email per ~5 minutes (in-process
                           clock; a restart just writes once more).
  * bump(email, action)  — the action sites: ticket create, review accept,
                           dismissal, sync start.

Every entry point is never-raise: usage is decoration, and a usage failure
must never break a login or an action. Local dev with auth unconfigured has
no email — calls are skipped, so the table only ever holds real colleagues.

On first creation the table is BACKFILLED from the audit trails that already
exist (match_proposals.accepted_by_user, review_state.db dismissed_by, the
sync state's started_by) so the panel isn't empty on arrival; login counts
before today are honestly unknowable and start at 0.
"""
from __future__ import annotations

import json
import os
import sqlite3
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from db import db

ACTIONS = ("tickets_created", "accepts", "dismissals", "syncs")
TOUCH_THROTTLE_S = 300

# email -> monotonic time of the last persisted touch (in-process throttle —
# the point is to not hit sqlite on every request, not perfect accounting).
_last_touch: dict[str, float] = {}


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _db_path() -> Path:
    """usage.db beside sync_state.json: env override -> the volume when the
    data DB lives on it -> var/ locally (same resolution as web/syncjob.py)."""
    override = os.environ.get("USAGE_DB_PATH")
    if override:
        return Path(override)
    db_dir = db.get_db_path().parent
    if str(db_dir) == "/data":
        return db_dir / "usage.db"
    p = Path(__file__).resolve().parent.parent / "var"
    p.mkdir(parents=True, exist_ok=True)
    return p / "usage.db"


def _review_state_path() -> Path:
    """Mirrors web/review.py's review_state.db location (not imported — review
    pulls the matcher stack, far too heavy for the auth gate's import chain)."""
    default = Path(__file__).resolve().parent.parent / "var" / "review_media"
    return Path(os.environ.get("REVIEW_MEDIA_DIR") or default) / "review_state.db"


def _sync_state_path() -> Path:
    """Mirrors web/syncjob._state_path (same reasoning as above)."""
    override = os.environ.get("SYNC_STATE_PATH")
    if override:
        return Path(override)
    db_dir = db.get_db_path().parent
    if str(db_dir) == "/data":
        return db_dir / "sync_state.json"
    return Path(__file__).resolve().parent.parent / "var" / "sync_state.json"


def _conn() -> sqlite3.Connection:
    path = _db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    fresh = not path.exists()
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.execute(
        "CREATE TABLE IF NOT EXISTS user_activity ("
        " email           TEXT PRIMARY KEY,"
        " first_seen      TEXT,"
        " last_seen       TEXT,"
        " login_count     INTEGER NOT NULL DEFAULT 0,"
        " tickets_created INTEGER NOT NULL DEFAULT 0,"
        " accepts         INTEGER NOT NULL DEFAULT 0,"
        " dismissals      INTEGER NOT NULL DEFAULT 0,"
        " syncs           INTEGER NOT NULL DEFAULT 0)")
    if fresh:
        _backfill(conn)
    return conn


def _merge(conn, email: str, *, first: Optional[str] = None, last: Optional[str] = None,
           logins: int = 0, **counts) -> None:
    """Upsert one email: first_seen keeps the MIN, last_seen the MAX, counters add."""
    adds = {a: int(counts.get(a, 0)) for a in ACTIONS}
    conn.execute(
        """
        INSERT INTO user_activity (email, first_seen, last_seen, login_count,
            tickets_created, accepts, dismissals, syncs)
        VALUES (:email, :first, :last, :logins, :tickets_created, :accepts, :dismissals, :syncs)
        ON CONFLICT(email) DO UPDATE SET
          first_seen      = COALESCE(MIN(user_activity.first_seen, excluded.first_seen),
                                     user_activity.first_seen, excluded.first_seen),
          last_seen       = COALESCE(MAX(user_activity.last_seen, excluded.last_seen),
                                     user_activity.last_seen, excluded.last_seen),
          login_count     = user_activity.login_count     + excluded.login_count,
          tickets_created = user_activity.tickets_created + excluded.tickets_created,
          accepts         = user_activity.accepts         + excluded.accepts,
          dismissals      = user_activity.dismissals      + excluded.dismissals,
          syncs           = user_activity.syncs           + excluded.syncs
        """,
        {"email": email, "first": first, "last": last, "logins": logins, **adds})


def _usable(email: Optional[str]) -> Optional[str]:
    """Real colleague emails only — local-dev 'anonymous'/empty never lands."""
    e = (email or "").strip().lower()
    return e if e and e not in ("anonymous", "unknown") else None


# --------------------------------------------------------------------------- #
# Entry points (never-raise)
# --------------------------------------------------------------------------- #
def record_login(email: Optional[str]) -> bool:
    e = _usable(email)
    if not e:
        return False
    try:
        now = _now_iso()
        with _conn() as conn:
            _merge(conn, e, first=now, last=now, logins=1)
            conn.commit()
        _last_touch[e] = time.monotonic()
        return True
    except Exception as exc:  # noqa: BLE001 — usage must never break a login
        print(f"[usage] record_login failed: {exc!r}", file=sys.stderr)
        return False


def touch(email: Optional[str]) -> bool:
    """last_seen heartbeat from authenticated API activity, throttled."""
    e = _usable(email)
    if not e:
        return False
    mono = time.monotonic()
    if mono - _last_touch.get(e, -TOUCH_THROTTLE_S) < TOUCH_THROTTLE_S:
        return False
    _last_touch[e] = mono  # claim the slot first — a failure shouldn't retry-storm
    try:
        now = _now_iso()
        with _conn() as conn:
            _merge(conn, e, first=now, last=now)
            conn.commit()
        return True
    except Exception as exc:  # noqa: BLE001
        print(f"[usage] touch failed: {exc!r}", file=sys.stderr)
        return False


def bump(email: Optional[str], action: str) -> bool:
    """Count a real action (always writes — actions are rarer than touches)."""
    e = _usable(email)
    if not e or action not in ACTIONS:
        return False
    try:
        now = _now_iso()
        with _conn() as conn:
            _merge(conn, e, first=now, last=now, **{action: 1})
            conn.commit()
        _last_touch[e] = time.monotonic()
        return True
    except Exception as exc:  # noqa: BLE001
        print(f"[usage] bump({action}) failed: {exc!r}", file=sys.stderr)
        return False


def rows() -> list[dict]:
    """The table, most recently active first — GET /api/usage's payload."""
    try:
        with _conn() as conn:
            return [dict(r) for r in conn.execute(
                "SELECT email, first_seen, last_seen, login_count,"
                "       tickets_created, accepts, dismissals, syncs "
                "FROM user_activity ORDER BY last_seen DESC, email ASC")]
    except Exception as exc:  # noqa: BLE001
        print(f"[usage] rows failed: {exc!r}", file=sys.stderr)
        return []


# --------------------------------------------------------------------------- #
# One-time backfill from the audit trails that predate this table
# --------------------------------------------------------------------------- #
def _backfill(conn) -> None:
    """Seed from what's knowable: accept stamps, dismissal stamps, the sync
    state's starter. Each source is best-effort — a missing table/file is a
    fresh deployment, not an error."""
    try:  # accepts — match_proposals audit stamps (attribution.db)
        adb = db.get_connection()
        try:
            for r in adb.execute(
                "SELECT accepted_by_user u, COUNT(DISTINCT orphan_content_id) n,"
                "       MIN(accepted_at) f, MAX(accepted_at) l "
                "FROM match_proposals WHERE accepted_at IS NOT NULL "
                "GROUP BY accepted_by_user"
            ):
                e = _usable(r["u"])
                if e:
                    _merge(conn, e, first=r["f"], last=r["l"], accepts=int(r["n"]))
        finally:
            adb.close()
    except Exception:  # noqa: BLE001 — no table / no columns / no DB yet
        pass
    try:  # dismissals — review_state.db
        rs = _review_state_path()
        if rs.is_file():
            rconn = sqlite3.connect(rs)
            rconn.row_factory = sqlite3.Row
            try:
                for r in rconn.execute(
                    "SELECT dismissed_by u, COUNT(DISTINCT orphan_content_id) n,"
                    "       MIN(dismissed_at) f, MAX(dismissed_at) l "
                    "FROM dismissals WHERE dismissed_by IS NOT NULL GROUP BY dismissed_by"
                ):
                    e = _usable(r["u"])
                    if e:
                        _merge(conn, e, first=r["f"], last=r["l"], dismissals=int(r["n"]))
            finally:
                rconn.close()
    except Exception:  # noqa: BLE001
        pass
    try:  # the last sync's starter — a single state file, so at most one event
        ss = _sync_state_path()
        if ss.is_file():
            state = json.loads(ss.read_text())
            e = _usable(state.get("started_by"))
            at = state.get("finished_at") or state.get("started_at")
            if e and at:
                _merge(conn, e, first=state.get("started_at"), last=at, syncs=1)
    except Exception:  # noqa: BLE001
        pass
    conn.commit()

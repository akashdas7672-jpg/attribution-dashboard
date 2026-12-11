"""Channels registry + effective-dated ownership.

The registry is the general, in-Dome-editable model of WHO owns WHICH channel WHEN:

    channels          — one row per (platform, handle) account, or a whole platform
    channel_ownership — person + inclusive [effective_from .. effective_to] ranges

Semantics are strict: ownership is time-bounded. A post attributes to whoever owned
its channel ON THE POST'S UTC DATE (substr(published_at,1,10) — the same date
vocabulary every panel filters by). The ASSIGN action therefore never rewrites
closed ranges: it closes the open range at (handover - 1 day) and opens a new one,
so an April–May post attributes to the April–May owner forever. Historical
corrections (the seed is a starting point, not truth) are separate explicit
row-level actions (ownership/update, ownership/delete) — not reassignment.

Resolution precedence for a post: a kind='handle' owner (exact platform+handle
match) wins; a kind='platform' owner covers every post on that platform with no
handle-level owner that day. Overlapping ranges are legal — the team genuinely
assigns some surfaces to several people at once — and every concurrent owner gets
credit; the UI marks shared channels.

Reads ride the injected query-only db_conn and DEGRADE SAFELY pre-migration
(ready:false + empty lists, never a 500 — the /api/pipeline discipline). Writes are
the write-through pattern: a short-lived read-write db.get_connection(); member-tier
(session) with created_by audit stamps; NOT behind WRITE_ENABLED (that flag governs
ClickUp writes — this only writes the app's OWN SQLite, same policy as /api/sync).
Boot migration (`python -m db.db` in the entrypoint) creates the tables; the write
path self-heals with db.init_db() when they're missing (idempotent).
"""
from __future__ import annotations

import re
import sqlite3
from datetime import date, datetime, timezone
from typing import Callable, Optional

from fastapi import FastAPI, HTTPException, Request
from pydantic import BaseModel

from db import db

# posts.platform vocabulary (ingest-normalized). The add-form validates against it so
# a typo'd platform can't silently orphan a channel from its posts.
KNOWN_PLATFORMS = (
    "tiktok", "youtube", "x", "linkedin", "facebook", "threads",
    "instagram", "snapchat", "substack", "bluesky", "podcast",
)

_TABLES = ("channels", "channel_ownership")


def _slug(text: str) -> str:
    # str.isalnum(), not [a-z0-9]: several tracked accounts are Arabic-script
    # ("المؤسس الأول") — an ASCII-only slug collapses them all to "unnamed"
    # (or onto a Latin sibling's id) and misbinds their ownership.
    s = "".join(ch if ch.isalnum() else "-" for ch in (text or "").lower())
    s = re.sub(r"-+", "-", s).strip("-")
    return s or "unnamed"


def handle_key(text: Optional[str]) -> str:
    """The drift-tolerant join key between channels.handle and posts.handle.

    posts.handle is the Sprout profile DISPLAY NAME at ingest time, and profiles
    get renamed — the live DB carries "Bright Side" vs "BrightSide" and
    "Founder the Operator" vs "foundertheoperator" for the same accounts. Lowercasing
    and dropping separators/punctuation makes those one channel, and also lets a
    doc-seeded "@moalt.moments" match a future Sprout name "MoAlt Moments".
    Unicode alphanumerics are KEPT (str.isalnum) — Arabic-script accounts must
    not collapse to '' or collide with Latin names ("FounderHQ Video Experience
    بالعربي" is a different account than "FounderHQ Video Experience")."""
    return "".join(ch for ch in (text or "").lower() if ch.isalnum())


def channel_id_for(platform: Optional[str], handle: Optional[str], kind: str) -> str:
    if kind == "platform":
        return f"platform:{_slug(platform or '')}"
    return f"{_slug(platform or 'unknown')}:{_slug(handle or '')}"


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _valid_date(value: str, field: str) -> str:
    try:
        return date.fromisoformat(value).isoformat()
    except (TypeError, ValueError):
        raise HTTPException(status_code=422, detail=f"{field} must be YYYY-MM-DD")


def _post_attribution_ready(conn: sqlite3.Connection) -> bool:
    """The per-post splitter's output table exists (boot-migrated). Probed per
    request so pre-migration DBs serve the original ownership-only query."""
    return bool(conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='post_attribution'"
    ).fetchone())


def registry_ready(conn: sqlite3.Connection) -> bool:
    """Both registry tables exist. Probed per request (sqlite_master, cheap) so a
    pre-migration DB serves empty results instead of a 500."""
    rows = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name IN (?, ?)", _TABLES
    ).fetchall()
    return len(rows) == len(_TABLES)


# --------------------------------------------------------------------------- #
# Input models
# --------------------------------------------------------------------------- #
class ChannelInputs(BaseModel):
    display_name: str
    platform: str
    handle: Optional[str] = None      # required for kind='handle'
    kind: str = "handle"              # 'handle' | 'platform'
    brand: Optional[str] = None
    notes: Optional[str] = None


class ChannelUpdateInputs(BaseModel):
    channel_id: str
    display_name: Optional[str] = None
    platform: Optional[str] = None
    handle: Optional[str] = None
    brand: Optional[str] = None
    notes: Optional[str] = None
    is_active: Optional[bool] = None


class AssignInputs(BaseModel):
    channel_id: str
    person_id: str
    effective_from: str               # inclusive YYYY-MM-DD (the handover date)
    note: Optional[str] = None
    # True = ADD a co-owner without closing the open range(s) — for genuinely shared
    # surfaces. Default is the strict reassign: close-and-open.
    additional: bool = False


class EndInputs(BaseModel):
    channel_id: str
    effective_to: str                 # inclusive YYYY-MM-DD (last owned day)
    person_id: Optional[str] = None   # limit the close to one co-owner


class OwnershipUpdateInputs(BaseModel):
    ownership_id: int
    effective_from: Optional[str] = None
    effective_to: Optional[str] = None    # "" clears back to open/current
    note: Optional[str] = None


class OwnershipDeleteInputs(BaseModel):
    ownership_id: int


# --------------------------------------------------------------------------- #
# Write-side helpers (short-lived read-write connection; the read API stays
# PRAGMA query_only)
# --------------------------------------------------------------------------- #
def _write_conn() -> sqlite3.Connection:
    conn = db.get_connection()
    if not registry_ready(conn):
        # Self-heal a not-yet-migrated DB the same way boot does (idempotent).
        conn.close()
        db.init_db()
        conn = db.get_connection()
    return conn


def _require_person(conn: sqlite3.Connection, person_id: str) -> sqlite3.Row:
    row = conn.execute(
        "SELECT person_id, display_name FROM people WHERE person_id = ?", (person_id,)
    ).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail=f"unknown person: {person_id}")
    return row


def _require_channel(conn: sqlite3.Connection, channel_id: str) -> sqlite3.Row:
    row = conn.execute(
        "SELECT * FROM channels WHERE channel_id = ?", (channel_id,)
    ).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail=f"unknown channel: {channel_id}")
    return row


def _reject_identity_collision(conn: sqlite3.Connection, platform: str, handle: str,
                               exclude_channel_id: Optional[str] = None) -> None:
    """The ownership join keys channels by (platform, handle_key) — the exact
    unique index can't see spelling variants of the same account, and two rows
    with one identity would silently double-count its posts across owners. 409
    any add/edit whose drift-tolerant key collides with an existing channel."""
    key = handle_key(handle)
    for row in conn.execute(
            "SELECT channel_id, handle FROM channels WHERE kind = 'handle' AND platform = ?",
            (platform,)):
        if row["channel_id"] == exclude_channel_id:
            continue
        if handle_key(row["handle"]) == key:
            raise HTTPException(status_code=409, detail=(
                f"'{handle}' is the same account as already-registered "
                f"'{row['handle']}' ({row['channel_id']}) — spelling variants "
                "share one channel; edit that one instead"))


def assign_owner(conn: sqlite3.Connection, channel_id: str, person_id: str,
                 effective_from: str, *, note: Optional[str] = None,
                 source: str = "ui", created_by: Optional[str] = None,
                 additional: bool = False) -> dict:
    """The close-and-open reassignment (shared by the endpoint and the seed script).

    Closes every OPEN range at (effective_from - 1 day) unless `additional`, then
    opens the new range. Refuses when an open range STARTS on/after the handover
    date — closing it would create a negative range and silently rewrite history;
    that situation is a correction (ownership/update), not a reassignment.
    """
    effective_from = _valid_date(effective_from, "effective_from")
    open_rows = conn.execute(
        "SELECT ownership_id, person_id, effective_from FROM channel_ownership "
        "WHERE channel_id = ? AND effective_to IS NULL", (channel_id,)
    ).fetchall()
    closed = []
    if additional and any(r["person_id"] == person_id for r in open_rows):
        raise HTTPException(status_code=422,
                            detail=f"{person_id} already has an open range on this channel")
    if not additional:
        for row in open_rows:
            if row["person_id"] == person_id and row["effective_from"] <= effective_from:
                raise HTTPException(status_code=422, detail=(
                    f"{person_id} already owns this channel (open since "
                    f"{row['effective_from']})"))
            if row["effective_from"] >= effective_from:
                raise HTTPException(status_code=422, detail=(
                    f"an open range starts {row['effective_from']}, on/after the handover "
                    f"date {effective_from} — closing it would rewrite history. Correct "
                    "the existing range instead (edit/delete), then assign."))
        for row in open_rows:
            conn.execute(
                "UPDATE channel_ownership SET effective_to = date(?, '-1 day') "
                "WHERE ownership_id = ?", (effective_from, row["ownership_id"]))
            closed.append(row["ownership_id"])
    try:
        cur = conn.execute(
            "INSERT INTO channel_ownership (channel_id, person_id, effective_from, "
            "effective_to, source, note, created_at, created_by) VALUES (?,?,?,NULL,?,?,?,?)",
            (channel_id, person_id, effective_from, source, note, _now_iso(), created_by))
    except sqlite3.IntegrityError:
        # the person/channel vanished between the existence check and the write
        # (e.g. a concurrent suppression sweep) — a conflict, not a server error
        raise HTTPException(status_code=409, detail=(
            "person or channel disappeared while assigning — refresh and retry"))
    return {"ownership_id": cur.lastrowid, "closed": closed}


def _owner_rows(conn: sqlite3.Connection, channel_ids: Optional[list] = None) -> dict:
    """Current owners (range covers today) per channel_id. Today is the UTC
    calendar date — the same vocabulary as posts.published_at prefixes and the
    posting board's anchor, so 'current' can't disagree with attribution."""
    today = datetime.now(timezone.utc).date().isoformat()
    sql = (
        "SELECT o.channel_id, o.ownership_id, o.person_id, o.effective_from, "
        "o.effective_to, o.source, o.note, pe.display_name, pe.is_automated "
        "FROM channel_ownership o LEFT JOIN people pe ON pe.person_id = o.person_id "
        "WHERE o.effective_from <= ? AND (o.effective_to IS NULL OR o.effective_to >= ?) "
        "ORDER BY o.effective_from"
    )
    out: dict[str, list] = {}
    for r in conn.execute(sql, (today, today)):
        if channel_ids is not None and r["channel_id"] not in channel_ids:
            continue
        out.setdefault(r["channel_id"], []).append({
            "ownership_id": r["ownership_id"], "person_id": r["person_id"],
            "name": r["display_name"] or r["person_id"],
            "is_automated": bool(r["is_automated"] or 0),
            "effective_from": r["effective_from"], "effective_to": r["effective_to"],
            "source": r["source"], "note": r["note"],
        })
    return out


# --------------------------------------------------------------------------- #
# Weekly posting tracker SQL — the OWNERSHIP lens: post -> its channel -> whoever
# owned that channel on the post's date -> aggregate per owner per Sun-Sat week.
# A parallel lens to the credits/post_key system, NOT a replacement: credits say
# who MADE the content, this says who RAN the account it was posted to. Like the
# rest of the per-person surfaces it is aggregate-for-planning ("who posted how
# much this week"), never an editor-vs-editor ranking.
#
# Precedence: a kind='handle' owner (drift-tolerant handle_key match) wins; a
# kind='platform' owner covers that platform's posts with no handle-level owner
# that day. Concurrent owners each get full credit (shared channels are marked
# in the registry UI). DISTINCT before aggregation so duplicate channel rows
# for one account can't double-count a post.
#
# Impressions honesty: lm.impressions stays NULLABLE end to end. SUM skips NULLs
# (and is itself NULL when nothing reported — YouTube reports no impressions at
# all), and COUNT(impressions) says how many of the cell's posts reported, so
# the UI can mark partial coverage instead of fabricating a 0.
# --------------------------------------------------------------------------- #
def _board_cte(extra_filter: str, with_post_attribution: bool = False) -> str:
    from web import api  # noqa: PLC0415 — request-time: single source of truth, no cycle

    excluded = ", ".join(f"'{f}'" for f in api.EXCLUDED_FORMATS)
    # Per-post override (the shared-channel splitter, ingest/publer.py): a post
    # whose scheduler is KNOWN per-post (Publer seat / Perplexity signature)
    # attributes to that person — via='post' — and is EXCLUDED from the
    # channel-ownership tiers, so a shared channel's co-owners no longer both
    # get full credit for it. Posts the splitter could not attribute (surfaced
    # buckets, or channels with no Publer coverage) flow through ownership
    # exactly as before. Gated on the table existing (pre-migration DBs serve
    # the original query verbatim).
    scheduled_cte = """
scheduled AS (
  SELECT s.*, pa.person_id, 'post' AS via
  FROM scoped s
  JOIN post_attribution pa ON pa.post_id = s.post_id AND pa.person_id IS NOT NULL
),""" if with_post_attribution else ""
    not_scheduled = ("\n    AND NOT EXISTS (SELECT 1 FROM scheduled sc WHERE sc.post_id = s.post_id)"
                     if with_post_attribution else "")
    owned_union = (" UNION ALL SELECT * FROM scheduled" if with_post_attribution else "")
    return f"""
{api.LATEST_METRICS_CTE},
scoped AS (
  -- week_day() = the v2 ET week convention (db.db, registered on every connection):
  -- both the range filter and the derived Sun-of-week move together with it.
  SELECT p.post_id, p.platform, p.handle,
         week_day(p.published_at) AS d,
         date(week_day(p.published_at),
              '-' || strftime('%w', week_day(p.published_at)) || ' days') AS week_start,
         lm.impressions AS impressions
  FROM posts p
  JOIN lm ON lm.post_id = p.post_id
  WHERE substr(p.published_at, 1, 10) BETWEEN date(?, '-1 day') AND date(?, '+1 day')
    AND week_day(p.published_at) BETWEEN ? AND ?
    AND COALESCE(p.post_format, '') NOT IN ({excluded})
    {extra_filter}
),{scheduled_cte}
handle_owned AS (
  SELECT s.*, o.person_id, 'handle' AS via
  FROM scoped s
  JOIN channels ch ON ch.kind = 'handle' AND ch.platform = s.platform
                   AND COALESCE(s.handle, '') != '' AND COALESCE(ch.handle, '') != ''
                   AND handle_key(ch.handle) = handle_key(s.handle)
  JOIN channel_ownership o ON o.channel_id = ch.channel_id
   AND o.effective_from <= s.d AND (o.effective_to IS NULL OR o.effective_to >= s.d)
  WHERE 1=1{not_scheduled}
),
platform_owned AS (
  SELECT s.*, o.person_id, 'platform' AS via
  FROM scoped s
  JOIN channels pc ON pc.kind = 'platform' AND pc.platform = s.platform
  JOIN channel_ownership o ON o.channel_id = pc.channel_id
   AND o.effective_from <= s.d AND (o.effective_to IS NULL OR o.effective_to >= s.d)
  WHERE NOT EXISTS (SELECT 1 FROM handle_owned h WHERE h.post_id = s.post_id){not_scheduled}
),
owned AS (
  SELECT DISTINCT post_id, week_start, impressions, platform, handle, person_id, via
  FROM (SELECT * FROM handle_owned UNION ALL SELECT * FROM platform_owned{owned_union})
)
"""


def _cell(posts: int, impressions, reported: int) -> dict:
    """One tracker cell: content count + associated impressions, honestly.
    impressions is None when NO post in the cell reported the metric; `reported`
    (posts that did report) lets the UI mark partial coverage as a floor."""
    return {"posts": posts,
            "impressions": int(impressions) if impressions is not None else None,
            "reported": reported}


# --------------------------------------------------------------------------- #
# attach — wired from web.api by injection (import-cycle-free, like review/deck)
# --------------------------------------------------------------------------- #
def attach(app: FastAPI, db_conn: Callable, session_email: Optional[Callable] = None) -> None:
    _who = session_email or (lambda _req: None)

    def _week_scaffold(weeks: int, start: Optional[str] = None,
                       end: Optional[str] = None):
        """The board's week columns, newest first — two modes, one week definition
        (web/deck.py's Sun–Sat helpers, never redefined here):

        * `weeks` mode (start/end absent): the N most-recent weeks anchored at
          today, clamped 1..26 — exactly the original behavior.
        * range mode (BOTH start and end, YYYY-MM-DD): every Sun–Sat week of the
          snapped range — start snaps DOWN to its containing week's Sunday, end
          UP to its containing week's Saturday, so mid-week inputs expand to
          whole weeks. start > end self-corrects by swapping (the UI's
          setRangeCustom convention). The 26-week cap survives: an over-long
          range serves the 26 most recent weeks and says so via the window.

        Returns (deck, labels, bounds, week_meta, window). `window` is the
        honesty contract: start/end are the RESOLVED bounds actually served
        (snapped, post-truncation), weeks the served column count, truncated
        whether older weeks were dropped by the cap, requested_start/_end the
        swap-normalized inputs (null in weeks mode) so a truncated reply can
        still show what was asked for. One-sided start/end is a 422; a malformed
        date is a 422 (via _valid_date + real-calendar parse)."""
        from web import deck  # noqa: PLC0415 — the ONE Sun-Sat week definition

        if (start is None) != (end is None):
            raise HTTPException(status_code=422, detail=(
                "start and end must be given together (YYYY-MM-DD)"))
        if start is not None:
            s = date.fromisoformat(_valid_date(start, "start"))
            e = date.fromisoformat(_valid_date(end, "end"))
            if s > e:
                s, e = e, s
            total = (deck._week_start(e) - deck._week_start(s)).days // 7 + 1
            labels = deck._recent_weeks(e, min(total, 26))  # newest first
            requested = {"requested_start": s.isoformat(),
                         "requested_end": e.isoformat()}
            truncated = total > 26
        else:
            n = max(1, min(int(weeks or 10), 26))
            labels = deck._recent_weeks(datetime.now(timezone.utc).date(), n)
            requested = {"requested_start": None, "requested_end": None}
            truncated = False
        bounds = {lb: deck._week_bounds(lb) for lb in labels}
        week_meta = [{"label": lb, "start": bounds[lb][0], "end": bounds[lb][1]}
                     for lb in labels]
        window = {"start": bounds[labels[-1]][0], "end": bounds[labels[0]][1],
                  "weeks": len(labels), "truncated": truncated, **requested}
        return deck, labels, bounds, week_meta, window

    def _board_args(bounds, labels, platform):
        # Four window params: the padded substr PREFILTER pair (performance — bounds the
        # week_day UDF's row set) then the exact week_day membership pair (semantics).
        w_start, w_end = bounds[labels[-1]][0], bounds[labels[0]][1]
        extra, args = "", [w_start, w_end, w_start, w_end]
        if platform:
            extra = "AND p.platform = ?"
            args.append(platform.strip().lower())
        return extra, args

    @app.get("/api/postingboard")
    def postingboard(weeks: int = 10, platform: Optional[str] = None,
                     start: Optional[str] = None, end: Optional[str] = None) -> dict:
        """The weekly posting tracker: who posted how much this week. Per owner
        per Sun-Sat week (the deck's team convention, via web/deck.py's helpers):
        content count + those posts' impressions, over posts to channels they
        owned ON THE POST'S DATE. Aggregate-for-planning, never a ranking —
        rows order by volume with automated entities after humans on ties (the
        resolver precedent). Degrades to ready:false pre-migration; the reply
        formats every panel excludes are excluded here too. Give BOTH start and
        end (YYYY-MM-DD) for a custom range snapped to whole Sun–Sat weeks (see
        _week_scaffold); otherwise `weeks` behaves exactly as always."""
        deck, labels, bounds, week_meta, window = _week_scaffold(weeks, start, end)

        with db_conn() as conn:
            if not registry_ready(conn):
                return {"ready": False, "weeks": week_meta, "rows": [], "unowned": {},
                        "window": window}
            conn.create_function("handle_key", 1, handle_key, deterministic=True)
            extra, args = _board_args(bounds, labels, platform)
            cte = _board_cte(extra, with_post_attribution=_post_attribution_ready(conn))

            by_person: dict[str, dict] = {}
            for r in conn.execute(cte + """
                SELECT o.person_id, o.week_start,
                       COUNT(DISTINCT o.post_id) AS posts,
                       SUM(o.impressions)        AS impressions,
                       COUNT(o.impressions)      AS reported
                FROM owned o
                GROUP BY o.person_id, o.week_start
            """, args):
                if not r["week_start"]:
                    continue  # malformed published_at prefix — never 500 a read
                label = deck._week_label(date.fromisoformat(r["week_start"]))
                if label not in bounds:
                    continue
                row = by_person.setdefault(r["person_id"], {
                    "person_id": r["person_id"], "weeks": {},
                    "total_posts": 0, "total_impressions": None, "total_reported": 0})
                row["weeks"][label] = _cell(r["posts"], r["impressions"], r["reported"])
                row["total_posts"] += r["posts"]
                row["total_reported"] += r["reported"]
                if r["impressions"] is not None:
                    row["total_impressions"] = (row["total_impressions"] or 0) + int(r["impressions"])

            unowned: dict[str, dict] = {}
            for r in conn.execute(cte + """
                SELECT s.week_start,
                       COUNT(DISTINCT s.post_id) AS posts,
                       SUM(s.impressions)        AS impressions,
                       COUNT(s.impressions)      AS reported
                FROM scoped s
                WHERE NOT EXISTS (SELECT 1 FROM owned o WHERE o.post_id = s.post_id)
                GROUP BY s.week_start
            """, args):
                if not r["week_start"]:
                    continue  # malformed published_at prefix — never 500 a read
                label = deck._week_label(date.fromisoformat(r["week_start"]))
                if label in bounds:
                    unowned[label] = _cell(r["posts"], r["impressions"], r["reported"])

            names = {r["person_id"]: r for r in conn.execute(
                "SELECT person_id, display_name, is_automated FROM people")}

        rows = []
        for pid, row in by_person.items():
            pe = names.get(pid)
            row["name"] = (pe["display_name"] if pe else None) or pid
            row["is_automated"] = bool(pe["is_automated"] or 0) if pe else False
            rows.append(row)
        # Volume order (count, then impressions); on exact ties automated
        # entities sit after humans — inline with humans, never above on a tie.
        rows.sort(key=lambda r: (-r["total_posts"], -(r["total_impressions"] or 0),
                                 r["is_automated"], r["name"].lower()))
        return {"ready": True, "weeks": week_meta, "rows": rows, "unowned": unowned,
                "window": window}

    @app.get("/api/postingboard/{person_id}")
    def postingboard_person(person_id: str, weeks: int = 10,
                            platform: Optional[str] = None,
                            start: Optional[str] = None,
                            end: Optional[str] = None) -> dict:
        """Per-handle drill-down for one owner: the SAME attribution as the
        rollup (same CTE), grouped by the handle actually posted to. via =
        'handle' (owned account) or 'platform' (caught by their whole-platform
        fallback ownership — the handle shown is the real one posted to).
        start/end take the same snapped custom range as the rollup, so the
        drawer always covers exactly the columns the board shows."""
        deck, labels, bounds, week_meta, window = _week_scaffold(weeks, start, end)
        with db_conn() as conn:
            if not registry_ready(conn):
                return {"ready": False, "person": None, "weeks": week_meta,
                        "handles": [], "window": window}
            pe = conn.execute(
                "SELECT person_id, display_name, is_automated FROM people "
                "WHERE person_id = ?", (person_id,)).fetchone()
            if not pe:
                raise HTTPException(status_code=404, detail=f"unknown person: {person_id}")
            conn.create_function("handle_key", 1, handle_key, deterministic=True)
            extra, args = _board_args(bounds, labels, platform)
            cte = _board_cte(extra, with_post_attribution=_post_attribution_ready(conn))

            by_handle: dict[tuple, dict] = {}
            for r in conn.execute(cte + """
                SELECT o.platform, o.handle, o.via, o.week_start,
                       COUNT(DISTINCT o.post_id) AS posts,
                       SUM(o.impressions)        AS impressions,
                       COUNT(o.impressions)      AS reported
                FROM owned o
                WHERE o.person_id = ?
                GROUP BY o.platform, o.handle, o.via, o.week_start
            """, (*args, person_id)):
                if not r["week_start"]:
                    continue  # malformed published_at prefix — never 500 a read
                label = deck._week_label(date.fromisoformat(r["week_start"]))
                if label not in bounds:
                    continue
                key = (r["platform"], r["handle"], r["via"])
                row = by_handle.setdefault(key, {
                    "platform": r["platform"], "handle": r["handle"], "via": r["via"],
                    "weeks": {}, "total_posts": 0, "total_impressions": None,
                    "total_reported": 0})
                row["weeks"][label] = _cell(r["posts"], r["impressions"], r["reported"])
                row["total_posts"] += r["posts"]
                row["total_reported"] += r["reported"]
                if r["impressions"] is not None:
                    row["total_impressions"] = (row["total_impressions"] or 0) + int(r["impressions"])

        handles = sorted(by_handle.values(),
                         key=lambda h: (-h["total_posts"], -(h["total_impressions"] or 0),
                                        h["platform"], (h["handle"] or "").lower()))
        return {"ready": True,
                "person": {"person_id": pe["person_id"],
                           "name": pe["display_name"] or pe["person_id"],
                           "is_automated": bool(pe["is_automated"] or 0)},
                "weeks": week_meta, "handles": handles, "window": window}

    @app.get("/api/registry")
    def registry() -> dict:
        """Every channel + its current owner(s) + light posting stats, plus the
        people list for the assign picker. ready:false (never a 500) before the
        boot migration has created the tables."""
        with db_conn() as conn:
            if not registry_ready(conn):
                return {"ready": False, "channels": [], "people": [], "platforms": []}
            channels = [dict(r) for r in conn.execute(
                "SELECT * FROM channels ORDER BY is_active DESC, platform, "
                "COALESCE(handle, ''), display_name")]
            owners = _owner_rows(conn)
            # Light posting stats keyed exactly like the ownership join:
            # (platform, handle_key) for handle rows — drift-tolerant, so renamed
            # Sprout profiles aggregate onto one channel — whole platform for
            # platform rows.
            handle_stats: dict = {}
            for r in conn.execute(
                    "SELECT platform, handle, COUNT(*) AS posts, "
                    "MAX(substr(published_at, 1, 10)) AS last_posted "
                    "FROM posts WHERE handle IS NOT NULL AND handle != '' "
                    "GROUP BY platform, handle"):
                key = (r["platform"], handle_key(r["handle"]))
                hit = handle_stats.get(key)
                if hit:
                    hit["posts"] += r["posts"]
                    # last_posted is NULL when every post in a variant group is
                    # undated (scheduled/kliper rows) — never let that 500 a read
                    hit["last_posted"] = max(
                        filter(None, (hit["last_posted"], r["last_posted"])), default=None)
                else:
                    handle_stats[key] = {"posts": r["posts"], "last_posted": r["last_posted"]}
            platform_stats = {r["platform"]: r for r in conn.execute(
                "SELECT platform, COUNT(*) AS posts, "
                "MAX(substr(published_at, 1, 10)) AS last_posted "
                "FROM posts GROUP BY platform")}
            for ch in channels:
                stats = (platform_stats.get(ch["platform"]) if ch["kind"] == "platform"
                         else handle_stats.get((ch["platform"], handle_key(ch["handle"]))))
                ch["posts_total"] = stats["posts"] if stats else 0
                ch["last_posted"] = stats["last_posted"] if stats else None
                ch["owners"] = owners.get(ch["channel_id"], [])
            people = [dict(r) for r in conn.execute(
                "SELECT person_id, display_name AS name, is_automated, active "
                "FROM people ORDER BY display_name COLLATE NOCASE")]
            platforms = sorted({c["platform"] for c in channels if c["platform"]}
                               | set(KNOWN_PLATFORMS))
        return {"ready": True, "channels": channels, "people": people,
                "platforms": platforms}

    @app.get("/api/registry/channel/{channel_id}")
    def registry_channel(channel_id: str) -> dict:
        """One channel + its FULL ownership timeline (newest first) — the audit
        surface for corrections."""
        with db_conn() as conn:
            if not registry_ready(conn):
                return {"ready": False, "channel": None, "history": []}
            ch = _require_channel(conn, channel_id)
            history = [dict(r) for r in conn.execute(
                "SELECT o.*, pe.display_name AS person_name, pe.is_automated "
                "FROM channel_ownership o LEFT JOIN people pe ON pe.person_id = o.person_id "
                "WHERE o.channel_id = ? "
                "ORDER BY o.effective_from DESC, o.ownership_id DESC", (channel_id,))]
        return {"ready": True, "channel": dict(ch), "history": history}

    @app.post("/api/registry/channel")
    def registry_add_channel(inputs: ChannelInputs, request: Request = None) -> dict:
        """Register a channel. Member-tier; writes only our own SQLite."""
        kind = (inputs.kind or "handle").strip().lower()
        if kind not in ("handle", "platform"):
            raise HTTPException(status_code=422, detail="kind must be 'handle' or 'platform'")
        platform = (inputs.platform or "").strip().lower()
        if platform not in KNOWN_PLATFORMS:
            raise HTTPException(status_code=422, detail=(
                f"unknown platform '{platform}' — expected one of {', '.join(KNOWN_PLATFORMS)}"))
        handle = (inputs.handle or "").strip() or None
        if kind == "handle" and not handle:
            raise HTTPException(status_code=422, detail="handle is required for kind='handle'")
        name = (inputs.display_name or "").strip()
        if not name:
            raise HTTPException(status_code=422, detail="display_name is required")
        channel_id = channel_id_for(platform, handle, kind)
        conn = _write_conn()
        try:
            if kind == "handle":
                _reject_identity_collision(conn, platform, handle)
            try:
                conn.execute(
                    "INSERT INTO channels (channel_id, display_name, platform, handle, "
                    "kind, brand, is_active, source, notes, created_at) "
                    "VALUES (?,?,?,?,?,?,1,'ui',?,?)",
                    (channel_id, name, platform, None if kind == "platform" else handle,
                     kind, (inputs.brand or "").strip() or None,
                     (inputs.notes or "").strip() or None, _now_iso()))
            except sqlite3.IntegrityError:
                raise HTTPException(status_code=409, detail=(
                    f"channel already registered for {platform} / {handle or '(platform)'}"))
            conn.commit()
        finally:
            conn.close()
        return {"created": True, "channel_id": channel_id}

    @app.post("/api/registry/channel/update")
    def registry_update_channel(inputs: ChannelUpdateInputs, request: Request = None) -> dict:
        """Edit registry metadata (rename, fix the join handle, brand, active flag).
        Ownership history is untouched — it hangs off the stable channel_id."""
        conn = _write_conn()
        try:
            row = _require_channel(conn, inputs.channel_id)
            sets, args = [], []
            platform = row["platform"]
            if inputs.platform is not None:
                platform = inputs.platform.strip().lower()
                if platform not in KNOWN_PLATFORMS:
                    raise HTTPException(status_code=422, detail=f"unknown platform '{platform}'")
                sets.append("platform = ?"); args.append(platform)
            if inputs.display_name is not None:
                name = inputs.display_name.strip()
                if not name:
                    raise HTTPException(status_code=422, detail="display_name cannot be empty")
                sets.append("display_name = ?"); args.append(name)
            handle = row["handle"]
            if inputs.handle is not None:
                handle = inputs.handle.strip() or None
                if row["kind"] == "handle" and not handle:
                    raise HTTPException(status_code=422, detail=(
                        "a handle channel needs a non-empty handle — deactivate it instead"))
                sets.append("handle = ?"); args.append(handle)
            if row["kind"] == "handle" and (inputs.handle is not None
                                            or inputs.platform is not None):
                _reject_identity_collision(conn, platform, handle,
                                           exclude_channel_id=inputs.channel_id)
            if inputs.brand is not None:
                sets.append("brand = ?"); args.append(inputs.brand.strip() or None)
            if inputs.notes is not None:
                sets.append("notes = ?"); args.append(inputs.notes.strip() or None)
            if inputs.is_active is not None:
                sets.append("is_active = ?"); args.append(1 if inputs.is_active else 0)
            if not sets:
                raise HTTPException(status_code=422, detail="nothing to update")
            try:
                conn.execute(f"UPDATE channels SET {', '.join(sets)} WHERE channel_id = ?",
                             (*args, inputs.channel_id))
            except sqlite3.IntegrityError:
                raise HTTPException(status_code=409, detail=(
                    "another channel already claims that (platform, handle)"))
            conn.commit()
        finally:
            conn.close()
        return {"updated": True, "channel_id": inputs.channel_id}

    @app.post("/api/registry/assign")
    def registry_assign(inputs: AssignInputs, request: Request = None) -> dict:
        """Assign/reassign ownership from a handover date. Strict semantics: closes
        the open range at (handover - 1 day) and opens the new one — history is
        never rewritten, so past attribution stays correct. `additional` adds a
        co-owner instead of closing."""
        conn = _write_conn()
        try:
            _require_channel(conn, inputs.channel_id)
            _require_person(conn, inputs.person_id)
            out = assign_owner(
                conn, inputs.channel_id, inputs.person_id, inputs.effective_from,
                note=(inputs.note or "").strip() or None, source="ui",
                created_by=_who(request), additional=inputs.additional)
            conn.commit()
        finally:
            conn.close()
        return {"assigned": True, **out}

    @app.post("/api/registry/end")
    def registry_end(inputs: EndInputs, request: Request = None) -> dict:
        """Close the open range(s) at an inclusive last-owned day, with no successor
        (channel goes unowned from the next day)."""
        effective_to = _valid_date(inputs.effective_to, "effective_to")
        conn = _write_conn()
        try:
            _require_channel(conn, inputs.channel_id)
            rows = conn.execute(
                "SELECT ownership_id, person_id, effective_from FROM channel_ownership "
                "WHERE channel_id = ? AND effective_to IS NULL", (inputs.channel_id,)
            ).fetchall()
            if inputs.person_id:
                rows = [r for r in rows if r["person_id"] == inputs.person_id]
            if not rows:
                raise HTTPException(status_code=404, detail="no open ownership to end")
            for row in rows:
                if row["effective_from"] > effective_to:
                    raise HTTPException(status_code=422, detail=(
                        f"range starts {row['effective_from']} — cannot end before it starts"))
            for row in rows:
                conn.execute("UPDATE channel_ownership SET effective_to = ? "
                             "WHERE ownership_id = ?", (effective_to, row["ownership_id"]))
            conn.commit()
        finally:
            conn.close()
        return {"ended": True, "closed": [r["ownership_id"] for r in rows]}

    @app.post("/api/registry/ownership/update")
    def registry_ownership_update(inputs: OwnershipUpdateInputs,
                                  request: Request = None) -> dict:
        """CORRECTION of a recorded range (wrong seed, typo'd date) — distinct from
        reassignment, which never touches existing rows."""
        conn = _write_conn()
        try:
            row = conn.execute("SELECT * FROM channel_ownership WHERE ownership_id = ?",
                               (inputs.ownership_id,)).fetchone()
            if not row:
                raise HTTPException(status_code=404,
                                    detail=f"unknown ownership row: {inputs.ownership_id}")
            new_from = (_valid_date(inputs.effective_from, "effective_from")
                        if inputs.effective_from is not None else row["effective_from"])
            if inputs.effective_to is None:
                new_to = row["effective_to"]
            else:
                new_to = (_valid_date(inputs.effective_to, "effective_to")
                          if inputs.effective_to != "" else None)
            if new_to is not None and new_to < new_from:
                raise HTTPException(status_code=422,
                                    detail="effective_to is before effective_from")
            note = inputs.note if inputs.note is not None else row["note"]
            conn.execute(
                "UPDATE channel_ownership SET effective_from = ?, effective_to = ?, "
                "note = ? WHERE ownership_id = ?",
                (new_from, new_to, note, inputs.ownership_id))
            conn.commit()
        finally:
            conn.close()
        return {"updated": True, "ownership_id": inputs.ownership_id}

    @app.post("/api/registry/ownership/delete")
    def registry_ownership_delete(inputs: OwnershipDeleteInputs,
                                  request: Request = None) -> dict:
        """CORRECTION: remove a range that should never have existed."""
        conn = _write_conn()
        try:
            cur = conn.execute("DELETE FROM channel_ownership WHERE ownership_id = ?",
                               (inputs.ownership_id,))
            if not cur.rowcount:
                raise HTTPException(status_code=404,
                                    detail=f"unknown ownership row: {inputs.ownership_id}")
            conn.commit()
        finally:
            conn.close()
        return {"deleted": True, "ownership_id": inputs.ownership_id}

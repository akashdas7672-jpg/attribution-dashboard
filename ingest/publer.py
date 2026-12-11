"""Publer per-post scheduling provenance — the shared-channel splitter's feed.

READ-ONLY against Publer (GETs only; the token never leaves the environment).
Writes only our own SQLite: publer_posts (raw per-post rows incl. the
scheduling seat), publer_seats (seat -> person mapping, held as DATA), and
publer_post_links (the resolved join to our posts table).

Why this exists (recon 2026-07-09): on shared channels (FVVE FB first) the
channel-level ownership rule miscredits ~19% of posts. Publer's per-post `user`
is 99.7% ground truth for WHO SCHEDULED each post — but the ids need care:

  * status/link posts:  post_link = facebook.com/{page}_{story} — the story id
                        exactly matches our Sprout native_post_id. Exact join.
  * reels:              post_link = facebook.com/reel/{video_id} — joins via
                        our permalink (same /reel/{id} tail).
  * photos:             post_link carries the PHOTO fbid, which never matches
                        Sprout's story id -> the ±TIMESTAMP fallback below,
                        with deterministic, logged collision resolution.
                        (Albums are 1 Publer post -> N Sprout rows; every row
                        was scheduled by the same seat, so 1->N is correct.)
  * source='sync':      Publer's own history import — ALWAYS stamped with the
                        owner seat, so its user is meaningless for attribution.
                        Rows are stored with their source; consumers must skip
                        'sync' (ingest.auto_credit does).

API shapes (verified 2026-07-09): Authorization: Bearer-API <token>;
Publer-Workspace-Id header for /accounts + /posts; date windows (`from`/`to`,
DATE-ONLY strings, workspace-TZ inclusive) return the whole window unpaginated
and ascending — lossless (window sums == the API's own totals). The API
SILENTLY IGNORES unknown params (e.g. `account_id` vs `account_ids[]`), so
every returned row's account_id is asserted. Documented rate limit: 100 req
per 2-min window -> the client sleeps MIN_CALL_INTERVAL_S between calls.

Usage:
  python -m ingest.publer --since 2026-06-01                  # all workspace accounts
  python -m ingest.publer --since 2026-06-01 --accounts <id>  # one account (e.g. FVVE FB)
  python -m ingest.publer --since 2026-06-01 --dry-run        # fetch + resolve, write nothing
"""
from __future__ import annotations

import argparse
import os
import re
import sys
import time
from datetime import date, datetime, timezone, timedelta
from pathlib import Path
from typing import Any, Optional

import requests

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from db import db  # noqa: E402

PUBLER_API_BASE = "https://app.publer.com/api/v1"
MIN_CALL_INTERVAL_S = 1.3          # ~46/min << the documented 100 per 2 minutes
TIMESTAMP_JOIN_WINDOW_S = 180      # the ≤3-minute photo fallback (recon-measured)

# Sources whose per-post `user` IS the real scheduler — an ALLOWLIST, not a
# denylist: only these credit a seat. 'schedule' and 'post_now' (immediate
# human publish) both carry the real seat. 'sync' (Publer's history import,
# always the owner seat) surfaces as sync_source; any OTHER/unknown source
# surfaces as other_source rather than silently crediting — the project rule is
# "never attribute unless confident", so a source Publer might add in future
# defaults to surfaced, not credited.
_REAL_SCHEDULER_SOURCES = {"schedule", "post_now"}
_SYNC_SOURCE = "sync"

_STORY_LINK = re.compile(r"facebook\.com/(\d+_\d+)(?:[/?#]|$)")
_REEL_LINK = re.compile(r"facebook\.com/reel/(\d+)")


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# --------------------------------------------------------------------------- #
# Client (GET-only, rate-limited)
# --------------------------------------------------------------------------- #
class PublerConfigError(RuntimeError):
    pass


class PublerClient:
    def __init__(self, token: str, workspace_id: Optional[str] = None, timeout: int = 30):
        self._s = requests.Session()
        self._s.headers.update({"Authorization": f"Bearer-API {token}"})
        self.workspace_id = workspace_id
        self._t = timeout
        self._last_call = 0.0

    def get(self, path: str, params: Optional[list] = None, *, scoped: bool = True) -> Any:
        """Rate-limited GET. `scoped` adds the workspace header (required for
        /accounts + /posts; /workspaces and /users/me work without it)."""
        wait = MIN_CALL_INTERVAL_S - (time.monotonic() - self._last_call)
        if wait > 0:
            time.sleep(wait)
        headers = {}
        if scoped:
            if not self.workspace_id:
                raise PublerConfigError("workspace_id unresolved — call resolve_workspace first")
            headers["Publer-Workspace-Id"] = self.workspace_id
        for attempt in range(5):
            resp = self._s.get(f"{PUBLER_API_BASE}{path}", params=params,
                               headers=headers, timeout=self._t)
            self._last_call = time.monotonic()
            if resp.status_code == 429:      # documented: no Retry-After header
                time.sleep(min(2 ** attempt * 5, 60))
                continue
            resp.raise_for_status()
            return resp.json()
        resp.raise_for_status()


def load_client() -> PublerClient:
    token = os.environ.get("PUBLER_API_TOKEN")
    if not token:
        raise PublerConfigError("PUBLER_API_TOKEN is not set")
    return PublerClient(token, os.environ.get("PUBLER_WORKSPACE_ID") or None)


def resolve_workspace(client: PublerClient) -> dict[str, Any]:
    """The workspace object (id + embedded members — the seat source; the
    dedicated /members endpoint is permission-gated for this token)."""
    data = client.get("/workspaces", scoped=False)
    workspaces = data if isinstance(data, list) else data.get("workspaces", [])
    if not workspaces:
        raise PublerConfigError("token sees no Publer workspaces")
    if client.workspace_id:
        # An explicitly configured workspace id that the token can't see is an
        # error, NOT a silent fall-through to workspaces[0] — that would ingest
        # the wrong workspace's posts under the operator's nose.
        ws = next((w for w in workspaces if str(w.get("id")) == str(client.workspace_id)), None)
        if ws is None:
            raise PublerConfigError(
                f"configured PUBLER_WORKSPACE_ID {client.workspace_id} is not among "
                f"the {len(workspaces)} workspace(s) this token can see")
    else:
        ws = workspaces[0]
    client.workspace_id = str(ws.get("id"))
    return ws


def list_accounts(client: PublerClient) -> list[dict[str, Any]]:
    data = client.get("/accounts")
    return data if isinstance(data, list) else data.get("accounts", [])


# --------------------------------------------------------------------------- #
# Pure parsing helpers (unit-tested, no I/O)
# --------------------------------------------------------------------------- #
def parse_post_link(post_link: Optional[str]) -> dict[str, Optional[str]]:
    """{'story_native_id': '{page}_{story}'|None, 'reel_video_id': id|None}.
    Photo links LOOK like story links but carry the photo fbid — they parse as
    story_native_id here and simply fail the exact join, falling through to the
    timestamp tier (by design; the fbid can never collide with a real story id
    of a DIFFERENT post because native ids are unique-or-absent in posts)."""
    link = post_link or ""
    story = _STORY_LINK.search(link)
    reel = _REEL_LINK.search(link)
    return {"story_native_id": story.group(1) if story else None,
            "reel_video_id": reel.group(1) if reel else None}


def _types_compatible(publer_type: Optional[str], post_format: Optional[str]) -> bool:
    """Type constraint for the timestamp join (signature recon 2026-07-09: a
    naive nearest-neighbor join cross-seat-mispaired >=7 posts — e.g. a
    pipeline photo grabbing a reel another seat scheduled seconds away).
    photo/status/link <-> feed formats; video <-> reel. Unknown types on either
    side match nothing (honest miss beats a wrong seat)."""
    pt = (publer_type or "").lower()
    fmt = (post_format or "").upper()
    if pt in ("photo", "status", "link"):
        return fmt in ("FACEBOOK_POST", "FACEBOOK_AD")
    if pt == "video":
        return fmt == "FACEBOOK_REEL"
    return False


def parse_iso_ts(value: Optional[str]) -> Optional[datetime]:
    """ISO-with-offset -> aware datetime (Publer sends ET offsets; our
    published_at is Z-suffixed UTC). None on garbage."""
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (ValueError, TypeError):
        return None


def month_windows(since: date, until: Optional[date] = None) -> list[tuple[str, str]]:
    """[(from, to)] date-only strings, calendar-month chunks, inclusive."""
    until = until or datetime.now(timezone.utc).date()
    out: list[tuple[str, str]] = []
    cur = since
    while cur <= until:
        nxt = (cur.replace(day=1) + timedelta(days=32)).replace(day=1)
        out.append((cur.isoformat(), min(nxt - timedelta(days=1), until).isoformat()))
        cur = nxt
    return out


def post_row(p: dict[str, Any], workspace_id: str, fetched_at: str) -> dict[str, Any]:
    """API post -> publer_posts row. Pure."""
    user = p.get("user") or {}
    details = p.get("details") or {}
    comments = p.get("comments") or []
    first_comment = None
    if comments and isinstance(comments[0], dict):
        first_comment = comments[0].get("text")
    return {
        "publer_id": str(p.get("id")),
        "workspace_id": workspace_id,
        "account_id": str(p.get("account_id")),
        "network": p.get("network") or details.get("network"),
        "state": p.get("state"),
        "post_type": p.get("type"),
        "source": p.get("source"),
        "scheduled_at": p.get("scheduled_at"),
        "post_link": p.get("post_link"),
        "fb_video_id": (str(details.get("fb_upload_video_id"))
                        if details.get("fb_upload_video_id") else None),
        "text": p.get("text"),
        "first_comment": first_comment,
        "user_id": str(user.get("id")) if user.get("id") is not None else None,
        "user_name": user.get("name"),
        "fetched_at": fetched_at,
    }


# --------------------------------------------------------------------------- #
# Writers (idempotent)
# --------------------------------------------------------------------------- #
def upsert_publer_post(conn, row: dict[str, Any]) -> None:
    conn.execute(
        """
        INSERT INTO publer_posts (publer_id, workspace_id, account_id, network, state,
            post_type, source, scheduled_at, post_link, fb_video_id, text,
            first_comment, user_id, user_name, fetched_at)
        VALUES (:publer_id, :workspace_id, :account_id, :network, :state, :post_type,
            :source, :scheduled_at, :post_link, :fb_video_id, :text, :first_comment,
            :user_id, :user_name, :fetched_at)
        ON CONFLICT(publer_id) DO UPDATE SET
          state = excluded.state, post_link = COALESCE(excluded.post_link, publer_posts.post_link),
          text = COALESCE(excluded.text, publer_posts.text),
          first_comment = COALESCE(excluded.first_comment, publer_posts.first_comment),
          user_id = COALESCE(excluded.user_id, publer_posts.user_id),
          user_name = COALESCE(excluded.user_name, publer_posts.user_name),
          fetched_at = excluded.fetched_at
        """,
        row,
    )


def upsert_seat(conn, user_id: str, email: Optional[str], name: Optional[str],
                now_iso: str) -> Optional[str]:
    """Refresh a seat's email/name; NEVER touch a human-set person_id. On FIRST
    sight only, auto-map conservatively: the email local-part IS an existing
    people.person_id (the resolver's agency/agency keying) — anything
    else stays NULL (unmapped -> surfaced, never silently attributed).
    Returns the auto-mapped person_id, or None."""
    auto: Optional[str] = None
    existing = conn.execute("SELECT 1 FROM publer_seats WHERE user_id = ?",
                            (user_id,)).fetchone()
    if not existing and email and "@" in email:
        local = email.split("@", 1)[0].strip().lower()
        if local and conn.execute("SELECT 1 FROM people WHERE person_id = ?",
                                  (local,)).fetchone():
            auto = local
    conn.execute(
        """
        INSERT INTO publer_seats (user_id, email, name, person_id, note, updated_at)
        VALUES (?, ?, ?, ?, CASE WHEN ? IS NOT NULL THEN 'auto-mapped (email local-part)' END, ?)
        ON CONFLICT(user_id) DO UPDATE SET
          email = COALESCE(excluded.email, publer_seats.email),
          name = COALESCE(excluded.name, publer_seats.name),
          updated_at = excluded.updated_at
        """,
        (user_id, email, name, auto, auto, now_iso),
    )
    return auto


def sync_seats(conn, ws: dict[str, Any]) -> dict[str, int]:
    """Workspace members + owner -> publer_seats. Counts for the run summary."""
    now = _now_iso()
    seats = list(ws.get("members") or [])
    owner = ws.get("owner")
    if owner:
        seats.append(owner)
    seen, auto_mapped = 0, 0
    for m in seats:
        u = m.get("user") if isinstance(m.get("user"), dict) else m
        uid = u.get("id")
        if uid is None:
            continue
        seen += 1
        if upsert_seat(conn, str(uid), u.get("email"), u.get("name") or u.get("full_name"), now):
            auto_mapped += 1
    return {"seats_seen": seen, "auto_mapped": auto_mapped}


# --------------------------------------------------------------------------- #
# Join resolution — Publer rows -> our posts (pure local SQL/Python)
# --------------------------------------------------------------------------- #
def resolve_joins(conn, log=print) -> dict[str, int]:
    """(Re)resolve publer_post_links for every published Publer row.

    Tiers (first hit wins, deterministic):
      1. story_id  — post_link's {page}_{story} == posts.native_post_id (exact)
      2. permalink — post_link's /reel/{id} tail inside posts.permalink
      3. timestamp — FB photos: for each OUR unjoined post on a page Publer
         covers, the CLOSEST published Publer row within ±TIMESTAMP_JOIN_WINDOW_S
         on the same page; ties break on (|delta| ASC, publer_id ASC). A Publer
         row may serve N posts (albums). Posts with >1 candidate in the window
         are LOGGED (the deterministic choice is auditable via delta_s) — and
         when the window's candidates span MORE THAN ONE SEAT, the link is
         flagged mixed_seats=1: the pick is recorded for auditability, but it
         is NOT defensible attribution (measured 29/376 on FVVE FB June-onward)
         and consumers must surface it instead of seat-crediting.

    Declarative: the links table is rebuilt from current data on every run."""
    now = _now_iso()
    conn.execute("DELETE FROM publer_post_links")
    counts = {"story_id": 0, "permalink": 0, "timestamp": 0,
              "collisions_logged": 0, "mixed_seats": 0, "unjoined_publer": 0}

    pubs = conn.execute(
        "SELECT publer_id, account_id, post_link, fb_video_id, scheduled_at, "
        "user_id, post_type FROM publer_posts WHERE state = 'published'").fetchall()

    linked_posts: set = set()
    joined_publer: set = set()

    # -- tier 1: exact story-id ------------------------------------------------
    for p in pubs:
        parsed = parse_post_link(p["post_link"])
        nid = parsed["story_native_id"]
        if not nid:
            continue
        row = conn.execute("SELECT post_id FROM posts WHERE native_post_id = ?",
                           (nid,)).fetchone()
        if row:
            conn.execute("INSERT OR REPLACE INTO publer_post_links "
                         "(post_id, publer_id, join_method, delta_s, resolved_at) "
                         "VALUES (?,?, 'story_id', NULL, ?)",
                         (row["post_id"], p["publer_id"], now))
            linked_posts.add(row["post_id"])
            joined_publer.add(p["publer_id"])
            counts["story_id"] += 1

    # -- tier 2: reel video id inside our permalink ----------------------------
    for p in pubs:
        if p["publer_id"] in joined_publer:
            continue
        parsed = parse_post_link(p["post_link"])
        vid = parsed["reel_video_id"] or p["fb_video_id"]
        if not vid:
            continue
        row = conn.execute(
            "SELECT post_id FROM posts WHERE permalink LIKE ? AND platform='facebook'",
            (f"%/reel/{vid}%",)).fetchone()
        if row and row["post_id"] not in linked_posts:
            conn.execute("INSERT OR REPLACE INTO publer_post_links "
                         "(post_id, publer_id, join_method, delta_s, resolved_at) "
                         "VALUES (?,?, 'permalink', NULL, ?)",
                         (row["post_id"], p["publer_id"], now))
            linked_posts.add(row["post_id"])
            joined_publer.add(p["publer_id"])
            counts["permalink"] += 1

    # -- tier 3: timestamp fallback (page-scoped, deterministic) ----------------
    # Page prefix per Publer row: from its own post_link ({page}_{fbid}); rows
    # without one (rare) can't anchor a page and are skipped honestly.
    remaining = []
    for p in pubs:
        if p["publer_id"] in joined_publer:
            continue
        link = p["post_link"] or ""
        m = _STORY_LINK.search(link)
        page = m.group(1).split("_", 1)[0] if m else None
        ts = parse_iso_ts(p["scheduled_at"])
        if page and ts:
            remaining.append((p["publer_id"], page, ts, p["user_id"], p["post_type"]))
    by_page: dict[str, list] = {}
    for pid, page, ts, uid, ptype in remaining:
        by_page.setdefault(page, []).append((pid, ts, uid, ptype))

    for page, cands in sorted(by_page.items()):
        posts = conn.execute(
            "SELECT post_id, published_at, post_format FROM posts "
            "WHERE platform='facebook' AND native_post_id LIKE ? "
            "AND published_at IS NOT NULL ORDER BY post_id",
            (f"{page}_%",)).fetchall()
        for row in posts:
            if row["post_id"] in linked_posts:
                continue
            pts = parse_iso_ts(row["published_at"])
            if not pts:
                continue
            scored = sorted(
                ((abs((ts - pts).total_seconds()), pid, uid) for pid, ts, uid, ptype in cands
                 if abs((ts - pts).total_seconds()) <= TIMESTAMP_JOIN_WINDOW_S
                 and _types_compatible(ptype, row["post_format"])),
            )
            if not scored:
                continue
            # >1 DISTINCT SEAT in the window: the pick is auditable, not
            # defensible — flagged so consumers surface instead of crediting.
            mixed = int(len({uid for _, _, uid in scored}) > 1)
            if len(scored) > 1:
                counts["collisions_logged"] += 1
                log(f"  [publer join] collision on {row['post_id']}: "
                    f"{len(scored)} Publer rows within ±{TIMESTAMP_JOIN_WINDOW_S}s"
                    f"{' MIXED SEATS' if mixed else ''} "
                    f"({[(round(d), pid) for d, pid, _ in scored[:3]]}) -> picked "
                    f"delta={scored[0][0]:.0f}s publer_id={scored[0][1]}")
            delta, pid, _uid = scored[0]
            conn.execute("INSERT OR REPLACE INTO publer_post_links "
                         "(post_id, publer_id, join_method, delta_s, mixed_seats, resolved_at) "
                         "VALUES (?,?, 'timestamp', ?, ?, ?)",
                         (row["post_id"], pid, delta, mixed, now))
            linked_posts.add(row["post_id"])
            joined_publer.add(pid)
            counts["timestamp"] += 1
            counts["mixed_seats"] = counts.get("mixed_seats", 0) + mixed

    counts["unjoined_publer"] = len(pubs) - len(joined_publer)
    return counts


# --------------------------------------------------------------------------- #
# Per-post classification — the confirmed precedence (2026-07-09):
#   1. SIGNATURE -> Perplexity. The org's literal phrase ("read the first
#      comment") lives ON-IMAGE only (0/432 pipeline captions carry it — recon
#      full census), so the honest encodable signature is D5: a quote-shaped
#      caption ("…" - Founder…) OR a page-scheduled quote-no-link first comment.
#      Measured 99.0% precision / 68.3% recall (98% recall in the current
#      regime; 0% on reels). It fires REGARDLESS of seat — that's the point:
#      going forward human seats will schedule AI-generated posts too.
#   2. Mapped Publer seat -> person (99.6% coverage). Skips source='sync'
#      (owner-stamped history imports) and mixed-seat joins.
#   3. Everything else records WHY (unmapped_seat / ambiguous_join /
#      sync_source) and is SURFACED, never silently attributed. The channel-
#      ownership lens keeps covering these posts exactly as today.
# --------------------------------------------------------------------------- #
_QUOTE_SHAPE = re.compile(
    r'^[\"“”\'‘’«].{4,}[\"“”\'‘’»]'
    r'\s*[-–—~]\s*founder', re.IGNORECASE | re.DOTALL)


def _quote_shape(text: Optional[str]) -> bool:
    return bool(_QUOTE_SHAPE.match((text or "").strip()))


def signature_hit(caption: Optional[str], publer_text: Optional[str],
                  first_comment: Optional[str]) -> bool:
    """D5: quote-shaped caption (ours or Publer's — they agree when both exist)
    OR a scheduled first comment that is a quote WITHOUT a link (links mark the
    human patterns: Corey's Spotify promos, Julia's follow-promos)."""
    if _quote_shape(caption) or _quote_shape(publer_text):
        return True
    fc = (first_comment or "").strip()
    return bool(fc) and "http" not in fc.lower() and _quote_shape(fc)


def classify_attribution(conn, log=print) -> dict[str, int]:
    """Rebuild post_attribution from the current joins/seats. Declarative."""
    from collections import Counter

    from ingest.auto_credit import PERPLEXITY  # noqa: PLC0415 — no import cycle

    now = _now_iso()
    conn.execute("DELETE FROM post_attribution")
    rows = conn.execute("""
        SELECT l.post_id, l.mixed_seats, pp.publer_id, pp.source, pp.user_id,
               pp.text AS publer_text, pp.first_comment,
               p.content_id, c.title AS caption,
               s.person_id AS seat_person
        FROM publer_post_links l
        JOIN publer_posts pp ON pp.publer_id = l.publer_id
        JOIN posts p ON p.post_id = l.post_id
        LEFT JOIN content c ON c.content_id = p.content_id
        LEFT JOIN publer_seats s ON s.user_id = pp.user_id
        WHERE pp.state = 'published'
    """).fetchall()
    counts: Counter = Counter()
    for r in rows:
        sig = signature_hit(r["caption"], r["publer_text"], r["first_comment"])
        source = (r["source"] or "").strip().lower()
        if sig:
            person, method = PERPLEXITY, "signature"
        elif source == _SYNC_SOURCE:
            # Publer's own history import — user is always the owner seat, meaningless.
            person, method = None, "sync_source"
        elif source not in _REAL_SCHEDULER_SOURCES:
            # An unknown/exotic source (not schedule/post_now/sync): we can't be
            # sure its user is the real scheduler, so SURFACE rather than credit.
            # (No such source exists in the data today — this is the honest
            # default for anything Publer might add.)
            person, method = None, "other_source"
        elif r["mixed_seats"]:
            person, method = None, "ambiguous_join"
        elif r["seat_person"]:
            person, method = r["seat_person"], "publer_seat"
        else:
            person, method = None, "unmapped_seat"
        counts[method] += 1
        conn.execute(
            "INSERT OR REPLACE INTO post_attribution (post_id, content_id, person_id, "
            "method, signature_hit, seat_user_id, publer_id, classified_at) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (r["post_id"], r["content_id"], person, method, int(sig),
             r["user_id"], r["publer_id"], now))
    surfaced = (counts["unmapped_seat"] + counts["ambiguous_join"]
                + counts["sync_source"] + counts["other_source"])
    log(f"  [publer classify] {dict(counts)} — {surfaced} post(s) surfaced, not credited")
    return dict(counts)


# --------------------------------------------------------------------------- #
# Sync run
# --------------------------------------------------------------------------- #
def sync(since: str, account_ids: Optional[list[str]] = None,
         dry_run: bool = False, log=print) -> dict[str, Any]:
    client = load_client()
    ws = resolve_workspace(client)
    accounts = list_accounts(client)
    if account_ids:
        wanted = {str(a) for a in account_ids}
        accounts = [a for a in accounts if str(a.get("id")) in wanted]
        missing = wanted - {str(a.get("id")) for a in accounts}
        if missing:
            raise PublerConfigError(f"unknown Publer account id(s): {sorted(missing)}")
    log(f"publer sync: workspace {client.workspace_id}, {len(accounts)} account(s), "
        f"since {since}{' (DRY-RUN)' if dry_run else ''}")

    # PHASE 1 — network fetch into memory, NO db connection open. The write lock
    # must not be held across rate-limited (and 429-backing-off) network I/O, or
    # a concurrent write-through mirror / on-demand sync blocks past busy_timeout
    # and hits "database is locked" (sprout.py commits per batch for the same
    # reason). Everything below Phase 2 is a short, network-free transaction.
    now = _now_iso()
    windows = month_windows(date.fromisoformat(since))
    api_rows: list[dict] = []
    for acct in accounts:
        aid = str(acct.get("id"))
        for w_from, w_to in windows:
            posts = client.get("/posts", params=[
                ("state", "published"), ("account_ids[]", aid),
                ("from", w_from), ("to", w_to)])
            items = posts if isinstance(posts, list) else posts.get("posts", [])
            for p in items:
                # The API silently ignores unknown filter params — assert the
                # scoping actually applied rather than ingesting a workspace dump.
                if str(p.get("account_id")) != aid:
                    raise RuntimeError(
                        f"account filter did not apply (got account "
                        f"{p.get('account_id')}, wanted {aid}) — aborting")
                api_rows.append(post_row(p, client.workspace_id, now))
    fetched = len(api_rows)
    if dry_run:
        log(f"DRY-RUN: fetched {fetched} rows; nothing written")
        return {"fetched": fetched, "dry_run": True}

    # PHASE 2 — the DB write phase (no network): open, write, commit, close fast.
    db.init_db()
    conn = db.get_connection()
    try:
        seat_counts = sync_seats(conn, ws)
        for row in api_rows:
            upsert_publer_post(conn, row)
        join_counts = resolve_joins(conn, log=log)
        classify_counts = classify_attribution(conn, log=log)
        conn.commit()
        summary = {"fetched": fetched, **seat_counts, **join_counts,
                   "classified": classify_counts}
        log(f"publer sync done: {summary}")
        return summary
    finally:
        conn.close()


def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Publer per-post provenance sync "
                                             "(read-only against Publer).")
    ap.add_argument("--since", default="2026-06-01", help="window floor (YYYY-MM-DD)")
    ap.add_argument("--accounts", default=None,
                    help="comma-separated Publer account ids (default: all)")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args(argv)
    accounts = [a.strip() for a in args.accounts.split(",")] if args.accounts else None
    sync(args.since, accounts, dry_run=args.dry_run)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

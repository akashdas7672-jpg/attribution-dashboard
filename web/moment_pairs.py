"""Moment Pairing Queue — human-confirmed cut identity for the moment card.

Four sessions of measurement (lineage verification, cut-identity partial, caption
join validation, pairing-queue Step 0) established that NO automatic mechanism
can group a cut across channels: ticket lineage reaches 13 pairs, Kliper groups
never touch a main handle, and exact-caption matching runs at 47% precision with
0-of-13 recall against known truth. So a HUMAN confirms every grouping. This
module is that queue: machine proposals (trigram caption similarity, top-400
strongest-first, approved 2026-07-29) plus first-class manual pair creation, and
the accept/reject telemetry that doubles as the matcher's calibration loop —
with an unvalidated matcher, the accept rate per score band IS the precision
measurement, so rejections are stored and surfaced, never discarded.

Reads posts/content/post_metrics/moment_pairs ONLY — never people, credits, or
post_attribution (this surface carries no editor attribution, same rule as
Second Chances). Views go through the shared metrics spine read (the
second_chances scoped restatement of api.LATEST_METRICS_CTE, whose equivalence
to the shared helper is pinned by test) — no third read path.

Write side: decisions and manual pairs write to the app's OWN attribution.db via
short-lived read-write connections (the plays.py / deck_shoutouts pattern).
Deliberately NOT behind WRITE_ENABLED — that flag governs ClickUp writes; this
never touches any external system. Seeded rows (decided_by='seed') are measured
truth — ticket lineage and transcript adjudication — and are never re-decided
through the API.

Honesty invariants, enforced here and tested:
  - The strings "not posted" / "not_posted" never appear in any payload.
  - Missing thumbnail/duration/views are explicit NULLs with labelled reasons in
    the UI, never zeros or silent blanks.
  - Only decision='confirmed' rows ever group anything, anywhere.
"""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from typing import Callable, Optional

from fastapi import FastAPI, HTTPException, Query, Request
from pydantic import BaseModel

DECISIONS = ("confirmed", "rejected", "unsure", "undecidable")

# 'unsure' is RETIRED FROM THE UI (2026-08-19) but stays legal here: one
# historical row carries it and must never be rewritten. 'undecidable' is the
# honest terminal state for the T4 population — "the records cannot settle
# this" — and, like every non-null decision, it leaves the pending queue and
# never counts as confirmed (the sole consumer is second_chances.py's
# decision='confirmed' filter). Reversing the retirement is a one-line UI
# change; no data migration is involved either way.


def _components(pairs) -> dict:
    """post_id -> cluster root, over the given pairs (union-find).

    A cluster is a connected component of the pair graph: the shared-caption
    family the reviewer must resolve as ONE cross-product ("these three are
    the same cut, that one isn't"). Recon 2026-08-19 measured 154 components
    over the 249 pending pairs; 49 hold more than one pair and 19 hold three
    or more — those are where an inconsistent verdict is possible.
    """
    parent: dict = {}

    def find(x):
        parent.setdefault(x, x)
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for p in pairs:
        ra, rb = find(p["post_a"]), find(p["post_b"])
        if ra != rb:
            parent[ra] = rb
    return {node: find(node) for node in parent}


def _extend_to_cluster_edge(window, limit: int) -> list:
    """The first `limit` rows, EXTENDED until the cluster changes.

    A page that cuts a cluster in half re-creates the very split the cluster
    order exists to remove (measured: one cluster still straddled a fixed
    50-row edge). Pages therefore end on a cluster boundary and may run a few
    rows long; the cursor pager is positional, so the next page resumes
    exactly where this one ended.
    """
    if len(window) <= limit:
        return list(window)
    page = list(window[:limit])
    tail_key = page[-1].get("cluster_key")
    # Ceiling: one pathological component (a spurious bridge merges two
    # families; phase 2's lower threshold is exactly how that happens) must not
    # turn a 50-row page into the whole queue. Review-caught: limit=1 over a
    # 3000-pair cluster returned 3000 rows.
    ceiling = min(len(window), max(limit * 2, limit + 25))
    for row in window[limit:ceiling]:
        if row.get("cluster_key") is None or row.get("cluster_key") != tail_key:
            break
        page.append(row)
    return page


def cluster_ordered(pairs) -> list:
    """pair_ids ordered so every cluster's pairs are ADJACENT.

    Clusters rank by their strongest member (score DESC) so the queue still
    opens on the best evidence; within a cluster, score DESC then pair_id ASC.
    Cluster ties break on the cluster's smallest pair_id, so the order is
    TOTAL and STABLE across requests — the cursor pager depends on that.

    Why: score order scattered 13 of 49 multi-pair clusters across a 50-row
    page boundary (measured on the live pending set), so a reviewer could
    decide one leg of a cross-product without ever seeing its siblings.
    """
    roots = _components(pairs)
    by_root: dict = {}
    for p in pairs:
        by_root.setdefault(roots[p["post_a"]], []).append(p)
    for members in by_root.values():
        members.sort(key=lambda p: (-(p["score"] or 0), p["pair_id"]))

    def cluster_key(item):
        _root, members = item
        return (-(members[0]["score"] or 0), min(m["pair_id"] for m in members))

    out: list = []
    for _root, members in sorted(by_root.items(), key=cluster_key):
        out.extend(m["pair_id"] for m in members)
    return out

def _attach_cluster_context(conn, rows) -> None:
    """Add `cluster` + `siblings` to each row, in place.

    The cross-product consistency guard. A sibling is any OTHER pair
    sharing a post with this one — pending or already decided — and the
    decided ones carry their verdict, because the failure this prevents is
    confirming pair 2 of a family without knowing pair 1 was rejected
    yesterday. Counts alone would not prevent it (operator, 2026-08-19).
    """
    live = [r for r in rows if not r.get("unresolvable")]
    if not live:
        return
    ids = sorted({r["_post_a"] for r in live} | {r["_post_b"] for r in live})
    marks = ",".join("?" * len(ids))
    touching = conn.execute(
        f"""SELECT pair_id, post_a, post_b, decision, decided_by, decided_at
            FROM moment_pairs
            WHERE post_a IN ({marks}) OR post_b IN ({marks})""",
        ids + ids).fetchall()
    by_post: dict = {}
    for t in touching:
        by_post.setdefault(t["post_a"], []).append(t)
        by_post.setdefault(t["post_b"], []).append(t)

    roots = _components([{"post_a": r["_post_a"], "post_b": r["_post_b"]}
                         for r in live])
    members: dict = {}
    for r in live:
        members.setdefault(roots[r["_post_a"]], set()).update(
            (r["_post_a"], r["_post_b"]))
    pending_in_cluster: dict = {}
    for r in live:
        pending_in_cluster[roots[r["_post_a"]]] = \
            pending_in_cluster.get(roots[r["_post_a"]], 0) + 1

    for r in live:
        root = roots[r["_post_a"]]
        sibs = []
        seen_ids = set()
        for post_id in (r["_post_a"], r["_post_b"]):
            for t in by_post.get(post_id, []):
                if t["pair_id"] == r["pair_id"] or t["pair_id"] in seen_ids:
                    continue
                seen_ids.add(t["pair_id"])
                other = t["post_b"] if t["post_a"] == post_id else t["post_a"]
                sibs.append({
                    "pair_id": t["pair_id"],
                    "decision": t["decision"],          # None = still pending
                    "decided_by": t["decided_by"],
                    "decided_at": t["decided_at"],
                    "shared_post_id": post_id,
                    "other_post_id": other,
                })
        sibs.sort(key=lambda s: (s["decision"] is None, s["pair_id"]))
        r["cluster_key"] = root          # opaque, stable; the pager groups on it
        r["cluster"] = {
            "posts": len(members.get(root, ())),
            "pending_pairs": pending_in_cluster.get(root, 1),
            "decided_siblings": sum(1 for s in sibs if s["decision"]),
        }
        r["siblings"] = sibs


# Score bands for the telemetry. The initial queue is all 1.000 (exact-caption
# families); the bands below exist so phase 2 (0.75–0.91, deferred) lands with
# its calibration slots already in place.
BANDS = (("exact", 0.9995), ("0.95-1.00", 0.95), ("0.90-0.95", 0.90),
         ("below-0.90", 0.0))


def _band(score: Optional[float]) -> str:
    if score is None:
        return "no-score"
    for name, lo in BANDS:
        if score >= lo:
            return name
    return "below-0.90"


# The main-handle video cohort predicate — identical to web/second_chances.py's
# pop CTE (plus the caption join the queue needs). Kept as one string so the
# two surfaces can't drift apart silently; test_moment_pairs pins containment.
_COHORT_SQL = """
  SELECT p.post_id, p.platform, p.published_at, p.permalink, p.native_post_id,
         ct.title AS caption
  FROM posts p
  JOIN content ct ON ct.content_id = p.content_id AND ct.origin = 'sprout'
  WHERE p.source = 'sprout'
    AND LOWER(p.handle) IN ('founder prime','founder pr-i-me','founderhq','founderprime')
    AND (p.post_format LIKE '%REEL%' OR p.post_format LIKE '%SHORT%'
         OR p.post_format LIKE '%VIDEO%'
         OR UPPER(COALESCE(p.content_category,'')) = 'VIDEO')
    AND COALESCE(p.post_format,'') NOT IN
        ('INSTAGRAM_STORY','TWITTER_REPLY','RETWEET_COMMENT','FACEBOOK_AD')
    AND p.platform IN ('youtube','instagram','facebook','tiktok','linkedin')
"""


def _embed_url(platform: str, native_id: Optional[str],
               permalink: Optional[str]) -> Optional[str]:
    """Inline-playback iframe URL, where a channel allows framing with no
    credentials. Recon 2026-07-30 (headers verified live):
      youtube  — youtube-nocookie.com/embed/<id>: 200, no frame restrictions.
      tiktok   — tiktok.com/embed/v2/<id>: 200, no frame restrictions.
      facebook — facebook.com/plugins/video.php?href=<permalink>: 200, frameable,
                 works for public videos WITHOUT any token.
      instagram — the anonymous /embed/ route is DEAD (404 + X-Frame-Options:
                 deny). IG playback goes through /api/moment-pairs/media/<post_id>
                 (Graph media_url via the Meta token — production only).
      linkedin — X-Frame-Options: sameorigin and no media route: nothing.
    Permalink-derived, so none of these expire.
    """
    if platform == "youtube" and native_id:
        return f"https://www.youtube-nocookie.com/embed/{native_id}"
    if platform == "tiktok" and native_id:
        # player/v1, NOT embed/v2: the v2 widget mounts TikTok's full social
        # chrome (Watch now, handle, caption, sound attribution) inside the
        # card; player/v1 is the bare player (probed 2026-07-30: HTTP 200, no
        # frame restrictions) and accepts controls/autoplay/muted params.
        return f"https://www.tiktok.com/player/v1/{native_id}?controls=1"
    if platform == "facebook" and permalink:
        from urllib.parse import quote  # noqa: PLC0415
        return ("https://www.facebook.com/plugins/video.php?show_text=false&href="
                + quote(permalink, safe=""))
    return None


def _tiktok_thumb(row) -> Optional[str]:
    """Keyless oEmbed thumbnail for a TikTok post, cached 7 days in OUR SQLite
    (media_thumbs, created on demand). Never raises; a miss/failure returns
    None and the caller's fallback degrades to a labelled state without a
    still. READ-ONLY against TikTok."""
    permalink = row["permalink"]
    if not permalink:
        return None
    from datetime import datetime, timedelta, timezone  # noqa: PLC0415
    from db import db as dbmod  # noqa: PLC0415
    now = datetime.now(timezone.utc)
    wconn = None
    try:
        wconn = dbmod.get_connection()
        wconn.execute("""CREATE TABLE IF NOT EXISTS media_thumbs (
            post_id TEXT PRIMARY KEY, url TEXT, checked_at TEXT NOT NULL)""")
        hit = wconn.execute(
            "SELECT url, checked_at FROM media_thumbs WHERE post_id = ?",
            (row["post_id"],)).fetchone()
        if hit:
            try:
                ts = datetime.fromisoformat(hit["checked_at"])
                if ts.tzinfo is None:
                    ts = ts.replace(tzinfo=timezone.utc)
                if now - ts < timedelta(days=7):
                    return hit["url"]
            except (ValueError, TypeError):
                pass
        import requests  # noqa: PLC0415
        url = None
        try:
            r = requests.get("https://www.tiktok.com/oembed",
                             params={"url": permalink}, timeout=2.5)
            if r.status_code == 200:
                url = (r.json() or {}).get("thumbnail_url")
            else:
                # Transient refusal (429/5xx) must not wipe a working still
                # for 7 days (review-caught) — keep the stale one, no upsert.
                return hit["url"] if hit else None
        except Exception:  # noqa: BLE001 — network trouble -> no still, no error
            return hit["url"] if hit else None
        wconn.execute(
            "INSERT INTO media_thumbs (post_id, url, checked_at) VALUES (?,?,?) "
            "ON CONFLICT(post_id) DO UPDATE SET url=excluded.url, "
            "checked_at=excluded.checked_at",
            (row["post_id"], url, now.isoformat()))
        wconn.commit()
        return url
    except sqlite3.Error:
        return None
    finally:
        if wconn is not None:
            try:
                wconn.close()
            except sqlite3.Error:
                pass


def _thumb(platform: str, native_id: Optional[str]) -> Optional[str]:
    """A thumbnail URL only where one exists deterministically without auth.

    YouTube: i.ytimg hqdefault — the deck's own stable route. Everything else is
    None and the UI renders a labelled placeholder: IG/FB thumbs need the Meta
    token + the hydration cache (Review Queue machinery, deliberately not
    entangled), TikTok's need a per-video oEmbed fetch (deferred), LinkedIn has
    no route at all.
    """
    if platform == "youtube" and native_id:
        # hqdefault SPECIFICALLY: the UI vets deleted videos by hqdefault's
        # 120x90 gray placeholder (real stills are 480x360 — see vetThumb in
        # screens-second-chances.jsx). Other filenames (default.jpg is 120x90
        # for LIVE videos too) would flip every YouTube card to "no preview".
        return f"https://i.ytimg.com/vi/{native_id}/hqdefault.jpg"
    return None


def _side(row: sqlite3.Row, views: Optional[int]) -> dict:
    return {
        "post_id": row["post_id"],
        "channel": row["platform"],
        "published_at": row["published_at"],
        "caption": row["caption"],
        "permalink": row["permalink"],
        "views": views,                       # None = no figure, never 0
        "thumbnail": _thumb(row["platform"], row["native_post_id"]),
        # Inline playback where the channel permits framing (see _embed_url).
        # IG is null here — its playback resolves lazily via the media endpoint.
        "embed_url": _embed_url(row["platform"], row["native_post_id"], row["permalink"]),
        "duration_s": None,                   # not recorded in the spine (measured);
                                              # display-only per the approved Step 0
    }


class DecideBody(BaseModel):
    pair_id: int
    decision: str
    # The verdict the caller believes is current. Omitted (None) means "I
    # believe this pair is still pending" — the normal queue path. Required to
    # overwrite an existing verdict; see the compare-and-set in decide().
    expect: Optional[str] = None


class ManualBody(BaseModel):
    permalink_a: str
    permalink_b: str


def attach(app: FastAPI, db_conn: Callable, post_key: Callable,
           session_email: Optional[Callable] = None) -> None:
    """Injection mirrors web/events.py and web/plays.py — no import cycle."""

    def _views_for(conn, post_ids: list[str]) -> dict:
        """Latest views per post through the shared spine read (the scoped
        restatement whose equivalence to api.LATEST_METRICS_CTE is pinned by
        test_second_chances). Returns {} for an empty id list."""
        if not post_ids:
            return {}
        marks = ",".join("?" * len(post_ids))
        sql = f"""
        WITH pop AS (SELECT post_id FROM posts WHERE post_id IN ({marks})),
        lm AS (
          SELECT post_id, MAX(views) AS views
          FROM (
            SELECT m.post_id, m.views FROM post_metrics m
            JOIN (SELECT post_id, source_system, MAX(captured_at) AS mc
                  FROM post_metrics
                  WHERE post_id IN (SELECT post_id FROM pop)
                  GROUP BY post_id, source_system) l
              ON l.post_id = m.post_id AND l.source_system = m.source_system
             AND l.mc = m.captured_at
          )
          GROUP BY post_id
        )
        SELECT post_id, views FROM lm"""
        return dict(conn.execute(sql, post_ids).fetchall())

    def _pair_rows(conn, where: str, params: tuple = ()) -> list[dict]:
        pairs = conn.execute(
            f"""SELECT pair_id, post_a, post_b, score, signals, provenance,
                       decision, decided_by, decided_at
                FROM moment_pairs WHERE {where}
                ORDER BY score DESC, pair_id ASC""", params).fetchall()
        ids = sorted({p["post_a"] for p in pairs} | {p["post_b"] for p in pairs})
        if not ids:
            return []
        marks = ",".join("?" * len(ids))
        posts = {r["post_id"]: r for r in conn.execute(
            _COHORT_SQL + f" AND p.post_id IN ({marks})", ids)}
        views = _views_for(conn, ids)
        out = []
        for p in pairs:
            ra, rb = posts.get(p["post_a"]), posts.get(p["post_b"])
            if ra is None or rb is None:
                # A pair leg that has left the cohort (or a partial DB copy).
                # Stated, not silently dropped — the queue shows it as
                # undecidable rather than pretending it never existed.
                out.append({
                    "pair_id": p["pair_id"], "score": p["score"],
                    "signals": json.loads(p["signals"] or "[]"),
                    "provenance": p["provenance"], "decision": p["decision"],
                    "unresolvable": True,
                    "missing_side": p["post_a"] if ra is None else p["post_b"],
                })
                continue
            out.append({
                "pair_id": p["pair_id"],
                "score": p["score"],
                "band": _band(p["score"]),
                "signals": json.loads(p["signals"] or "[]"),
                "provenance": p["provenance"],
                "decision": p["decision"],
                "decided_by": p["decided_by"],
                "decided_at": p["decided_at"],
                "a": _side(ra, views.get(p["post_a"])),
                "b": _side(rb, views.get(p["post_b"])),
                # Internal, stripped before the response: the clusterer needs
                # the raw endpoints, the client never does.
                "_post_a": p["post_a"],
                "_post_b": p["post_b"],
            })
        return out

    @app.get("/api/moment-pairs/queue")
    def queue(limit: int = Query(50, ge=1, le=200),
              offset: int = Query(0, ge=0),
              after_id: Optional[int] = Query(None)) -> dict:
        """Pending proposals in CLUSTER-ADJACENT order. Paged from day one —
        the other review queue's unpaginated 15,104-row scan is the tale.

        Ordering (2026-08-19): clusters rank by their strongest member, and a
        cluster's pairs are always contiguous — see cluster_ordered(). The old
        pure-score order scattered interdependent pairs across pages, which is
        how a cross-product gets decided inconsistently.

        Prefer `after_id` (cursor = the last pair_id you have): offset paging
        SKIPS rows when a decide mutates the pending set between pages (found in
        review — decide index 3, refetch offset 5, the row that slid into
        position 5 appears on neither page). The cursor now pages by POSITION in
        the cluster order, so a shrinking pending set still cannot skip a
        still-pending row."""
        with db_conn() as conn:
            try:
                pending = conn.execute(
                    "SELECT COUNT(*) FROM moment_pairs WHERE decision IS NULL"
                ).fetchone()[0]
            except sqlite3.OperationalError:
                # Table not migrated on this DB yet (deploy-gap) — honest empty.
                return {"ready": False, "rows": [], "pending": 0,
                        "note": "moment_pairs table absent — run db.init_db / the backfill"}
            rows = _pair_rows(conn, "decision IS NULL")
            _attach_cluster_context(conn, rows)

            order = {pid: i for i, pid in enumerate(
                cluster_ordered([{"pair_id": r["pair_id"], "post_a": r["_post_a"],
                                  "post_b": r["_post_b"], "score": r["score"]}
                                 for r in rows if "_post_a" in r]))}
            # Unresolvable legs carry no posts to cluster on; they sort last in
            # a stable way rather than vanishing.
            rows.sort(key=lambda r: (order.get(r["pair_id"], len(order)), r["pair_id"]))
            for r in rows:
                r.pop("_post_a", None)
                r.pop("_post_b", None)

            cursor_reset = False
            if after_id is not None:
                seen = [i for i, r in enumerate(rows) if r["pair_id"] == after_id]
                if seen:
                    window = rows[seen[0] + 1:]
                else:
                    # The cursor row was decided out from under us. Paging from
                    # the top is the only safe answer (never skip a pending
                    # row), but it must SAY so rather than quietly resend page 1.
                    window = rows
                    cursor_reset = True
            else:
                window = rows[offset:]
            page = _extend_to_cluster_edge(window, limit)
            for r in page:
                r.pop("cluster_key", None)      # internal, like _post_a/_post_b
            return {"ready": True, "pending": pending, "offset": offset,
                    "limit": limit, "order": "cluster",
                    "cursor_reset": cursor_reset, "rows": page}

    @app.get("/api/moment-pairs/media/{post_id:path}")
    def media(post_id: str) -> dict:
        """THE per-channel media resolution for the Second Chances cards (and
        the queue's INSTAGRAM sides). The queue's YT/TT/FB sides mount
        embed_url from _side() directly — a path that PREDATES the liveness
        gate below, so a removed video can still mount a dead frame there;
        routing the queue through this gate is an open follow-up.

        Typed results:
          {available, kind:'embed', url, thumbnail?}  — a frameable player
                                                        (YouTube — with its
                                                        i.ytimg still riding
                                                        along — FB plugin,
                                                        TikTok)
          {available, kind:'video', video_url,
           thumbnail?, expires_note}                  — Instagram via Graph
          {available: False, reason, note?}           — every non-playable state,
                                                        labelled, never a blank

        Instagram is the only network call: Graph media_url via
        META_SYSTEM_USER_TOKEN (production-only; the approach analyze.py:803-815
        uses, reimplemented to keep analyze.py untouched). Reads Meta only,
        writes nothing; signed CDN URLs are returned and NEVER stored. Without
        the token (every non-production environment) it says so instead of
        pretending. LinkedIn is stated as having no route (frame-blocked,
        unkeyable) — absence of a preview there is not evidence of anything.
        """
        import os  # noqa: PLC0415
        with db_conn() as conn:
            row = conn.execute(
                _COHORT_SQL + " AND p.post_id = ?", (post_id,)).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="not a cohort post")
        ch = row["platform"]
        if ch in ("youtube", "tiktok"):
            # TikTok fallback still (Akamai-denial slice, 2026-07-31): the
            # keyless oEmbed thumbnail rides along so the UI can swap a denied
            # player for a real still + open link. Cached 7 days in OUR SQLite;
            # failure-safe — no thumbnail just means the fallback is text-only.
            tt_thumb = _tiktok_thumb(row) if ch == "tiktok" else None
            # The PLAYER SLOT gets the liveness treatment (operator item 4,
            # 2026-07-31): posts with real historical views get deleted too,
            # and mounting a dead embed reads as a broken card. Cached keyless
            # probe (the fault-1 machinery); ONLY definitive removed/unavailable
            # suppress the embed — 'unknown'/probe trouble mounts the player
            # (failure-safe: probe trouble must never blank a live one). The
            # card, its numbers and its rank are untouched either way.
            from web import second_chances as _sc  # noqa: PLC0415 — no cycle
            state = _sc._zero_liveness([{
                "post_id": row["post_id"], "channel": ch,
                "permalink": row["permalink"],
                "native_post_id": row["native_post_id"],
            }]).get(row["post_id"], "unknown")
            if state in ("removed", "unavailable"):
                name = "YouTube" if ch == "youtube" else "TikTok"
                return {"available": False, "reason": state,
                        "note": f"{state} on {name} — its recorded views were "
                                "real when measured; the open link may land on "
                                "the platform's homepage"}
            embed = _embed_url(ch, row["native_post_id"], row["permalink"])
            if embed:
                out = {"available": True, "kind": "embed", "url": embed}
                if ch == "youtube":
                    out["thumbnail"] = _thumb(ch, row["native_post_id"])
                elif tt_thumb:
                    out["thumbnail"] = tt_thumb
                return out
            return {"available": False,
                    "reason": "no_native_id"}
        if ch == "facebook":
            embed = _embed_url(ch, row["native_post_id"], row["permalink"])
            if embed:
                return {"available": True, "kind": "embed", "url": embed}
            return {"available": False, "reason": "no_permalink"}
        if ch == "linkedin":
            return {"available": False, "reason": "no_route",
                    "note": "LinkedIn frame-blocks embeds and exposes no media "
                            "route — open the post instead"}
        token = os.environ.get("META_SYSTEM_USER_TOKEN")
        if not token:
            return {"available": False, "reason": "no_token",
                    "note": "Instagram playback needs the production Meta token; "
                            "open the post in Instagram instead"}
        if not row["native_post_id"]:
            return {"available": False, "reason": "no_native_id"}
        import requests  # noqa: PLC0415
        try:
            resp = requests.get(
                f"https://graph.facebook.com/v21.0/{row['native_post_id']}",
                params={"fields": "media_type,media_url,thumbnail_url",
                        "access_token": token}, timeout=20)
            try:
                data = resp.json()
            except ValueError:
                data = {}
        except requests.RequestException:
            return {"available": False, "reason": "graph_unreachable"}
        if not resp.ok or "error" in data:
            err = data.get("error") or {}
            # Graph error code 100 ("Object does not exist / cannot be loaded")
            # is a statement about the CONTENT: the post is gone. Its stored
            # permalink is well-formed (census 2026-07-31: 484/484 cohort IG
            # permalinks are exact post URLs) but Instagram redirects gone
            # content to the homepage — the operator's item-6 report.
            if err.get("code") == 100:
                # Meta's error 100 covers "does not exist" AND "cannot be
                # loaded due to missing permissions" — indistinguishable from
                # here (review-caught), so the note states both rather than
                # declaring the post dead on a permissions regression.
                return {"available": False, "reason": "unavailable",
                        "note": "Instagram can't load this post — it was "
                                "deleted, or the token lacks permission for "
                                "it; its link may land on instagram.com"}
            # Otherwise a refused REQUEST (expired token, permissions, rate
            # limit) is not a statement about the CONTENT. Review caught the
            # first cut folding this into 'withheld' — a dead token would have
            # told the operator every IG video was copyright-withheld.
            # analyze.py:812-815 makes the same discrimination; message only,
            # never the token.
            msg = err.get("message", "")[:120]
            return {"available": False, "reason": "graph_error",
                    "note": f"Instagram's API refused the request{': ' + msg if msg else ''}"}
        url = data.get("media_url")
        if not url:
            # A 200 WITHOUT media_url is the content property — analyze.py's
            # cover_only case, typical for copyright-withheld audio.
            return {"available": False, "reason": "withheld",
                    "thumbnail": data.get("thumbnail_url"),
                    "note": "Instagram withheld the video file (typical for "
                            "copyrighted audio)"}
        return {"available": True, "kind": "video", "video_url": url,
                "thumbnail": data.get("thumbnail_url"),
                "expires_note": "signed CDN URL — expires within hours; never stored"}

    @app.get("/api/moment-pairs/stats")
    def stats() -> dict:
        """The calibration loop, visible: decisions by score band. With an
        unvalidated matcher this accept rate IS the precision measurement."""
        with db_conn() as conn:
            try:
                rows = conn.execute(
                    "SELECT score, provenance, decision FROM moment_pairs"
                ).fetchall()
            except sqlite3.OperationalError:
                return {"ready": False}
            by_band: dict = {}
            # Keyed off DECISIONS so a new verdict can never KeyError this
            # endpoint (review: the first 'undecidable' press 500'd the
            # calibration strip, and the client swallows its error).
            _slots = {"pending": 0, **{d: 0 for d in DECISIONS}}
            totals = dict(_slots)
            for r in rows:
                d = r["decision"] or "pending"
                totals[d] = totals.get(d, 0) + 1
                if r["provenance"] == "machine":
                    b = _band(r["score"])
                    by_band.setdefault(b, dict(_slots))
                    by_band[b][d] = by_band[b].get(d, 0) + 1
            for b, cnt in by_band.items():
                decided = cnt["confirmed"] + cnt["rejected"]
                cnt["accept_rate"] = (round(cnt["confirmed"] / decided, 3)
                                      if decided else None)
            seeds = sum(1 for r in rows if r["provenance"].startswith("seed"))
            manual = sum(1 for r in rows if r["provenance"] == "manual")
            return {"ready": True, "totals": totals, "by_band": by_band,
                    "seeded": seeds, "manual": manual}

    @app.post("/api/moment-pairs/decide")
    def decide(body: DecideBody, request: Request) -> dict:
        if body.decision not in DECISIONS:
            raise HTTPException(status_code=422,
                                detail=f"decision must be one of {', '.join(DECISIONS)}")
        who = (session_email(request) if session_email else None) or "local-dev"
        now = datetime.now(timezone.utc).isoformat()
        from db import db as dbmod  # noqa: PLC0415 — write path only
        conn = dbmod.get_connection()
        try:
            row = conn.execute(
                "SELECT decision, decided_by FROM moment_pairs WHERE pair_id=?",
                (body.pair_id,)).fetchone()
            if row is None:
                raise HTTPException(status_code=404, detail="no such pair")
            if row["decided_by"] == "seed":
                raise HTTPException(
                    status_code=409,
                    detail="this pair is seeded from measured evidence "
                           "(ticket lineage / transcript) and is not re-adjudicated here")
            # Already-decided rows are not silently rewritable. A stale queue
            # (two operators, or a tab left open) could otherwise reverse a
            # colleague's verdict with a 200 and no warning — review-caught,
            # ~151 human-decided rows were exposed. Reversing a verdict stays
            # possible, but it has to be a deliberate act against a fresh view,
            # not a keystroke into a stale one.
            # COMPARE-AND-SET on an already-decided row. Changing a verdict
            # stays possible — that is a real reviewer need, pinned by
            # test_only_confirmed_pairs_group — but the caller must name the
            # verdict it believes is current, so it cannot happen by accident
            # from a stale view. Review-caught: ~151 human-decided rows could
            # be reversed with a 200 and no warning (two operators share this
            # queue; the queue itself only ever serves PENDING rows, so any
            # such write came from a view that had gone stale).
            if row["decision"] is not None and body.expect != row["decision"]:
                raise HTTPException(
                    status_code=409,
                    detail=(f"pair {body.pair_id} was already decided "
                            f"'{row['decision']}'"
                            + (f" by {row['decided_by']}" if row["decided_by"] else "")
                            + " — reload the queue. To change it deliberately, "
                              f"send expect='{row['decision']}'."))
            conn.execute(
                "UPDATE moment_pairs SET decision=?, decided_by=?, decided_at=? "
                "WHERE pair_id=?", (body.decision, who, now, body.pair_id))
            conn.commit()
            out = conn.execute(
                "SELECT pair_id, decision, decided_by, decided_at "
                "FROM moment_pairs WHERE pair_id=?", (body.pair_id,)).fetchone()
            return {"pair_id": out[0], "decision": out[1],
                    "decided_by": out[2], "decided_at": out[3]}
        finally:
            conn.close()

    @app.post("/api/moment-pairs/manual")
    def manual(body: ManualBody, request: Request) -> dict:
        """First-class manual pairing — the feature's only recall mechanism:
        ten of the thirteen ground-truth pairs are caption-dissimilar and no
        matcher floor will ever propose them. Paste two permalinks; both must
        resolve to cohort posts; refusals name the failing side."""
        ka, kb = post_key(body.permalink_a), post_key(body.permalink_b)
        if not ka:
            raise HTTPException(status_code=422,
                                detail="side A: that permalink can't be keyed "
                                       "(unrecognised or unsupported URL form)")
        if not kb:
            raise HTTPException(status_code=422,
                                detail="side B: that permalink can't be keyed "
                                       "(unrecognised or unsupported URL form)")
        if ka == kb:
            raise HTTPException(status_code=422,
                                detail="both permalinks resolve to the same post")
        who = (session_email(request) if session_email else None) or "local-dev"
        now = datetime.now(timezone.utc).isoformat()
        with db_conn() as conn:
            conn.create_function("post_key", 1, post_key, deterministic=True)
            found = {}
            for label, key in (("A", ka), ("B", kb)):
                r = conn.execute(
                    _COHORT_SQL + " AND post_key(p.permalink) = ?", (key,)
                ).fetchone()
                if r is None:
                    raise HTTPException(
                        status_code=422,
                        detail=f"side {label}: no main-handle video post matches that "
                               f"permalink (the pair queue covers the Second Chances "
                               f"cohort only)")
                found[label] = r["post_id"]
        a, b = sorted((found["A"], found["B"]))
        from db import db as dbmod  # noqa: PLC0415 — write path only
        wconn = dbmod.get_connection()
        try:
            dup = wconn.execute(
                "SELECT pair_id, decision, provenance FROM moment_pairs "
                "WHERE post_a=? AND post_b=?", (a, b)).fetchone()
            if dup:
                raise HTTPException(
                    status_code=409,
                    detail=f"pair already exists (pair_id {dup[0]}, "
                           f"decision {dup[1] or 'pending'}, {dup[2]})")
            try:
                wconn.execute(
                    """INSERT INTO moment_pairs
                       (post_a, post_b, score, signals, provenance, decision,
                        decided_by, decided_at, created_at)
                       VALUES (?,?,NULL,?, 'manual', 'confirmed', ?, ?, ?)""",
                    (a, b, json.dumps(["manual"]), who, now, now))
                wconn.commit()
            except sqlite3.IntegrityError:
                # Two writers raced the SELECT-then-INSERT (e.g. a double-click):
                # the UNIQUE key held, so answer like the dup check would have.
                raise HTTPException(
                    status_code=409,
                    detail="pair already exists (created concurrently)")
            pid = wconn.execute(
                "SELECT pair_id FROM moment_pairs WHERE post_a=? AND post_b=?",
                (a, b)).fetchone()[0]
            return {"pair_id": pid, "post_a": a, "post_b": b,
                    "provenance": "manual", "decision": "confirmed",
                    "decided_by": who}
        finally:
            wconn.close()

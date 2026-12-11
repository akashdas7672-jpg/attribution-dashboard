"""Gate 3 of the clean-up: re-key Pulse's metric-bearing post rows to A.I.R.'s identities.

WHY
---
The editor matcher joins a credit's Live Link to its metrics by `post_key`, and the ONE
metric-bearing row per key is, for 63,156 posts, still a Sprout row (`posts.post_id =
'<platform>:<sprout guid>'`). Gate 4 deletes the Sprout writer and its rows. If that
happened today, every one of those keys would lose its metric-bearing row and its A.I.R.
metrics history (the replica attached them to the Sprout row, the holder). So before
anything is deleted, every Sprout-held key that A.I.R. holds is RE-KEYED: the row becomes
`<platform>:air:<native id>` with `source='air'`, and every table that references the old
id follows. Nothing is lost; the replica's next run refreshes the row in place.

THE PLAN IS THE REPORT. `plan()` is pure (local rows + A.I.R.'s identities in, a plan
dict out) and is what `/api/diag/rekey-plan` renders:

    rekey         Sprout rows whose key A.I.R. holds -> new id
    merge         ...where a local A.I.R. row with that id already exists under ANOTHER
                  key (the same native id reached through a different url shape — FB's
                  fb:p vs fb:v spaces); references move to it, it takes the Sprout row's
                  key, the Sprout row goes
    gap_linked    Sprout rows A.I.R. does NOT hold that a ticket's Live Link points at —
                  the coverage gap that must be closed in A.I.R. (or accepted) before Gate 4
    gap_unlinked  Sprout rows A.I.R. does not hold and no ticket links — Sprout-only
                  inventory, dropped with the writer
    clickup_dupes ticket link rows the ingest minted for platform LISTS the URL is not on
                  (an FB row pointing at an IG post) — deleted; ingest/clickup.py no longer
                  mints them

`apply()` executes the plan in one transaction with foreign keys OFF for the id swap
(SQLite cannot cascade a primary-key change). Idempotent: a re-run finds nothing to do.
OFF unless AIR_REKEY_ENABLED is truthy. READ-ONLY against A.I.R.
"""
from __future__ import annotations

import os
import sys
from typing import Optional

import sqlite3

from db import db
from ingest.air_posts import _PLAT_MAP
from ingest.air_replica import DEFAULT_SINCE, _dsn, _fetch_posts, air_row_key

# Every table carrying a posts.post_id reference (db/schema.sql). Kept as a list, not
# introspected, so a new table with a post_id column is a deliberate addition here.
REFERENCING_TABLES = ("post_metrics", "publer_post_links", "post_attribution", "post_daily_views",
                      "post_traffic_sources", "post_impression_sources", "post_watch_time",
                      "link_suggestions")

_KEY_PREFIX_PLATFORM = {"ig": "instagram", "fb": "facebook", "yt": "youtube", "tt": "tiktok",
                        "x": "x", "th": "threads", "li": "linkedin"}


def platform_of_key(key: Optional[str]) -> Optional[str]:
    """The platform a post_key belongs to ('ig:...' -> instagram). None when unkeyed."""
    if not key or ":" not in key:
        return None
    return _KEY_PREFIX_PLATFORM.get(key.split(":", 1)[0])


def enabled() -> bool:
    return (os.environ.get("AIR_REKEY_ENABLED") or "").strip().lower() in ("1", "true", "yes", "on")


def air_key_map(air_rows: list[dict]) -> dict[str, tuple[str, str]]:
    """post_key -> (platform, native id) over A.I.R.'s posts; the first row keeps a key.
    The returned map also carries a second tier under the reserved key '__native__':
    {(platform, native id)} — a Sprout row whose native_post_id A.I.R. holds is the same
    post whatever its permalink looks like (IG media ids, tweet ids, TikTok video ids and
    YouTube video ids are shared across Sprout and the native APIs). The first production
    plan left 1,835 main-handle Instagram rows and 1,664 X rows in the gap on url shape alone."""
    out: dict = {}
    native: set = set()
    for r in air_rows:
        plat = _PLAT_MAP.get(str(r.get("platform") or "").strip().lower())
        if not plat:
            continue
        key = air_row_key(r.get("platform"), r.get("post_id"), r.get("post_url"))
        if key and key not in out:
            out[key] = (plat, str(r["post_id"]))
        native.add((plat, str(r["post_id"])))
    out["__native__"] = native
    return out


def plan(conn, key_map: dict[str, tuple[str, str]]) -> dict:
    """The re-key plan over the local database. Pure: reads, never writes."""
    # Every id already in the table (any source) PLUS every id this plan assigns: a second
    # Sprout row that maps to the same A.I.R. identity (two Sprout rows for one post — the
    # first production apply hit exactly this) MERGES into the first instead of colliding.
    taken = {r[0] for r in conn.execute("SELECT post_id FROM posts")}
    linked_keys = {r[0] for r in conn.execute(
        "SELECT DISTINCT post_key FROM posts WHERE source = 'clickup' AND post_key IS NOT NULL")}
    native = key_map.get("__native__") or set()
    rekey, merge, gap_linked, gap_unlinked = [], [], [], []
    by_native = 0
    for r in conn.execute("SELECT post_id, post_key, platform, handle, substr(published_at,1,10) AS d, permalink, "
                          "native_post_id, post_format FROM posts WHERE source = 'sprout' ORDER BY post_id"):
        row = dict(r)
        hit = key_map.get(row["post_key"]) if row["post_key"] else None
        if hit is None and row.get("native_post_id") and (row["platform"], str(row["native_post_id"])) in native:
            hit = (row["platform"], str(row["native_post_id"]))    # second tier: the native id
            by_native += 1
        if hit:
            new_id = f"{hit[0]}:air:{hit[1]}"
            if new_id in taken:
                merge.append({"old": row["post_id"], "new": new_id, "platform": row["platform"]})
            else:
                rekey.append({"old": row["post_id"], "new": new_id, "platform": row["platform"]})
                taken.add(new_id)
        elif row["post_key"] in linked_keys:
            gap_linked.append(row)
        else:
            gap_unlinked.append(row)
    dupes = []
    link_rows = [dict(r) for r in conn.execute(
        "SELECT post_id, content_id, platform, permalink, post_key FROM posts "
        "WHERE source = 'clickup' AND permalink IS NOT NULL")]
    on_platform = {(r["content_id"], r["permalink"], r["platform"]) for r in link_rows}
    for r in link_rows:
        want = platform_of_key(r["post_key"]) if r["post_key"] else None
        if want and r["platform"] and r["platform"] != want:
            # A row for a platform LIST the url is not on. If the ticket ALSO has the row on
            # the url's platform, this one is a duplicate and goes; if it is the ticket's ONLY
            # link row (the ticket was filed under the other platform), it is RE-PLATFORMED —
            # deleting it would drop the ticket out of every editor's numbers until the next
            # ClickUp sync re-minted it (the first production apply lost 7 tickets that way).
            twin = (r["content_id"], r["permalink"], want) in on_platform
            dupes.append({"post_id": r["post_id"], "content_id": r["content_id"],
                          "row_platform": r["platform"], "url_platform": want,
                          "action": "delete" if twin else "replatform"})
    def _by(rows, key):
        out: dict = {}
        for x in rows:
            out[x.get(key) or "-"] = out.get(x.get(key) or "-", 0) + 1
        return out
    return {
        "rekey": rekey, "merge": merge, "gap_linked": gap_linked, "gap_unlinked": gap_unlinked,
        "clickup_dupes": dupes,
        "summary": {
            "sprout_rows": len(rekey) + len(merge) + len(gap_linked) + len(gap_unlinked),
            "rekey": len(rekey), "merge": len(merge),
            "gap_linked": len(gap_linked), "gap_unlinked": len(gap_unlinked),
            "clickup_dupes": len(dupes),
            "rekey_by_platform": _by(rekey, "platform"),
            "gap_linked_by_platform": _by(gap_linked, "platform"),
            "gap_unlinked_by_platform": _by(gap_unlinked, "platform"),
            "gap_linked_by_year": _by([dict(x, year=(x.get("d") or "")[:4]) for x in gap_linked], "year"),
            # The unlinked gap BY HANDLE, over every row (not the sample): the operator reads this
            # to decide which pages belong in A.I.R.'s registry and which were Sprout-only noise.
            "gap_unlinked_by_handle": dict(sorted(
                _by([dict(x, ph=f"{x.get('platform')} · {x.get('handle')}") for x in gap_unlinked], "ph").items(),
                key=lambda kv: -kv[1])),
            "resolved_by_native_id": by_native,
            # Three example rows per residual handle: what the row looks like (format, permalink
            # shape, native id, date) is what tells a key mismatch from a post A.I.R. never fetched.
            "gap_unlinked_examples": _examples(gap_unlinked),
        },
    }


def _examples(rows: list[dict], per: int = 3) -> dict:
    out: dict = {}
    for x in rows:
        k = f"{x.get('platform')} · {x.get('handle')}"
        lst = out.setdefault(k, [])
        if len(lst) < per:
            lst.append({"format": x.get("post_format"), "permalink": x.get("permalink"),
                        "native_post_id": x.get("native_post_id"), "date": x.get("d")})
    return out


def apply(conn, p: dict) -> dict:
    """Execute a plan: swap ids (references follow), merge into existing A.I.R. rows,
    delete the ingest's cross-platform duplicate link rows. One transaction."""
    done = {"rekeyed": 0, "merged": 0, "refs_moved": 0, "dupes_deleted": 0}
    conn.execute("PRAGMA foreign_keys = OFF")
    try:
        conn.execute("BEGIN")
        for x in p["rekey"]:
            try:
                conn.execute("UPDATE posts SET post_id = ?, source = 'air', native_post_id = ? WHERE post_id = ?",
                             (x["new"], x["new"].split(":air:", 1)[1], x["old"]))
            except sqlite3.IntegrityError as exc:
                raise sqlite3.IntegrityError(f"{exc} (rekey {x['old']} -> {x['new']})") from exc
            done["refs_moved"] += _move_refs(conn, x["old"], x["new"])
            done["rekeyed"] += 1
        for x in p["merge"]:
            # the A.I.R. row exists under another key: keep it, carry the Sprout row's ticket
            # link and its KEY (the one Live Links join on), move the references, drop the Sprout row.
            old_key = conn.execute("SELECT post_key FROM posts WHERE post_id = ?", (x["old"],)).fetchone()[0]
            done["refs_moved"] += _move_refs(conn, x["old"], x["new"])
            conn.execute("DELETE FROM posts WHERE post_id = ?", (x["old"],))
            conn.execute("UPDATE posts SET post_key = COALESCE(?, post_key) WHERE post_id = ?", (old_key, x["new"]))
            done["merged"] += 1
        done["dupes_replatformed"] = 0
        for x in p["clickup_dupes"]:
            if x.get("action") == "replatform":
                conn.execute("UPDATE posts SET platform = ? WHERE post_id = ? AND source = 'clickup'",
                             (x["url_platform"], x["post_id"]))
                done["dupes_replatformed"] += 1
            else:
                conn.execute("DELETE FROM posts WHERE post_id = ? AND source = 'clickup'", (x["post_id"],))
                done["dupes_deleted"] += 1
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    finally:
        conn.execute("PRAGMA foreign_keys = ON")
    return done


def _move_refs(conn, old: str, new: str) -> int:
    n = 0
    for t in REFERENCING_TABLES:
        # UPDATE OR IGNORE: a reference the new id already carries (a duplicate metric
        # capture, say) wins; the old one is then dropped.
        n += conn.execute(f"UPDATE OR IGNORE {t} SET post_id = ? WHERE post_id = ?", (new, old)).rowcount
        conn.execute(f"DELETE FROM {t} WHERE post_id = ?", (old,))
    return n


def run(dry_run: bool = False, since: str = DEFAULT_SINCE) -> dict:
    dsn = _dsn()
    if not dsn:
        return {"skipped": "AIR_DATABASE_URL not set"}
    key_map = air_key_map(_fetch_posts(dsn, since))
    conn = db.get_connection()
    try:
        p = plan(conn, key_map)
        out = {"air_keys": len(key_map), "summary": p["summary"], "dry_run": dry_run, "applied": None}
        if dry_run or not enabled():
            if not dry_run:
                out["skipped"] = "AIR_REKEY_ENABLED is not set"
                print(f"[rekey_to_air] {out['skipped']} — planned only: {p['summary']}", file=sys.stderr)
            return out
        out["applied"] = apply(conn, p)
    finally:
        conn.close()
    print(f"[rekey_to_air] {out['applied']} (plan {p['summary']})")
    return out

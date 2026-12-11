"""Pipeline A ingest: Kliper /posts -> attribution.db (alt handles).

READ-ONLY against Kliper. The only thing this writes is the local SQLite DB.

Flow (shapes confirmed by scripts/kliper_probe*.py against the live API):
  - Auth is the bare `X-Kliper-Key` header (KLIPER_X_API_KEY in .env).
  - GET {KLIPER_API_BASE}/posts returns {ok, count, next_cursor, posts}, newest
    first, 100/page. Page with ?limit=100 and follow ?cursor=<next_cursor> until
    next_cursor is empty.
  - INCREMENTAL: because the cursor is keyset newest-first, the run stops as soon
    as it meets a kliper_id already stored in posts.kliper_clip_id — everything
    past that point is older and already ingested. --full forces a complete
    re-page (used on a fresh DB or to backfill).

Per record:
  - content : content_id = source_drive_file_id (fallback kliper:<id>);
              source_drive_file_id; source_drive_url = source_url; pipeline='alt';
              origin='kliper'.
  - posts   : one per record. post_id = platform + platform_post_id (fallback
              kliper_id); handle = account_name; handle_type='alt';
              kliper_clip_id = kliper_id; published_at = scheduled_at_iso; status;
              native_post_id = platform_post_id.
                * provider=='sprout' -> sprout_post_id = sprout_message_id
                * provider=='publer' -> publer_post_id = platform_post_id (or a
                  publer id field if present)
              metrics_source = provider (so the metrics step knows where to look).
              kliper_approved_by = approved_by_user (raw numeric id; there is no
              users endpoint to resolve it yet — kept for when one appears).

NOTE: no editor credit is created here. The editor comes from the Drive file
owner (drive.py, next step) via source_drive_file_id.

Usage:
  python ingest/kliper.py --dry-run            # print the plan; touch no DB
  python ingest/kliper.py --dry-run --limit 20 # eyeball the newest 20 records
  python ingest/kliper.py                       # incremental write
  python ingest/kliper.py --full                # re-page everything
"""

from __future__ import annotations

import argparse
import os
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator, Optional

import requests
from dotenv import load_dotenv

# Make `db` importable whether run as a script or a module.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from db import db  # noqa: E402

load_dotenv()

PAGE_LIMIT = 100


# --------------------------------------------------------------------------- #
# Config
# --------------------------------------------------------------------------- #
class ConfigError(RuntimeError):
    pass


def load_config() -> dict[str, str]:
    base = (os.environ.get("KLIPER_API_BASE") or "").rstrip("/")
    key = os.environ.get("KLIPER_X_API_KEY") or ""
    missing = [
        name
        for name, val in (("KLIPER_API_BASE", base), ("KLIPER_X_API_KEY", key))
        if not val
    ]
    if missing:
        raise ConfigError(
            "Missing required env var(s): "
            + ", ".join(missing)
            + ". Set them in .env (see config.example.env)."
        )
    cfg = {"base": base, "key": key}
    cf_id = os.environ.get("KLIPER_CF_ACCESS_CLIENT_ID") or os.environ.get("CF_ACCESS_CLIENT_ID")
    cf_secret = (
        os.environ.get("KLIPER_CF_ACCESS_CLIENT_SECRET") or os.environ.get("CF_ACCESS_CLIENT_SECRET")
    )
    if cf_id and cf_secret:
        cfg["cf_client_id"] = cf_id
        cfg["cf_client_secret"] = cf_secret
    return cfg


# --------------------------------------------------------------------------- #
# Kliper client (read-only, GET-only)
# --------------------------------------------------------------------------- #
class KliperClient:
    def __init__(self, base: str, key: str, cf: Optional[dict] = None, timeout: int = 30):
        self._base = base.rstrip("/")
        self._timeout = timeout
        self._session = requests.Session()
        headers = {
            "Accept": "application/json",
            "User-Agent": "kliper-ingest/1.0 (read-only)",
            "X-Kliper-Key": key,
        }
        if cf:
            headers["CF-Access-Client-Id"] = cf["cf_client_id"]
            headers["CF-Access-Client-Secret"] = cf["cf_client_secret"]
        self._session.headers.update(headers)

    def _get(self, path: str, params: Optional[dict] = None) -> dict[str, Any]:
        import time

        url = self._base + (path if path.startswith("/") else "/" + path)
        for attempt in range(5):
            resp = self._session.get(url, params=params or {}, timeout=self._timeout)
            if resp.status_code == 429:  # rate limited — back off and retry
                wait = float(resp.headers.get("Retry-After", 2 ** attempt))
                time.sleep(min(wait, 30))
                continue
            resp.raise_for_status()
            return resp.json()
        resp.raise_for_status()  # exhausted retries
        return {}

    def iter_posts(self, limit: int = PAGE_LIMIT) -> Iterator[dict[str, Any]]:
        """Yield post records newest-first, following the keyset cursor until
        next_cursor is empty. Lazy: stops fetching further pages the moment the
        caller stops consuming (so the incremental stop-on-seen costs no extra
        page fetches)."""
        cursor: Optional[str] = None
        while True:
            params: dict[str, Any] = {"limit": str(limit)}
            if cursor:
                params["cursor"] = cursor
            data = self._get("/posts", params)
            posts = data.get("posts") or []
            for record in posts:
                if isinstance(record, dict):
                    yield record
            cursor = data.get("next_cursor")
            if not cursor or not posts:
                break


# --------------------------------------------------------------------------- #
# Field helpers — best-effort, never raise
# --------------------------------------------------------------------------- #
def _str(value: Any) -> Optional[str]:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _int(value: Any) -> Optional[int]:
    if value is None or value == "":
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def epoch_to_iso(value: Any) -> Optional[str]:
    """Kliper `created_at`/`approved_at` are epoch seconds (float). -> ISO8601 UTC."""
    if value in (None, "", 0, "0"):
        return None
    try:
        return datetime.fromtimestamp(float(value), tz=timezone.utc).isoformat()
    except (TypeError, ValueError, OSError):
        return None


def make_post_id(platform: Optional[str], platform_post_id: Optional[str], kliper_id: Optional[str]) -> str:
    """Deterministic, idempotent post id: platform + native post id, falling back
    to the kliper id when the platform hasn't returned its own post id yet."""
    plat = (platform or "unknown").strip().lower() or "unknown"
    native = _str(platform_post_id)
    if native:
        return f"{plat}:{native}"
    return f"{plat}:kliper:{_str(kliper_id) or 'unknown'}"


# --------------------------------------------------------------------------- #
# Build a write-plan for one record (pure — no DB, no network)
# --------------------------------------------------------------------------- #
def build_plan(record: dict[str, Any], now_iso: str) -> dict[str, Any]:
    kliper_id = _str(record.get("kliper_id"))
    platform = _str(record.get("platform"))
    provider = (_str(record.get("provider")) or "").lower() or None
    platform_post_id = _str(record.get("platform_post_id"))
    drive_file_id = _str(record.get("source_drive_file_id"))
    source_url = _str(record.get("source_url"))
    scheduled_at = _str(record.get("scheduled_at_iso"))
    status = _str(record.get("status"))
    handle = _str(record.get("account_name"))
    approved_by = _int(record.get("approved_by_user"))
    title = _str(record.get("clip_hook")) or _str(record.get("clip_filename"))

    # content_id: the source asset. Prefer the Drive file id so drive.py can hang
    # the owner on the same row next step; fall back to the kliper id.
    content_id = drive_file_id or (f"kliper:{kliper_id}" if kliper_id else None)

    # provider routes the native id into the right column AND names the metrics
    # source the metrics step will query later.
    sprout_post_id = _str(record.get("sprout_message_id")) if provider == "sprout" else None
    publer_post_id = None
    if provider == "publer":
        publer_post_id = (
            _str(record.get("publer_post_id"))
            or _str(record.get("publer_id"))
            or platform_post_id
        )

    content = {
        "content_id": content_id,
        "title": title,
        "pipeline": "alt",
        "origin": "kliper",
        "source_drive_file_id": drive_file_id,
        "source_drive_url": source_url,
        "went_live_at": scheduled_at,
        "created_at": epoch_to_iso(record.get("created_at")),
    }

    post = {
        "post_id": make_post_id(platform, platform_post_id, kliper_id),
        "content_id": content_id,
        "platform": platform,
        "handle": handle,
        "handle_type": "alt",
        "status": status,
        "native_post_id": platform_post_id,
        "sprout_post_id": sprout_post_id,
        "publer_post_id": publer_post_id,
        "kliper_clip_id": kliper_id,
        "kliper_approved_by": approved_by,
        "metrics_source": provider,
        "source": "kliper",
        "published_at": scheduled_at,
        "ingested_at": now_iso,
    }

    return {
        "kliper_id": kliper_id,
        "provider": provider,
        "platform": platform,
        "content": content,
        "post": post,
        "has_drive_file_id": bool(drive_file_id),
    }


# --------------------------------------------------------------------------- #
# Writers (idempotent upserts) — COALESCE so best-effort nulls never clobber
# --------------------------------------------------------------------------- #
def _upsert_content(conn, c: dict) -> None:
    conn.execute(
        """
        INSERT INTO content (content_id, title, pipeline, origin,
            source_drive_file_id, source_drive_url, went_live_at, created_at,
            permalink_missing)
        VALUES (:content_id, :title, :pipeline, :origin,
            :source_drive_file_id, :source_drive_url, :went_live_at, :created_at, 0)
        ON CONFLICT(content_id) DO UPDATE SET
          title                = COALESCE(excluded.title, content.title),
          pipeline             = COALESCE(content.pipeline, excluded.pipeline),
          origin               = COALESCE(content.origin, excluded.origin),
          source_drive_file_id = COALESCE(excluded.source_drive_file_id, content.source_drive_file_id),
          source_drive_url     = COALESCE(excluded.source_drive_url, content.source_drive_url),
          went_live_at         = COALESCE(excluded.went_live_at, content.went_live_at),
          created_at           = COALESCE(content.created_at, excluded.created_at)
        """,
        c,
    )


def _upsert_post(conn, p: dict) -> None:
    conn.execute(
        """
        INSERT INTO posts (post_id, content_id, platform, handle, handle_type,
            status, native_post_id, sprout_post_id, publer_post_id, kliper_clip_id,
            kliper_approved_by, metrics_source, source, published_at, ingested_at)
        VALUES (:post_id, :content_id, :platform, :handle, :handle_type,
            :status, :native_post_id, :sprout_post_id, :publer_post_id, :kliper_clip_id,
            :kliper_approved_by, :metrics_source, :source, :published_at, :ingested_at)
        ON CONFLICT(post_id) DO UPDATE SET
          content_id         = COALESCE(excluded.content_id, posts.content_id),
          platform           = COALESCE(excluded.platform, posts.platform),
          handle             = COALESCE(excluded.handle, posts.handle),
          handle_type        = excluded.handle_type,
          status             = COALESCE(excluded.status, posts.status),
          native_post_id     = COALESCE(excluded.native_post_id, posts.native_post_id),
          sprout_post_id     = COALESCE(excluded.sprout_post_id, posts.sprout_post_id),
          publer_post_id     = COALESCE(excluded.publer_post_id, posts.publer_post_id),
          kliper_clip_id     = COALESCE(excluded.kliper_clip_id, posts.kliper_clip_id),
          kliper_approved_by = COALESCE(excluded.kliper_approved_by, posts.kliper_approved_by),
          metrics_source     = COALESCE(excluded.metrics_source, posts.metrics_source),
          source             = excluded.source,
          published_at       = COALESCE(excluded.published_at, posts.published_at),
          ingested_at        = excluded.ingested_at
        """,
        p,
    )


def write_plan(conn, plan: dict) -> None:
    if not plan["content"]["content_id"]:
        # Without a content_id we can't satisfy the posts.content_id FK target;
        # skip the orphan rather than crash the run.
        return
    _upsert_content(conn, plan["content"])
    _upsert_post(conn, plan["post"])


# --------------------------------------------------------------------------- #
# Incremental bookkeeping
# --------------------------------------------------------------------------- #
def load_seen_kliper_ids() -> set[str]:
    """Every kliper_clip_id already in posts. Safe (returns empty) when the DB
    file or the posts table doesn't exist yet — a fresh DB has nothing seen."""
    path = db.get_db_path()
    if not Path(path).exists():
        return set()
    conn = db.get_connection(path)
    try:
        rows = conn.execute(
            "SELECT kliper_clip_id FROM posts WHERE kliper_clip_id IS NOT NULL"
        ).fetchall()
        return {str(r[0]) for r in rows}
    except sqlite3.OperationalError:
        return set()
    finally:
        conn.close()


# --------------------------------------------------------------------------- #
# Dry-run printing
# --------------------------------------------------------------------------- #
def print_plan(plan: dict) -> None:
    c, p = plan["content"], plan["post"]
    print(f"\n[{plan['platform'] or '?'}/{plan['provider'] or '?'}] kliper_id {plan['kliper_id'] or '-'}")
    print(f"  post_id          : {p['post_id']}")
    print(f"  content_id       : {c['content_id'] or '-'}")
    print(f"  handle           : {p['handle'] or '-'}")
    print(f"  native_post_id   : {p['native_post_id'] or '-'}")
    print(f"  sprout_post_id   : {p['sprout_post_id'] or '-'}")
    print(f"  publer_post_id   : {p['publer_post_id'] or '-'}")
    print(f"  metrics_source   : {p['metrics_source'] or '-'}")
    print(f"  source_drive_file: {c['source_drive_file_id'] or '-'}")
    print(f"  approved_by_user : {p['kliper_approved_by'] if p['kliper_approved_by'] is not None else '-'}")
    print(f"  published_at     : {p['published_at'] or '-'}   status: {p['status'] or '-'}")


# --------------------------------------------------------------------------- #
# Run
# --------------------------------------------------------------------------- #
def run(
    limit: Optional[int] = None,
    dry_run: bool = False,
    full: bool = False,
    client: Optional[KliperClient] = None,
) -> int:
    cfg = load_config()
    if client is None:
        cf = None
        if cfg.get("cf_client_id"):
            cf = {"cf_client_id": cfg["cf_client_id"], "cf_client_secret": cfg["cf_client_secret"]}
        client = KliperClient(cfg["base"], cfg["key"], cf=cf)

    now_iso = datetime.now(timezone.utc).isoformat()
    seen_ids: set[str] = set() if full else load_seen_kliper_ids()

    mode = "full re-page" if full else f"incremental (DB already has {len(seen_ids)} kliper ids)"
    print(f"{'DRY-RUN: ' if dry_run else ''}fetching Kliper /posts newest-first — {mode}.")

    conn = None
    if not dry_run:
        db.init_db()  # ensure schema + migrations
        conn = db.get_connection()

    processed = skipped_no_id = 0
    by_provider: dict[str, int] = {}
    by_platform: dict[str, int] = {}
    with_drive = 0
    stop_reason = "reached end of feed (next_cursor empty)"
    stop_detail: Optional[str] = None
    try:
        for record in client.iter_posts():
            kid = _str(record.get("kliper_id"))

            # INCREMENTAL stop: keyset is newest-first, so the first already-stored
            # id means everything beyond is older and already ingested.
            if not full and kid and kid in seen_ids:
                stop_reason = "hit already-stored kliper_id (incremental stop)"
                stop_detail = kid
                break

            if limit is not None and processed >= limit:
                stop_reason = f"reached --limit {limit}"
                break

            plan = build_plan(record, now_iso)
            if not plan["content"]["content_id"]:
                skipped_no_id += 1
                continue

            if dry_run:
                print_plan(plan)
            else:
                write_plan(conn, plan)

            processed += 1
            if plan["provider"]:
                by_provider[plan["provider"]] = by_provider.get(plan["provider"], 0) + 1
            if plan["platform"]:
                by_platform[plan["platform"]] = by_platform.get(plan["platform"], 0) + 1
            if plan["has_drive_file_id"]:
                with_drive += 1

        if conn is not None:
            conn.commit()
    finally:
        if conn is not None:
            conn.close()

    verb = "would write" if dry_run else "wrote"
    print("\n" + "=" * 64)
    print(f"SUMMARY ({'dry-run' if dry_run else 'write'})")
    print(f"  posts {verb:<10}                  : {processed}")
    prov = ", ".join(f"{k}={v}" for k, v in sorted(by_provider.items())) or "(none)"
    print(f"  by provider                        : {prov}")
    plat = ", ".join(f"{k}={v}" for k, v in sorted(by_platform.items())) or "(none)"
    print(f"  by platform                        : {plat}")
    print(f"  with source_drive_file_id          : {with_drive} / {processed}")
    print(f"  skipped (no content_id / kliper_id): {skipped_no_id}")
    print(f"  stopped because                    : {stop_reason}"
          + (f" (id {stop_detail})" if stop_detail else ""))
    print("=" * 64)
    return 0


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Ingest Kliper alt-handle posts into attribution.db (read-only against Kliper)."
    )
    parser.add_argument("--limit", type=int, default=None, help="Max records to process.")
    parser.add_argument("--dry-run", action="store_true", help="Print the plan; touch no DB.")
    parser.add_argument("--full", action="store_true",
                        help="Re-page the entire feed (ignore the incremental stop).")
    args = parser.parse_args(argv)

    try:
        return run(limit=args.limit, dry_run=args.dry_run, full=args.full)
    except ConfigError as exc:
        print(f"[kliper] {exc}", file=sys.stderr)
        return 2
    except requests.HTTPError as exc:
        print(f"[kliper] Kliper API error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

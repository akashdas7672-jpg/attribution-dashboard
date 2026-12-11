"""Pull published-post analytics from Sprout Social -> attribution.db.

READ-ONLY against Sprout. Writes only the local SQLite DB (posts + post_metrics).

Confirmed API shape (see scripts/sprout_probe.py):
  - Auth: Authorization: Bearer <SPROUT_API_TOKEN>. Base https://api.sproutsocial.com/v1/.
  - analytics/posts is POST (filters in the body) but a READ — it returns analytics.
  - It requires `customer_profile_id.eq(<one id>)` — one profile per request,
    `.in(...)` is rejected. So we iterate every profile from the CSV.
  - Post metrics use the `lifetime.` prefix; networks/post_types return different
    subsets, so every metric read is best-effort and missing fields are tolerated.
  - The analytics post id is `guid` (network-native, e.g. 'ytvid:<id>'), NOT the
    Sprout message id. The dashboard join key is `perma_link`.

Profiles: data/sprout_profiles.csv — columns "Sprout Id" (customer_profile_id),
"Type" (network), "Name", "Link". ALL profiles are pulled (main + alt handles).

Per published post we write:
  - posts (COALESCE upsert): post_id = network + native id; platform = mapped
    network (fb_instagram_account->instagram, twitter->x); handle = profile name;
    handle_type='alt' for now; permalink = perma_link; native_post_id;
    post_format = the network post_type (FACEBOOK_REEL, ...); published_at =
    created_time; source='sprout'. content_id = the post's own id (a standalone
    content row) — re-linked to the real creative via permalink later.
  - post_metrics (append-only history, one row per post per DAY): captured_at is
    day-anchored to midnight UTC, source_system='sprout'. The PK
    (post_id, captured_at, source_system) + ON CONFLICT DO UPDATE make a same-day
    re-run REFRESH that day's row (idempotent) while a new day APPENDS a snapshot —
    so a metric time series accrues for velocity/momentum without duplicates.

Usage:
  python ingest/sprout.py --dry-run                  # print per-profile, write nothing
  python ingest/sprout.py --dry-run --limit-profiles 3
  python ingest/sprout.py --days 30                  # change the lookback window
  python ingest/sprout.py                            # write metrics for all profiles
"""

from __future__ import annotations

import argparse
import csv
import os
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator, Optional

import requests
from dotenv import load_dotenv

# Make `db` importable whether run as a script or a module.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from db import db  # noqa: E402
# Pure permalink->key function. `web` is a namespace package and web/post_key.py
# imports only re+urlparse, so this pulls in no web app and creates no cycle.
from web.post_key import post_key as _post_key  # noqa: E402

load_dotenv()

SPROUT_API_BASE = "https://api.sproutsocial.com/v1"
DEFAULT_CUSTOMER_ID = "2829409"
# Repo-root-anchored — the on-demand sync runs inside a server process whose
# cwd is NOT the repo root (a relative path broke the first button sync).
DEFAULT_PROFILES_CSV = str(Path(__file__).resolve().parent.parent / "data" / "sprout_profiles.csv")
DEFAULT_DAYS = 90

# Sprout network_type -> our canonical platform label.
NETWORK_TO_PLATFORM = {
    "fb_instagram_account": "instagram",
    "twitter": "x",
    "facebook": "facebook",
    "tiktok": "tiktok",
    "youtube": "youtube",
    "threads": "threads",
    "linkedin": "linkedin",
}

# Requested lifetime metrics (the `lifetime.` prefix is required). The API prunes
# what a network/post_type doesn't support; we also auto-drop invalid/unauthorized.
LIFETIME_METRICS = [
    "lifetime.impressions", "lifetime.impressions_unique", "lifetime.video_views",
    "lifetime.engagements", "lifetime.likes", "lifetime.comments_count",
    "lifetime.shares_count", "lifetime.reactions", "lifetime.post_content_clicks",
    # saves/bookmarks: live in the API for IG (verified by the W27 numbers-QA probe);
    # networks that reject it are auto-pruned per-profile by the invalid/unauthorized
    # handling below, so adding it never breaks another platform's pull.
    "lifetime.saves",
]
ANALYTICS_FIELDS = ["guid", "perma_link", "text", "post_type", "network", "internal", "created_time"]

# ADDITIVE fields: requested for every profile alongside ANALYTICS_FIELDS, but dropped
# and retried per-profile if a network ever rejects them (see _fields_rejected below).
# The split exists because Sprout's rejection is all-or-nothing and ANONYMOUS — the body
# is exactly {"error":"Requested invalid fields"}, naming nothing — so the only safe
# prune is "drop the optional set and retry". A field in ANALYTICS_FIELDS is load-bearing
# (guid/perma_link build post_id) and must still fail LOUDLY rather than be pruned away.
#
# content_category = Sprout's own format class. The vocabulary is OPEN (TEXT, PHOTO,
# VIDEO, LINK, ALBUM, POLL and DOCUMENT all observed; the last three only showed up on
# pulls wider than the one that found the first four), so it is stored exactly as served.
# Verified 2026-07-27 against all 144 profiles: every one of the 7 networks accepts it
# and serves it on 4,853/4,853 rows, and a WITH-vs-WITHOUT diff over 350 records found
# every other field byte-identical. So it is requested everywhere, not LinkedIn-only.
OPTIONAL_ANALYTICS_FIELDS = ["content_category"]

# lifetime.<metric> -> post_metrics column.
METRIC_TO_COLUMN = {
    "lifetime.impressions": "impressions",
    "lifetime.video_views": "views",
    "lifetime.impressions_unique": "reach",
    "lifetime.likes": "likes",
    "lifetime.comments_count": "comments",
    "lifetime.shares_count": "shares",
    "lifetime.saves": "saves",
    "lifetime.engagements": "engagements",
}
METRIC_COLUMNS = [
    "impressions", "views", "reach", "likes", "comments", "shares",
    "saves", "engagements", "watch_time_seconds", "engagement_rate",
]

import re  # noqa: E402

_INVALID_RE = re.compile(r"invalid metrics:\s*\[?([^\]]+?)\]?\s*$", re.IGNORECASE)
_UNAUTH_RE = re.compile(r"unauthorized metrics in request:\s*\[([^\]]+)\]", re.IGNORECASE)
# Sprout's invalid-FIELD rejection. Deliberately does not overlap the metric patterns
# above: those name the offending metrics, this one names nothing at all.
_INVALID_FIELDS_RE = re.compile(r"invalid fields", re.IGNORECASE)


# --------------------------------------------------------------------------- #
# Config + profiles
# --------------------------------------------------------------------------- #
class ConfigError(RuntimeError):
    pass


def load_config() -> dict[str, str]:
    token = os.environ.get("SPROUT_API_TOKEN")
    if not token:
        raise ConfigError(
            "Missing SPROUT_API_TOKEN. Set it in .env (see config.example.env)."
        )
    return {
        "token": token,
        "customer_id": os.environ.get("SPROUT_CUSTOMER_ID") or DEFAULT_CUSTOMER_ID,
    }


def load_profiles(csv_path: str) -> list[dict[str, str]]:
    """Read data/sprout_profiles.csv -> [{id, network, name, link}]. Tolerant of
    column-name whitespace/casing; skips rows without a numeric Sprout Id."""
    path = Path(csv_path)
    if not path.exists():
        raise ConfigError(
            f"Profiles CSV not found: {csv_path}. Expected columns: "
            "'Sprout Id', 'Type', 'Name', 'Link'."
        )
    profiles: list[dict[str, str]] = []
    with open(path, newline="", encoding="utf-8-sig") as f:
        reader = csv.DictReader(f)
        norm = {(k or "").strip().lower(): k for k in (reader.fieldnames or [])}
        col_id = norm.get("sprout id") or norm.get("id")
        col_type = norm.get("type") or norm.get("network")
        col_name = norm.get("name")
        col_link = norm.get("link")
        if not col_id:
            raise ConfigError(f"CSV {csv_path} has no 'Sprout Id' column (found {reader.fieldnames}).")
        for row in reader:
            raw_id = (row.get(col_id) or "").strip()
            if not raw_id.isdigit():
                continue
            profiles.append({
                "id": raw_id,
                "network": (row.get(col_type) or "").strip() if col_type else "",
                "name": (row.get(col_name) or "").strip() if col_name else "",
                "link": (row.get(col_link) or "").strip() if col_link else "",
            })
    return profiles


# --------------------------------------------------------------------------- #
# Sprout client (read-only)
# --------------------------------------------------------------------------- #
class SproutClient:
    def __init__(self, token: str, customer_id: str, timeout: int = 30):
        self._customer_id = customer_id
        self._timeout = timeout
        self._session = requests.Session()
        self._session.headers.update({
            "Authorization": f"Bearer {token}",
            "Accept": "application/json",
            "Content-Type": "application/json",
            "User-Agent": "sprout-ingest/1.0 (read-only)",
        })

    def _post(self, path: str, body: dict) -> requests.Response:
        import json as _json
        import time

        url = f"{SPROUT_API_BASE}{path}"
        for attempt in range(5):
            resp = self._session.post(url, data=_json.dumps(body), timeout=self._timeout)
            if resp.status_code == 429:
                wait = float(resp.headers.get("Retry-After", 2 ** attempt))
                time.sleep(min(wait, 30))
                continue
            return resp
        return resp

    def analytics_page(
        self, profile_id: str, metrics: list[str], date_filter: str, page: int
    ) -> tuple[Optional[dict], list[str], Optional[str]]:
        """One analytics/posts page for a profile, auto-pruning invalid/unauthorized
        metrics AND — separately — optional fields a network rejects.
        Returns (json_or_None, used_metrics, error). json has data + paging."""
        used = list(metrics)
        fields = ANALYTICS_FIELDS + OPTIONAL_ANALYTICS_FIELDS
        # The metric-prune budget is unchanged at 6 attempts. The field prune can fire
        # at most once (it drops the whole optional set), so it gets its own +1 rather
        # than eating an attempt the metric pruning was relying on. With no optional
        # fields configured this is exactly the pre-existing 6.
        attempts = 6 + (1 if fields != ANALYTICS_FIELDS else 0)
        for _ in range(attempts):
            body = {
                "filters": [f"customer_profile_id.eq({profile_id})", date_filter],
                "metrics": used,
                "fields": fields,
                "page": page,
            }
            resp = self._post(f"/{self._customer_id}/analytics/posts", body)
            if resp.status_code == 200:
                try:
                    return resp.json(), used, None
                except ValueError:
                    return None, used, "non-json 200 body"
            err = _error_text(resp)
            drop = _metrics_to_drop(err)
            if drop:
                used = [m for m in used if m not in drop]
                if not used:
                    return None, used, "all metrics pruned"
                continue
            # Optional field rejected by this network: drop the optional set and retry
            # ONCE, so the profile still ingests (minus that column) instead of losing
            # its entire pull. The guard `fields != ANALYTICS_FIELDS` is what makes this
            # fire at most once — a second invalid-fields error means a REQUIRED field is
            # the problem, which falls through to the loud error below by design.
            if _INVALID_FIELDS_RE.search(err) and fields != ANALYTICS_FIELDS:
                print(
                    f"  [sprout] profile {profile_id}: Sprout rejected optional field(s) "
                    f"{OPTIONAL_ANALYTICS_FIELDS} — retrying without them; this profile's "
                    f"rows will have no content_category.",
                    file=sys.stderr,
                )
                fields = list(ANALYTICS_FIELDS)
                continue
            return None, used, f"HTTP {resp.status_code} {err[:140]}"
        return None, used, "metric pruning exhausted"

    def iter_profile_posts(
        self, profile_id: str, metrics: list[str], date_filter: str
    ) -> Iterator[dict]:
        """Yield every analytics post for a profile, paging until exhausted."""
        page = 1
        while True:
            data, _used, err = self.analytics_page(profile_id, metrics, date_filter, page)
            if err or not data:
                if err:
                    raise SproutPageError(err)
                break
            records = data.get("data") or []
            for rec in records:
                if isinstance(rec, dict):
                    yield rec
            paging = data.get("paging") or {}
            total_pages = paging.get("total_pages")
            if total_pages is not None:
                if page >= int(total_pages):
                    break
            elif not records:
                break
            page += 1


class SproutPageError(RuntimeError):
    pass


def _error_text(resp: requests.Response) -> str:
    try:
        data = resp.json()
    except ValueError:
        return resp.text or ""
    if isinstance(data, dict):
        return str(data.get("error") or data.get("message") or data)
    return str(data)


def _metrics_to_drop(err: str) -> set[str]:
    m_un = _UNAUTH_RE.search(err)
    if m_un:
        return {x.strip() for x in m_un.group(1).split(",")}
    m_inv = _INVALID_RE.search(err)
    if m_inv:
        return {x.strip() for x in m_inv.group(1).split(",")}
    return set()


# --------------------------------------------------------------------------- #
# Mapping (pure)
# --------------------------------------------------------------------------- #
def platform_for(network: str) -> str:
    net = (network or "").strip().lower()
    return NETWORK_TO_PLATFORM.get(net, net)


def _num(value: Any) -> Optional[float]:
    if value is None or value == "":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _native_id_from_guid(guid: Optional[str], perma_link: Optional[str]) -> Optional[str]:
    """The network-native post id. Sprout's guid is like 'ytvid:VIDEOID' or
    'p:PAGEID_POSTID' — take the part after the first ':' as the native id;
    fall back to the perma_link."""
    if guid:
        return guid.split(":", 1)[1] if ":" in guid else guid
    return perma_link


def day_anchor(dt: datetime) -> str:
    """Midnight-UTC ISO of dt's date — the day-anchored captured_at for a snapshot.
    One row per post per DAY: a same-day re-run UPSERTs that day's row (idempotent)
    instead of appending a second point. captured_at is the velocity time axis."""
    return (
        dt.astimezone(timezone.utc)
        .replace(hour=0, minute=0, second=0, microsecond=0)
        .isoformat()
    )


def _gap_days(prev_iso: Optional[str], cur_iso: str) -> Optional[float]:
    """Whole-day-ish gap between two captured_at stamps; None if no previous."""
    if not prev_iso:
        return None
    try:
        return round(
            (datetime.fromisoformat(cur_iso) - datetime.fromisoformat(prev_iso)).total_seconds()
            / 86400.0,
            1,
        )
    except ValueError:
        return None


def _print_snapshot_log(
    captured_at: str,
    prev_captured_at: Optional[str],
    ok: int,
    failed: int,
    posts_written: int,
    with_metrics: int,
) -> None:
    """One-line, grep-able record of every snapshot run so missed days are visible
    in the LaunchAgent log. Shows new vs previous captured_at and the gap in days."""
    gap = _gap_days(prev_captured_at, captured_at)
    if prev_captured_at is None:
        body = "prev=(none — first snapshot)  gap=n/a"
    else:
        missed = max(0, int(round(gap)) - 1) if gap is not None else 0
        note = f"  ⚠ {missed} day(s) missed — interval resolution reduced" if missed >= 1 else ""
        body = f"prev={prev_captured_at}  gap={gap}d{note}"
    print(
        f"[snapshot] new={captured_at}  {body}  | "
        f"profiles={ok}/{ok + failed} ok  | posts_written={posts_written}  | with_metrics={with_metrics}"
    )


def build_plan(
    record: dict, profile: dict, captured_at: str, ingested_at: Optional[str] = None
) -> dict[str, Any]:
    # captured_at = the day-anchored snapshot timestamp (the velocity time axis).
    # ingested_at = the exact wall-clock of this run (audit only). They differ so a
    # same-day re-run UPSERTs one snapshot row yet still records when it last ran.
    if ingested_at is None:
        ingested_at = captured_at
    guid = (record.get("guid") or "").strip() or None
    perma_link = (record.get("perma_link") or "").strip() or None
    network = record.get("network") or profile.get("network")
    platform = platform_for(network)
    post_format = (record.get("post_type") or "").strip() or None
    # Sprout's own format class, stored AS SERVED (no allowlist, no normalisation) so a
    # value Sprout adds later lands in the column instead of being silently dropped.
    # Absent whenever the field was pruned for this profile -> None -> COALESCE keeps
    # any value an earlier pull already stored.
    #
    # The isinstance guard is deliberate and NOT the idiom used by the fields above. This
    # field's vocabulary is open and still growing (ALBUM, POLL and DOCUMENT each appeared
    # only on a wider pull), so it is the likeliest to change shape. A bare .strip() on a
    # non-string raises AttributeError, which run() does NOT catch — it is not a
    # SproutPageError, so it would escape the per-profile handler and abort the whole
    # pull, every remaining profile included. Fail CLOSED to None instead: an unusable
    # value reads as "no category", which COALESCE then treats as "leave what's there".
    raw_category = record.get("content_category")
    content_category = (raw_category.strip() or None) if isinstance(raw_category, str) else None
    created_time = (record.get("created_time") or "").strip() or None
    native_id = _native_id_from_guid(guid, perma_link)

    # Stable post id: platform + native id (guid keeps it unique across networks).
    post_id = f"{platform}:{guid}" if guid else (
        f"{platform}:{native_id}" if native_id else None
    )
    # Standalone content row keyed on the post's own id; the real creative links
    # in later via permalink, so content_id stays distinct from any clickup/kliper id.
    content_id = f"sprout:{guid}" if guid else (post_id and f"sprout:{post_id}")

    metrics_raw = record.get("metrics") if isinstance(record.get("metrics"), dict) else {}
    mapped: dict[str, Optional[float]] = {col: None for col in METRIC_COLUMNS}
    for metric_key, col in METRIC_TO_COLUMN.items():
        if metric_key in metrics_raw:
            mapped[col] = _num(metrics_raw[metric_key])
    has_metrics = any(mapped[c] is not None for c in mapped)
    # engagement_rate only if derivable (engagements / impressions). Left null otherwise.
    eng = _num(metrics_raw.get("lifetime.engagements"))
    impr = _num(metrics_raw.get("lifetime.impressions"))
    if eng is not None and impr:
        mapped["engagement_rate"] = round(eng / impr, 6)

    post = {
        "post_id": post_id,
        "content_id": content_id,
        "platform": platform,
        "handle": profile.get("name") or None,
        "handle_type": "alt",
        "post_format": post_format,
        "content_category": content_category,
        "permalink": perma_link,
        # Set at WRITE time, not only by the boot-time backfill: a NULL post_key
        # cannot collide, so the dedup index only protects rows that carry one.
        "post_key": _post_key(perma_link),
        "native_post_id": native_id,
        "source": "sprout",
        "published_at": created_time,
        "ingested_at": ingested_at,
    }
    content = {
        "content_id": content_id,
        "title": (record.get("text") or "").strip() or None,
        "pipeline": "alt",
        "origin": "sprout",
        "permalink_missing": 0,
    }
    metrics_row = {
        "post_id": post_id,
        "captured_at": captured_at,
        "source_system": "sprout",
        **mapped,
    }
    return {
        "post_id": post_id,
        "platform": platform,
        "post_format": post_format,
        "content": content,
        "post": post,
        "metrics": metrics_row,
        "has_metrics": has_metrics,
        # A row is only worth STORING if it is a post of the kind the rest of the
        # stack reconciles against A.I.R. Stories and replies are neither: A.I.R.
        # holds none of them (measured 2026-09-25 — zero stories in 38,785 IG rows,
        # and X replies are `post_category = COMMENT`, excluded by its own reader).
        # They were being ingested and then filtered back out at read time, which
        # left 2,395 story rows sitting in a posts table whose whole purpose is to
        # mirror A.I.R. — and produced a phantom "A.I.R. is missing 1,835 posts".
        # Refused at the door instead: what we do not report, we do not store.
        "valid": bool(post_id) and post_format not in NOT_INGESTED_FORMATS,
    }


# --------------------------------------------------------------------------- #
# Writers (idempotent)
# --------------------------------------------------------------------------- #
def _upsert_content(conn, c: dict) -> None:
    conn.execute(
        """
        INSERT INTO content (content_id, title, pipeline, origin, permalink_missing)
        VALUES (:content_id, :title, :pipeline, :origin, :permalink_missing)
        ON CONFLICT(content_id) DO UPDATE SET
          title    = COALESCE(content.title, excluded.title),
          pipeline = COALESCE(content.pipeline, excluded.pipeline),
          origin   = COALESCE(content.origin, excluded.origin)
        """,
        c,
    )


# Sprout rows whose post_key another source already holds. Counted so a run says
# how much of its output A.I.R. is already the key-holder for — the number that
# makes the Sprout post writer redundant and Gate 4 safe to close.
DEFERRED_TO_HOLDER = {"n": 0}

# Formats this ingest REFUSES TO STORE, because nothing downstream reports them
# and A.I.R.'s corpus does not contain them. Kept byte-identical in meaning to
# web.api.NON_CORPUS_FORMATS + EXCLUDED_FORMATS; a drift test pins the pair
# (tests/ingest/test_sprout_refuses_non_corpus.py), because the failure mode of
# these two lists disagreeing is silent: rows accumulate that no view will ever
# show and every reconciliation will keep counting as a gap.
NOT_INGESTED_FORMATS: frozenset = frozenset({
    "INSTAGRAM_STORY",    # ephemeral; A.I.R. holds zero
    "FACEBOOK_AD",        # paid; A.I.R. holds zero
    "TWITTER_REPLY",      # conversational; A.I.R. files these as post_category COMMENT
    "RETWEET_COMMENT",    # quote-RT; same
})


def _upsert_post(conn, p: dict) -> None:
    """Write the Sprout post row, DEFERRING to whoever already holds its key.

    `uq_posts_post_key_metric_src` allows ONE metric-bearing row (source
    sprout|air) per post_key. `ON CONFLICT(post_id)` does not cover it: when
    A.I.R. already holds the key under its own id, this insert raises and — since
    the whole sync source shares one transaction — took the entire Sprout pass
    down with it (`IntegrityError: UNIQUE constraint failed: posts.post_key`,
    2026-09-25, the first run after the replica widened to every A.I.R.
    portfolio and started inserting rows in key-space Sprout also writes).

    The rule is the one ingest/air_replica already follows: the existing holder
    keeps the key. This row is still written — its metrics have somewhere to
    land — but WITHOUT a post_key, so it cannot contend. Nothing is lost: A.I.R.
    outranks Sprout for every metric field now (web.api.METRIC_SOURCE_RANK), so
    the holder's numbers are the ones the dashboard was going to read anyway.
    """
    try:
        conn.execute("SAVEPOINT sprout_post")
        _insert_post_row(conn, p)
        conn.execute("RELEASE SAVEPOINT sprout_post")
        return
    except sqlite3.IntegrityError:
        conn.execute("ROLLBACK TO SAVEPOINT sprout_post")
        conn.execute("RELEASE SAVEPOINT sprout_post")
    DEFERRED_TO_HOLDER["n"] += 1
    _insert_post_row(conn, {**p, "post_key": None})


def _insert_post_row(conn, p: dict) -> None:
    conn.execute(
        """
        INSERT INTO posts (post_id, content_id, platform, handle, handle_type,
            post_format, content_category, permalink, post_key, native_post_id, source,
            published_at, ingested_at)
        VALUES (:post_id, :content_id, :platform, :handle, :handle_type,
            :post_format, :content_category, :permalink, :post_key, :native_post_id, :source,
            :published_at, :ingested_at)
        ON CONFLICT(post_id) DO UPDATE SET
          content_id     = COALESCE(posts.content_id, excluded.content_id),
          platform       = COALESCE(excluded.platform, posts.platform),
          handle         = COALESCE(excluded.handle, posts.handle),
          handle_type    = COALESCE(posts.handle_type, excluded.handle_type),
          post_format    = COALESCE(excluded.post_format, posts.post_format),
          -- Same precedence as post_format: a fresh value wins, but a pull that did NOT
          -- carry the field (pruned profile, or a non-sprout writer) must never blank an
          -- existing one. This is also what makes the backfill re-runnable.
          content_category = COALESCE(excluded.content_category, posts.content_category),
          permalink      = COALESCE(excluded.permalink, posts.permalink),
          post_key       = COALESCE(excluded.post_key, posts.post_key),
          native_post_id = COALESCE(excluded.native_post_id, posts.native_post_id),
          source         = COALESCE(posts.source, excluded.source),
          published_at   = COALESCE(excluded.published_at, posts.published_at),
          ingested_at    = excluded.ingested_at
        """,
        p,
    )


def _insert_metrics(conn, m: dict) -> None:
    # Append-only history with per-DAY idempotency. captured_at is day-anchored, so
    # the PK (post_id, captured_at, source_system) is one row per post per day.
    # DO UPDATE (not DO NOTHING) means a same-day re-run REFRESHES that day's row
    # with the latest reading — e.g. a morning partial run completed in the evening —
    # rather than leaving a stale value or banking a duplicate.
    conn.execute(
        """
        INSERT INTO post_metrics (post_id, captured_at, source_system,
            impressions, views, reach, likes, comments, shares, saves,
            engagements, watch_time_seconds, engagement_rate)
        VALUES (:post_id, :captured_at, :source_system,
            :impressions, :views, :reach, :likes, :comments, :shares, :saves,
            :engagements, :watch_time_seconds, :engagement_rate)
        ON CONFLICT(post_id, captured_at, source_system) DO UPDATE SET
            impressions        = excluded.impressions,
            views              = excluded.views,
            reach              = excluded.reach,
            likes              = excluded.likes,
            comments           = excluded.comments,
            shares             = excluded.shares,
            saves              = excluded.saves,
            engagements        = excluded.engagements,
            watch_time_seconds = excluded.watch_time_seconds,
            engagement_rate    = excluded.engagement_rate
        """,
        m,
    )


def write_plan(conn, plan: dict) -> None:
    if not plan["valid"]:
        return
    _upsert_content(conn, plan["content"])
    _upsert_post(conn, plan["post"])
    _insert_metrics(conn, plan["metrics"])


# --------------------------------------------------------------------------- #
# Dry-run printing
# --------------------------------------------------------------------------- #
def print_profile_summary(profile: dict, n_posts: int, n_metrics: int, sample: Optional[dict]) -> None:
    print(f"\n[{profile['network']}] profile {profile['id']} — {profile['name'] or '(no name)'}")
    print(f"  posts in window      : {n_posts}")
    print(f"  posts with metrics   : {n_metrics}")
    if sample:
        p, m = sample["post"], sample["metrics"]
        print(f"  sample post_id       : {p['post_id']}")
        print(f"  sample post_format   : {sample['post_format'] or '-'}")
        print(f"  sample content_categ.: {p['content_category'] or '-'}")
        print(f"  sample permalink     : {p['permalink'] or '-'}")
        print(f"  sample published_at  : {p['published_at'] or '-'}")
        mapped = {k: m[k] for k in METRIC_COLUMNS if m[k] is not None}
        print(f"  sample mapped metrics: {mapped or '(none returned)'}")


# --------------------------------------------------------------------------- #
# Run
# --------------------------------------------------------------------------- #
def run(
    days: int = DEFAULT_DAYS,
    dry_run: bool = False,
    limit_profiles: Optional[int] = None,
    csv_path: str = DEFAULT_PROFILES_CSV,
    client: Optional[SproutClient] = None,
    profiles: Optional[list[dict]] = None,
    stats_out: Optional[dict] = None,
) -> int:
    """Returns an EXIT CODE, not a count. `stats_out`, when given, is filled with
    what the run did — web/job_health needs units of work to raise EMPTY, and an
    exit code of 0 would read as "zero work" and fire a false alarm forever."""
    cfg = load_config()
    if client is None:
        client = SproutClient(cfg["token"], cfg["customer_id"])
    if profiles is None:
        profiles = load_profiles(csv_path)
    if limit_profiles is not None:
        profiles = profiles[:limit_profiles]

    end = datetime.now(timezone.utc)
    start = end - timedelta(days=days)
    fmt = "%Y-%m-%dT%H:%M:%S"
    date_filter = f"created_time.in({start.strftime(fmt)}..{end.strftime(fmt)})"
    ingested_at_iso = end.isoformat()      # exact wall-clock of this run (audit)
    snapshot_at = day_anchor(end)          # day-anchored captured_at (velocity axis)

    print(f"{'DRY-RUN: ' if dry_run else ''}Sprout analytics over {days}d "
          f"for {len(profiles)} profile(s); customer {cfg['customer_id']}.")

    conn = None
    prev_captured_at: Optional[str] = None
    if not dry_run:
        db.init_db()
        conn = db.get_connection()
        # The most recent EARLIER snapshot (excludes today's anchor on a re-run) —
        # used only for the per-run gap log so missed days are visible.
        row = conn.execute(
            "SELECT MAX(captured_at) AS m FROM post_metrics WHERE captured_at < ?",
            (snapshot_at,),
        ).fetchone()
        prev_captured_at = row["m"] if row and row["m"] else None

    total_posts = total_metrics = total_written = 0
    profiles_ok = profiles_failed = 0
    by_platform: dict[str, int] = {}
    try:
        for profile in profiles:
            try:
                n_posts = n_metrics = 0
                sample: Optional[dict] = None
                for record in client.iter_profile_posts(profile["id"], LIFETIME_METRICS, date_filter):
                    plan = build_plan(record, profile, snapshot_at, ingested_at_iso)
                    if not plan["valid"]:
                        continue
                    n_posts += 1
                    if plan["has_metrics"]:
                        n_metrics += 1
                    if sample is None and plan["has_metrics"]:
                        sample = plan
                    by_platform[plan["platform"]] = by_platform.get(plan["platform"], 0) + 1
                    if not dry_run:
                        write_plan(conn, plan)
                        total_written += 1
                profiles_ok += 1
                total_posts += n_posts
                total_metrics += n_metrics
                if dry_run:
                    print_profile_summary(profile, n_posts, n_metrics, sample or _sample_without_metrics(profile, client, date_filter, snapshot_at))
                else:
                    print(f"  [{profile['network']}] {profile['id']} {profile['name'][:30]:30} "
                          f"posts={n_posts} metrics={n_metrics}")
            except SproutPageError as exc:
                profiles_failed += 1
                print(f"  [{profile['network']}] {profile['id']} — FETCH ERROR: {exc}", file=sys.stderr)
            if conn is not None:
                conn.commit()
    finally:
        if conn is not None:
            conn.close()

    verb = "would write" if dry_run else "wrote metric snapshots for"
    print("\n" + "=" * 64)
    print(f"SUMMARY ({'dry-run' if dry_run else 'write'})")
    print(f"  profiles processed   : {profiles_ok} ok, {profiles_failed} failed")
    print(f"  posts seen           : {total_posts}")
    print(f"  posts with metrics   : {total_metrics}")
    if not dry_run:
        print(f"  {verb:<20} : {total_written} post(s)")
    plat = ", ".join(f"{k}={v}" for k, v in sorted(by_platform.items())) or "(none)"
    print(f"  by platform          : {plat}")
    print("=" * 64)
    if not dry_run:
        _print_snapshot_log(
            snapshot_at, prev_captured_at, profiles_ok, profiles_failed, total_written, total_metrics
        )
    if stats_out is not None:
        stats_out.update(posts_seen=total_posts, metrics=total_metrics,
                         written=total_written, profiles_ok=profiles_ok,
                         profiles_failed=profiles_failed)

    return 0


def _sample_without_metrics(profile, client, date_filter, now_iso) -> Optional[dict]:
    """For dry-run, if no post had metrics, still surface one post's mapping."""
    try:
        for record in client.iter_profile_posts(profile["id"], LIFETIME_METRICS, date_filter):
            plan = build_plan(record, profile, now_iso)
            if plan["valid"]:
                return plan
    except SproutPageError:
        return None
    return None


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Ingest Sprout published-post analytics into attribution.db (read-only against Sprout)."
    )
    parser.add_argument("--days", type=int, default=DEFAULT_DAYS, help="Lookback window in days (default 90).")
    parser.add_argument("--dry-run", action="store_true", help="Print per-profile summaries; touch no DB.")
    parser.add_argument("--limit-profiles", type=int, default=None, help="Only process the first N profiles.")
    parser.add_argument("--csv", default=DEFAULT_PROFILES_CSV, help="Path to the profiles CSV.")
    args = parser.parse_args(argv)

    try:
        return run(days=args.days, dry_run=args.dry_run,
                   limit_profiles=args.limit_profiles, csv_path=args.csv)
    except ConfigError as exc:
        print(f"[sprout] {exc}", file=sys.stderr)
        return 2
    except requests.HTTPError as exc:
        print(f"[sprout] Sprout API error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

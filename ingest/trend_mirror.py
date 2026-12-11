"""Report-mirror ingest: Drive-fed daily trend report -> trend_report_mirror (+ adapter).

THE SECOND TREND STREAM. This repo already carries a trend pipeline — the
opportunity-brief contract (ingest/trend_report.py -> trend_reports/
trend_report_items -> audited corpus matcher -> plays). That chain is LIVE and
this module never writes to its tables directly. Instead:

  * the "trend-report-dashboard" payload (report-mirror: raw trends +
    display/numeric metric twins + thumbnails) is stored VERBATIM in
    trend_report_mirror, one row per report_date — /trends renders it (browse);
  * an ADAPTER derives a contract-v1 payload from each mirror day and lands it
    through the exact same drop-dir front door as a manual upload
    (auto_trend_report_<date>.json + the ingest/trend_report.py sweep), so the
    matcher/plays chain stays fed automatically once manual drops stop.

RECONCILIATION (signed off 2026-07-16): a manually dropped contract day ALWAYS
beats the adapter's derivation for the same date. Mechanism: the sweep sorts
files by name and is last-file-wins per report_date; "auto_trend_report_"
sorts before "trend_report_", so the manual file lands last. That ordering is
pinned by a test — if either filename ever changes, change the test AND this
comment in the same commit. The adapter also skips writing its file when a
manual one exists for the date (belt to the sweep's suspenders).

HONESTY RULES CARRIED IN THE DERIVATION (signed off 2026-07-16):
  * momentum is asserted only where the mirror carries a real signal —
    hashtag direction (up+momentum>=80 -> spiking, up -> building, stable ->
    sustained, down -> fading), x_trends category=="breaking" -> spiking, and
    a big_one pillar inherits the strongest derived momentum of its evidence
    hashtags. Everything else OMITS momentum: the plays engine already treats
    unknown momentum conservatively (weight 1, never act-now).
  * big_one.breaking[] items are NOT emitted as separate trends — they
    duplicate an x_trends breaking row (verified on the 2026-07-13 sample).
    A breaking item with NO token-overlapping x_trends counterpart is logged,
    never silently invented into an item.
  * unknown fields on a source object (keywords[] from 2026-07-16) ride along
    verbatim into the emitted trend -> preserved in trend_report_items.raw.

ID CONTINUITY: ids are deterministic kebab derivations (possessives stripped),
so the same hashtag/name/label yields the same id day over day. Before minting,
a 14-day lookback ADOPTS an existing trend_report_items id when it is an
unambiguous token-subset/superset of the candidate (e.g. mechanical
"catinthehat" adopts the hand-curated "catinthehat-animation") — that keeps
day-over-day momentum history intact across the manual->mirror handoff.
Adoptions are logged; any ambiguity keeps the mechanical id.

THUMBNAILS: payload image URLs are signed CDN links that expire within hours.
At ingest, each is downloaded to the thumb cache and the STORED payload's URL
is rewritten to our authed route (/api/trends/thumb/<date>/<hash>.<ext>).
A fetch miss keeps the original URL and counts honestly (thumbs_missed); a
broken thumbnail is never a fatal ingest error.

READ-ONLY against every external system: the fetches here are GETs (CDN
images; the Drive download lives in the Slice B pull job). Writes touch only
our SQLite, the thumb cache dir, and the adapter's drop-dir file.

Usage:
  python -m ingest.trend_mirror --backfill pulse/report-2026-07-13.json
  python -m ingest.trend_mirror --sweep            # every report-*.json in the mirror dir
  python -m ingest.trend_mirror --sweep --dry-run  # parse + summarize, write nothing
"""
from __future__ import annotations

import argparse
import copy
import hashlib
import json
import os
import re
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Iterable, Optional

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from db import db  # noqa: E402
from ingest import trend_report  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent

MIRROR_SCHEMA = "trend-report-dashboard"
KNOWN_MIRROR_VERSIONS = (1, 2, 3)
# The five main sections of a v1 payload. quiet_day: true makes EMPTY sections
# valid — presence of the keys is what we require, content stays defensive.
MAIN_SECTIONS = ("big_one", "tiktok_sounds", "tiktok_hashtags", "x_trends", "instagram")
# v2 adds two top-level sections (LinkedIn native-discovery + Founder Radar brand-
# mention monitor). Presence-only, same as MAIN_SECTIONS — inner fields stay
# the renderer's defensive job, never the validator's.
V2_SECTIONS = ("linkedin", "founder_radar")
# v3 adds three more top-level sections (today's brief, news, topic watch).
# Presence-only on the same terms as V2_SECTIONS — accepting the shape is all
# this does; the renderer still treats every inner field as untrusted.
V3_SECTIONS = ("today", "news", "topic_watch")

_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_MIRROR_FILE_RE = re.compile(r"^report-(\d{4}-\d{2}-\d{2})\.json$")

# Thumb fetch guards: images only, bounded size, bounded time.
_THUMB_MAX_BYTES = 5 * 1024 * 1024
_THUMB_TIMEOUT_S = 20
_CTYPE_EXT = {"image/webp": "webp", "image/jpeg": "jpg", "image/png": "png",
              "image/gif": "gif", "image/avif": "avif"}
_ALLOWED_EXTS = set(_CTYPE_EXT.values()) | {"jpeg"}

# The adapter's landed-file prefix lives in ingest/trend_report.py next to the
# PRECEDENCE RULE it participates in (adapter files yield to any other same-date
# file — enforced structurally in iter_payloads' sort key, not by alphabetics).
ADAPTER_PREFIX = trend_report.ADAPTER_FILE_PREFIX
MANUAL_PREFIX = "trend_report_"                # the upload endpoint's derived name

# The momentum vocabulary the adapter EMITS must stay word-for-word what
# ingest/plays.py INTERPRETS (MOMENTUM_WEIGHTS) — anything else silently scores
# as unknown (weight 1, never act-now). plays.py transitively imports the
# matcher package, so we keep a local table instead of importing it here;
# tests/ingest/test_trend_mirror.py pins parity and breaks CI on drift.
MOMENTUM_RANK = {"spiking": 3, "building": 2, "sustained": 1, "fading": 0}
_SPIKING_MOMENTUM_FLOOR = 80.0                 # hashtag momentum >= 80 + up -> spiking

ADOPT_LOOKBACK_DAYS = 14


# --------------------------------------------------------------------------- #
# Paths
# --------------------------------------------------------------------------- #
def _default_mirror_dir() -> Path:
    """Where daily report-YYYY-MM-DD.json mirror files land (the Slice B pull
    job downloads here; --backfill can ingest from anywhere). TREND_MIRROR_DIR
    override; volume-resolved via db.volume_path."""
    return db.volume_path("TREND_MIRROR_DIR", "trend_mirror",
                          ROOT / "data" / "trend_mirror")


def _default_thumbs_dir() -> Path:
    """Thumb cache root (TREND_THUMBS_DIR override; var/trend-thumbs locally,
    gitignored). NOTE: this dir is part of the DATA CONTRACT between ingest
    and the serving route — rewritten payload URLs point at files under it,
    so it must resolve identically in both processes and never change once
    payloads reference it."""
    return db.volume_path("TREND_THUMBS_DIR", "trend-thumbs",
                          ROOT / "var" / "trend-thumbs")


# --------------------------------------------------------------------------- #
# Validation
# --------------------------------------------------------------------------- #
def newer_version(obj) -> Optional[int]:
    """The payload's schema_version when it is a KNOWN-SCHEMA, HIGHER-version
    report we refuse to guess-map — else None. Kept separate from plain
    invalidity so callers can surface the 'new schema version' state."""
    if not isinstance(obj, dict) or obj.get("schema") != MIRROR_SCHEMA:
        return None
    sv = obj.get("schema_version")
    if isinstance(sv, bool) or not isinstance(sv, int):
        return None
    return sv if sv > max(KNOWN_MIRROR_VERSIONS) else None


def validate_mirror(obj) -> list[str]:
    """Every problem with a would-be mirror payload, as honest human-readable
    strings (empty list == valid)."""
    if not isinstance(obj, dict):
        return ["payload is not a JSON object"]
    if obj.get("schema") != MIRROR_SCHEMA:
        return [f"schema must be {MIRROR_SCHEMA!r} (got {obj.get('schema')!r})"]
    sv = obj.get("schema_version")
    if isinstance(sv, bool) or not isinstance(sv, int):
        return [f"schema_version must be an integer (got {sv!r})"]
    if sv not in KNOWN_MIRROR_VERSIONS:
        known = ", ".join(str(v) for v in KNOWN_MIRROR_VERSIONS)
        return [f"new schema_version {sv} — this build renders version(s) {known} only "
                "and refuses to guess-map a shape it doesn't know"]
    errs: list[str] = []
    rd = obj.get("report_date")
    if not isinstance(rd, str) or not _DATE_RE.match(rd):
        errs.append(f"report_date must be a YYYY-MM-DD string (got {rd!r})")
    else:
        try:
            datetime.strptime(rd, "%Y-%m-%d")
        except ValueError:
            errs.append(f"report_date {rd!r} is not a real calendar date")
    if "quiet_day" in obj and not isinstance(obj["quiet_day"], bool):
        errs.append(f"quiet_day must be a boolean (got {obj['quiet_day']!r})")
    missing = [s for s in MAIN_SECTIONS if s not in obj]
    if missing:
        errs.append("missing main section(s): " + ", ".join(missing) +
                    " (present-but-empty is valid on a quiet day; absent is not)")
    if sv >= 2:
        missing_v2 = [s for s in V2_SECTIONS if s not in obj]
        if missing_v2:
            errs.append("missing v2 section(s): " + ", ".join(missing_v2) +
                        " (schema_version 2 requires linkedin + founder_radar top-level "
                        "objects; inner fields stay defensive)")
    if sv >= 3:
        missing_v3 = [s for s in V3_SECTIONS if s not in obj]
        if missing_v3:
            errs.append("missing v3 section(s): " + ", ".join(missing_v3) +
                        " (schema_version 3 requires today + news + topic_watch "
                        "top-level objects; inner fields stay defensive)")
    return errs


# --------------------------------------------------------------------------- #
# Thumbnail cache + URL rewrite
# --------------------------------------------------------------------------- #
def _fetch_once(url: str) -> Optional[tuple[bytes, str]]:
    import requests  # noqa: PLC0415

    r = requests.get(url, timeout=(5, 15), stream=True)  # (connect, read)
    if r.status_code != 200:
        return None
    ctype = (r.headers.get("Content-Type") or "").split(";")[0].strip().lower()
    if not ctype.startswith("image/"):
        return None
    chunks: list[bytes] = []
    size = 0
    for chunk in r.iter_content(chunk_size=65536):
        size += len(chunk)
        if size > _THUMB_MAX_BYTES:
            return None
        chunks.append(chunk)
    return (b"".join(chunks), ctype) if chunks else None


def _fetch_image(url: str) -> Optional[tuple[bytes, str]]:
    """(bytes, content_type) for an image URL, or None. Never raises. One
    retry on a transient exception: the signed URLs expire within hours, so a
    one-off network blip at ingest time is a PERMANENT miss — worth one more
    attempt. A clean non-200/non-image answer is not retried (expiry is the
    expected failure mode and retrying it is pointless)."""
    for attempt in (1, 2):
        try:
            return _fetch_once(url)
        except Exception:  # noqa: BLE001 — a thumb miss is never fatal
            if attempt == 2:
                return None
    return None


# Payload keys that carry image URLs. The walk below rewrites ANY dict field
# with one of these names anywhere in the payload, so an additive v1 section
# (e.g. x_trends[].thumbnail_url appearing one day) gets cached automatically
# instead of silently shipping expiring CDN URLs that the thumbs_missed
# counter never saw. Content-type/size guards make over-matching safe.
_IMAGE_URL_KEYS = ("thumbnail_url", "image_url")


def _thumb_jobs(payload) -> list[tuple[dict, str]]:
    """(owning_object, url_key) pairs for every image-URL field anywhere in
    the payload. Mutating owning_object[url_key] rewrites the payload in place
    (callers pass a deep copy)."""
    jobs: list[tuple[dict, str]] = []

    def _walk(node) -> None:
        if isinstance(node, dict):
            for k, v in node.items():
                if k in _IMAGE_URL_KEYS and isinstance(v, str) and v:
                    jobs.append((node, k))
                else:
                    _walk(v)
        elif isinstance(node, list):
            for v in node:
                _walk(v)

    _walk(payload)
    return jobs


def _ext_for(url: str, ctype: str) -> Optional[str]:
    ext = _CTYPE_EXT.get(ctype)
    if ext:
        return ext
    tail = url.split("?")[0].rsplit(".", 1)
    if len(tail) == 2 and tail[1].lower() in _ALLOWED_EXTS:
        return tail[1].lower()
    return None


def cache_thumbs(payload: dict, report_date: str, thumbs_dir: Optional[Path] = None,
                 fetch: Optional[Callable[[str], Optional[tuple[bytes, str]]]] = None,
                 ) -> tuple[dict, int, int, list[str]]:
    """Deep-copy the payload, download every image URL into
    <thumbs_dir>/<report_date>/<sha16>.<ext>, and rewrite the copy's URLs to
    the authed serving route. Returns (rewritten_payload, cached, missed,
    miss_notes). A miss keeps the original URL — honest degrade, never fatal.

    File names are derived from the ORIGINAL URL's sha256, and an already-
    cached file is REUSED without refetching — so re-ingesting a day after
    its signed URLs expired (same-day correction, mtime-only touch) keeps the
    working thumbnails instead of regressing them to dead CDN links.
    Downloads run in a small thread pool: they are independent, and 12 serial
    fetches against a hanging CDN would otherwise cost minutes."""
    fetch = fetch or _fetch_image
    out = copy.deepcopy(payload)
    day_dir = (thumbs_dir or _default_thumbs_dir()) / report_date
    cached, missed, notes = 0, 0, []

    jobs = [(obj, key) for obj, key in _thumb_jobs(out)
            if not obj[key].startswith("/api/trends/thumb/")]  # already rewritten

    def _existing(url: str) -> Optional[str]:
        h = hashlib.sha256(url.encode("utf-8")).hexdigest()[:16]
        for ext in sorted(_ALLOWED_EXTS):
            if (day_dir / f"{h}.{ext}").is_file():
                return f"{h}.{ext}"
        return None

    to_fetch: list[tuple[dict, str, str]] = []
    for obj, key in jobs:
        name = _existing(obj[key])
        if name:
            obj[key] = f"/api/trends/thumb/{report_date}/{name}"
            cached += 1
        else:
            to_fetch.append((obj, key, obj[key]))

    if to_fetch:
        from concurrent.futures import ThreadPoolExecutor  # noqa: PLC0415

        with ThreadPoolExecutor(max_workers=min(6, len(to_fetch))) as pool:
            results = list(pool.map(lambda j: fetch(j[2]), to_fetch))
        for (obj, key, url), got in zip(to_fetch, results):
            ext = _ext_for(url, got[1]) if got else None
            if not got or not ext:
                missed += 1
                notes.append(f"thumb miss ({'no-ext' if got else 'fetch-failed'}): {url[:120]}")
                continue
            name = f"{hashlib.sha256(url.encode('utf-8')).hexdigest()[:16]}.{ext}"
            day_dir.mkdir(parents=True, exist_ok=True)
            tmp = day_dir / f".tmp_{name}"
            tmp.write_bytes(got[0])
            os.replace(tmp, day_dir / name)
            obj[key] = f"/api/trends/thumb/{report_date}/{name}"
            cached += 1
    return out, cached, missed, notes


# --------------------------------------------------------------------------- #
# Adapter: mirror payload -> contract-v1 trends
# --------------------------------------------------------------------------- #
_POSSESSIVE_RE = re.compile(r"[’']s\b", re.IGNORECASE)
# \w with UNICODE keeps letters/digits in ANY script (CJK, Cyrillic, Arabic…) —
# a fully non-Latin trend name must still yield a stable non-empty id, not
# silently vanish from the chain. Underscore is folded into the separator.
_KEBAB_RE = re.compile(r"[^\w]+|_+", re.UNICODE)


def kebab(text: str) -> str:
    """Deterministic id derivation: possessives stripped, lowercased,
    non-word characters collapsed to single hyphens (unicode-preserving).
    '#kaicenat' -> 'kaicenat'; "Kai Cenat's Streamer University 2026" ->
    'kai-cenat-streamer-university-2026'; '#日本代表' -> '日本代表'."""
    t = _POSSESSIVE_RE.sub("", (text or "").strip().lower())
    return _KEBAB_RE.sub("-", t).strip("-")


def _hashtag_momentum(h: dict) -> Optional[str]:
    d = (h.get("direction") or "").strip().lower() if isinstance(h.get("direction"), str) else ""
    if d == "up":
        m = h.get("momentum")
        if isinstance(m, (int, float)) and not isinstance(m, bool) and m >= _SPIKING_MOMENTUM_FLOOR:
            return "spiking"
        return "building"
    if d == "down":
        return "fading"
    if d == "stable":
        return "sustained"
    return None  # unknown direction -> assert nothing


def _stronger(a: Optional[str], b: Optional[str]) -> Optional[str]:
    """The higher-ranked momentum; None loses to any asserted value."""
    if a is None:
        return b
    if b is None:
        return a
    return a if MOMENTUM_RANK.get(a, -1) >= MOMENTUM_RANK.get(b, -1) else b


def _clean_links(*urls) -> list[str]:
    out: list[str] = []
    for u in urls:
        if isinstance(u, str) and u.strip() and u.strip() not in out:
            out.append(u.strip())
    return out


def _tokens(trend_id: str) -> frozenset[str]:
    return frozenset(t for t in trend_id.split("-") if t)


def derive_trends(payload: dict) -> tuple[list[dict], list[str]]:
    """Contract trend items from the three stable-identity mirror sections
    (tiktok_hashtags, x_trends, big_one.pillars), deduped by id within the day
    (links unioned, strongest momentum wins, first non-empty why_now kept).
    Returns (trends, notes) — notes carry every judgment made (merges, the
    breaking-without-counterpart log), so the derivation is auditable."""
    notes: list[str] = []
    by_id: dict[str, dict] = {}

    def _keywords_of(source_obj: dict) -> Optional[list]:
        kw = source_obj.get("keywords")
        return kw if isinstance(kw, list) and all(isinstance(k, str) for k in kw) else None

    def _emit(tid: str, name: str, platforms: list[str], momentum: Optional[str],
              why_now, links: list[str], source_obj: dict) -> None:
        if not (isinstance(name, str) and name.strip()):
            return
        if not tid:
            # kebab() preserves unicode letters, so this is emoji/punctuation-only —
            # nothing stable to key on. Dropped VISIBLY, never silently.
            notes.append(f"trend name {name.strip()!r} yields no usable id — dropped")
            return
        why = why_now if isinstance(why_now, str) and why_now.strip() else None
        if tid in by_id:
            t = by_id[tid]
            for p in platforms:
                if p not in t["platforms"]:
                    t["platforms"].append(p)
            t["evidence_links"] = _clean_links(*(t["evidence_links"] + links))
            merged = _stronger(t.get("momentum"), momentum)
            if merged is not None:
                t["momentum"] = merged
            if not t.get("why_now") and why:
                t["why_now"] = why
            if not t.get("keywords") and _keywords_of(source_obj):
                t["keywords"] = _keywords_of(source_obj)  # merge keeps the additive field too
            notes.append(f"merged duplicate id {tid!r} across sections")
            return
        t = {"id": tid, "trend_name": name.strip(), "platforms": list(platforms),
             "evidence_links": links}
        if momentum is not None:
            t["momentum"] = momentum
        if why:
            t["why_now"] = why
        if _keywords_of(source_obj):
            t["keywords"] = _keywords_of(source_obj)  # additive from 2026-07-16 — rides into items.raw
        by_id[tid] = t

    # tiktok_hashtags — the day-over-day direction signal lives here.
    derived_tag_momentum: dict[str, Optional[str]] = {}
    for h in payload.get("tiktok_hashtags") or []:
        if not isinstance(h, dict):
            continue
        tag = h.get("hashtag")
        if not isinstance(tag, str) or not tag.strip():
            continue
        mom = _hashtag_momentum(h)
        derived_tag_momentum[tag.strip().lstrip("#").lower()] = mom
        _emit(kebab(tag), tag.strip(), ["tiktok"], mom, h.get("note"),
              _clean_links(h.get("url")), h)

    # x_trends — momentum asserted only for breaking.
    x_names: list[str] = []
    for x in payload.get("x_trends") or []:
        if not isinstance(x, dict):
            continue
        name = x.get("name")
        if not isinstance(name, str) or not name.strip():
            continue
        x_names.append(name)
        cat = (x.get("category") or "").strip().lower() if isinstance(x.get("category"), str) else ""
        _emit(kebab(name), name.strip(), ["x"],
              "spiking" if cat == "breaking" else None, x.get("note"),
              _clean_links(x.get("url"), x.get("secondary_url"), x.get("source_url")), x)

    # big_one.pillars — inherit the strongest derived momentum of their
    # evidence hashtags (a pillar has no direction field of its own).
    big = payload.get("big_one") or {}
    for p in (big.get("pillars") if isinstance(big, dict) else None) or []:
        if not isinstance(p, dict):
            continue
        label = p.get("label")
        if not isinstance(label, str) or not label.strip():
            continue
        evidence = [e for e in (p.get("evidence") or []) if isinstance(e, dict)]
        mom: Optional[str] = None
        for e in evidence:
            en = e.get("name")
            if isinstance(en, str):
                mom = _stronger(mom, derived_tag_momentum.get(en.strip().lstrip("#").lower()))
        platform = p.get("platform") if isinstance(p.get("platform"), str) and p.get("platform").strip() else None
        _emit(kebab(label), label.strip(), [platform] if platform else [], mom,
              p.get("read"), _clean_links(*(e.get("url") for e in evidence)), p)

    # Shape-drift visibility: a NON-EMPTY section that derives zero items means
    # the upstream emitter changed field names without bumping schema_version
    # (it happened on the real 2026-07-15 file: x_trends lost `name`). We never
    # guess-map — but the receipt must say so, or the drift only shows as "—"s.
    # One row per EMITTING section above — extend both together.
    drift_sections = (
        ("tiktok_hashtags", "hashtag", [r for r in (payload.get("tiktok_hashtags") or [])
                                        if isinstance(r, dict)]),
        ("x_trends", "name", [r for r in (payload.get("x_trends") or [])
                              if isinstance(r, dict)]),
        ("big_one.pillars", "label", [r for r in ((big.get("pillars") if isinstance(big, dict) else None) or [])
                                      if isinstance(r, dict)]),
    )
    for sec, required, rows in drift_sections:
        derivable = [r for r in rows if isinstance(r.get(required), str) and r.get(required).strip()]
        if rows and not derivable:
            notes.append(f"{sec}: {len(rows)} row(s), 0 derivable (no {required!r} field) — "
                         "upstream shape drift? schema_version was not bumped; not guessing")

    # big_one.breaking — NOT emitted (duplicates an x_trends breaking row by
    # design). Log any breaking item with no token-overlapping counterpart so
    # we see it the day that assumption stops holding.
    for b in (big.get("breaking") if isinstance(big, dict) else None) or []:
        if not isinstance(b, dict):
            continue
        label = b.get("label")
        if not isinstance(label, str) or not label.strip():
            continue
        btoks = {t for t in _tokens(kebab(label)) if len(t) >= 3}
        if not any(btoks & {t for t in _tokens(kebab(n)) if len(t) >= 3} for n in x_names):
            notes.append(f"breaking item {label!r} has no x_trends counterpart — "
                         "mirror-only this day (not emitted as a trend item)")

    return list(by_id.values()), notes


def adopt_ids(conn, report_date: str, trends: list[dict]) -> list[str]:
    """Mutates trends in place: a candidate id becomes an EXISTING
    trend_report_items id (last ADOPT_LOOKBACK_DAYS, strictly before this
    report_date) when exactly one existing id is an unambiguous
    token-subset/superset of it — keeping day-over-day continuity across the
    manual->mirror handoff. Any ambiguity (multiple matches, or two candidates
    wanting the same existing id, or a collision with another candidate's id)
    keeps the mechanical id. Returns the adoption log lines."""
    try:
        rows = conn.execute(
            """SELECT DISTINCT trend_id FROM trend_report_items
               WHERE kind = 'trend' AND report_date < ?
                 AND report_date >= date(?, ?)""",
            (report_date, report_date, f"-{ADOPT_LOOKBACK_DAYS} day")).fetchall()
    except Exception:  # noqa: BLE001 — table absent on a fresh DB
        return []
    existing = [r[0] for r in rows]
    if not existing:
        return []
    ex_tokens = {e: _tokens(e) for e in existing}
    current_ids = {t["id"] for t in trends}

    proposals: dict[str, list[dict]] = {}
    for t in trends:
        if t["id"] in ex_tokens:
            continue  # the candidate IS its own continuity — never rewrite it
        ct = _tokens(t["id"])
        matches = [e for e, et in ex_tokens.items()
                   if e != t["id"] and (ct <= et or et <= ct)]
        if len(matches) == 1:
            proposals.setdefault(matches[0], []).append(t)

    log: list[str] = []
    for existing_id, cands in proposals.items():
        if len(cands) != 1:
            log.append(f"id adoption ambiguous: {[c['id'] for c in cands]} all match "
                       f"{existing_id!r} — keeping mechanical ids")
            continue
        t = cands[0]
        if existing_id in current_ids:
            log.append(f"id adoption skipped: {t['id']!r} -> {existing_id!r} would "
                       "collide with another item this day")
            continue
        log.append(f"id adopted for continuity: {t['id']!r} -> {existing_id!r}")
        current_ids.discard(t["id"])
        current_ids.add(existing_id)
        t["id"] = existing_id
    return log


def derive_contract(payload: dict, conn=None) -> tuple[dict, list[str]]:
    """The contract-v1 payload the adapter lands through the manual front door.
    Extra top-level provenance keys are fine — the contract validator checks
    what it knows and items keep unknown fields in raw."""
    trends, notes = derive_trends(payload)
    if conn is not None:
        notes.extend(adopt_ids(conn, payload["report_date"], trends))
    contract = {
        "schema_version": 1,
        "report_date": payload["report_date"],
        "quiet_day": bool(payload.get("quiet_day")),
        "unmatched_trends": trends,
        "briefs": [],
        "adapter": {"source": "report-mirror", "derived_at_utc":
                    datetime.now(timezone.utc).isoformat()},
    }
    return contract, notes


def manual_file_for(report_date: str, drop_dir: Optional[Path] = None) -> Path:
    drop = drop_dir if drop_dir is not None else trend_report._default_drop_dir()
    return drop / f"{MANUAL_PREFIX}{report_date}.json"


def write_adapter_file(contract: dict, drop_dir: Optional[Path] = None) -> tuple[str, Optional[Path]]:
    """Land the derived contract payload in the drop dir as
    auto_trend_report_<date>.json (atomic), UNLESS a manual contract file
    exists for that date — the manual drop wins (belt; the structural rule
    lives in trend_report.iter_payloads' sort key). Returns (outcome, path).

    ALWAYS writes the LATEST derivation, including an EMPTY one: a same-day
    correction that derives zero trends must supersede the earlier auto file,
    or the sweep would keep re-landing a derivation the mirror has disowned.
    Staging uses the drop dir's established .staging_* DIRECTORY pattern so
    the shared janitor (_xcsv_sweep_stale_staging) reclaims anything a killed
    process leaves behind."""
    rd = contract["report_date"]
    drop = drop_dir if drop_dir is not None else trend_report._default_drop_dir()
    if manual_file_for(rd, drop).exists():
        return "skipped_manual_present", None
    errs = trend_report.validate_payload(contract)
    if errs:  # never land a payload the contract ingest would refuse
        raise ValueError(f"adapter derived an invalid contract payload: {errs}")
    drop.mkdir(parents=True, exist_ok=True)
    name = f"{ADAPTER_PREFIX}{rd}.json"
    staging = Path(tempfile.mkdtemp(prefix=".staging_", dir=drop))
    try:
        (staging / name).write_text(json.dumps(contract, ensure_ascii=False, indent=1),
                                    encoding="utf-8")
        os.replace(staging / name, drop / name)  # same-device atomic on the volume
    finally:
        import shutil  # noqa: PLC0415

        shutil.rmtree(staging, ignore_errors=True)
    return "written", drop / name


# --------------------------------------------------------------------------- #
# Ingest
# --------------------------------------------------------------------------- #
def _is_current(conn, report_date: str, source_modified_time: Optional[str],
                payload_hash: str) -> bool:
    """No-op ONLY when source_modified_time AND payload_hash are both
    unchanged — a modified same-day file re-ingests (it's a correction)."""
    try:
        row = conn.execute(
            "SELECT source_modified_time, payload_hash FROM trend_report_mirror "
            "WHERE report_date = ?", (report_date,)).fetchone()
    except Exception:  # noqa: BLE001 — table absent pre-migration
        return False
    return (row is not None and row["payload_hash"] == payload_hash
            and row["source_modified_time"] == source_modified_time)


def ingest_bytes(body: bytes, source_file: str, conn,
                 source_file_id: Optional[str] = None,
                 source_modified_time: Optional[str] = None,
                 thumbs_dir: Optional[Path] = None,
                 drop_dir: Optional[Path] = None,
                 fetch: Optional[Callable] = None,
                 dry_run: bool = False) -> dict:
    """Validate -> thumb-cache -> upsert -> adapt ONE mirror payload. Returns
    an honest receipt dict; never raises for payload problems. Does NOT run
    the contract sweep — callers run it once after a batch (see run_paths)."""
    try:
        obj = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        return {"ok": False, "source_file": source_file,
                "errors": [f"not valid UTF-8 JSON ({type(exc).__name__})"]}
    nv = newer_version(obj)
    errs = validate_mirror(obj)
    if errs:
        return {"ok": False, "source_file": source_file, "errors": errs,
                **({"refused_version": nv} if nv else {})}

    rd = obj["report_date"]
    payload_hash = hashlib.sha256(body).hexdigest()
    if source_modified_time is None:
        source_modified_time = ""  # explicit unknown — never None-vs-absent games
    if _is_current(conn, rd, source_modified_time, payload_hash):
        return {"ok": True, "report_date": rd, "skipped": "already-current",
                "source_file": source_file}

    if dry_run:
        trends, notes = derive_trends(obj)
        return {"ok": True, "report_date": rd, "dry_run": True,
                "would_adapt_trends": len(trends), "notes": notes,
                "thumb_jobs": len(_thumb_jobs(obj)), "source_file": source_file}

    rewritten, cached, missed, notes = cache_thumbs(obj, rd, thumbs_dir=thumbs_dir,
                                                    fetch=fetch)

    # The adapter must never take the mirror ingest down with it: a derivation
    # failure is an honest receipt line, and the mirror row still lands so
    # /trends keeps rendering the day.
    adapted = 0
    try:
        contract, ad_notes = derive_contract(rewritten, conn=conn)
        notes = notes + ad_notes
        outcome, _path = write_adapter_file(contract, drop_dir=drop_dir)
        adapted = len(contract["unmatched_trends"])
        if outcome == "written" and adapted == 0 and not contract["quiet_day"]:
            notes.append("adapter derivation is EMPTY on a non-quiet day — "
                         "superseding any earlier auto file (see drift notes above)")
    except Exception as exc:  # noqa: BLE001 — contract violation of 'never raises'
        outcome = "error"
        notes.append(f"adapter failed ({type(exc).__name__}: {exc}) — mirror stored; "
                     "the brief-items chain was NOT fed for this day")

    now = datetime.now(timezone.utc).isoformat()
    conn.execute(
        """INSERT INTO trend_report_mirror (report_date, schema_version, payload,
             quiet_day, source_file, source_file_id, source_modified_time, payload_hash,
             thumbs_cached, thumbs_missed, adapter_outcome, ingested_at)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?)
           ON CONFLICT(report_date) DO UPDATE SET
             schema_version = excluded.schema_version,
             payload = excluded.payload,
             quiet_day = excluded.quiet_day,
             source_file = excluded.source_file,
             source_file_id = excluded.source_file_id,
             source_modified_time = excluded.source_modified_time,
             payload_hash = excluded.payload_hash,
             thumbs_cached = excluded.thumbs_cached,
             thumbs_missed = excluded.thumbs_missed,
             adapter_outcome = excluded.adapter_outcome,
             ingested_at = excluded.ingested_at""",
        (rd, obj["schema_version"], json.dumps(rewritten, ensure_ascii=False),
         1 if obj.get("quiet_day") else 0,
         source_file, source_file_id, source_modified_time, payload_hash,
         cached, missed, outcome, now))
    conn.commit()
    return {"ok": True, "report_date": rd, "thumbs_cached": cached,
            "thumbs_missed": missed, "adapter_outcome": outcome,
            "adapted_trends": adapted,
            "notes": notes, "source_file": source_file}


def run_paths(paths: Iterable[Path], dry_run: bool = False,
              thumbs_dir: Optional[Path] = None, drop_dir: Optional[Path] = None,
              fetch: Optional[Callable] = None, run_sweep: bool = True,
              source_meta: Optional[dict] = None) -> tuple[int, list[dict]]:
    """Ingest the given mirror files (sorted by name = chronological), running
    the contract sweep AFTER EACH adapter write, scoped to that file's date.
    Per-file (not end-of-batch) so a multi-day backfill lands day N's items in
    trend_report_items BEFORE day N+1's id-adoption lookback runs — otherwise
    continuity between backfilled days could never be adopted. Scoped via
    only_dates so landing one day never rewrites every historical day's rows.
    Returns (rc, receipts); rc is non-zero only on an unexpected DB error —
    an invalid or vanished file is an honest receipt, never a crash.
    source_meta ({file_name: {source_file_id, source_modified_time}}) carries
    UPSTREAM provenance (the Drive listing) — without it a local file's mtime
    stands in, which is fine for hand backfills but would defeat the daily
    pull's pre-download idempotency (a fresh download = a fresh mtime)."""
    db.init_db()
    conn = db.get_connection()
    receipts: list[dict] = []
    rc = 0
    try:
        for p in sorted(Path(p) for p in paths):
            try:
                body = p.read_bytes()
                mtime = datetime.fromtimestamp(p.stat().st_mtime, tz=timezone.utc).isoformat()
            except OSError as exc:
                receipts.append({"ok": False, "source_file": p.name,
                                 "errors": [f"unreadable ({exc})"]})
                continue
            meta = (source_meta or {}).get(p.name) or {}
            r = ingest_bytes(body, p.name, conn,
                             source_file_id=meta.get("source_file_id"),
                             source_modified_time=meta.get("source_modified_time") or mtime,
                             thumbs_dir=thumbs_dir, drop_dir=drop_dir,
                             fetch=fetch, dry_run=dry_run)
            receipts.append(r)
            if run_sweep and not dry_run and r.get("adapter_outcome") == "written":
                sweep_rc = trend_report.run(drop_dir=drop_dir,
                                            only_dates={r["report_date"]})
                if sweep_rc != 0:
                    rc = sweep_rc
                    r["notes"] = r.get("notes", []) + [
                        "contract sweep failed for this date — adapter file landed; "
                        "the next sync's sweep will retry it"]
    finally:
        conn.close()

    for r in receipts:
        tag = "OK" if r.get("ok") else "REFUSED"
        detail = (r.get("skipped") or r.get("adapter_outcome")
                  or "; ".join(r.get("errors", []))[:200] or "dry-run")
        print(f"[trend_mirror] {tag} {r.get('source_file')}: {detail}", file=sys.stderr)
        for n in r.get("notes", []):
            print(f"[trend_mirror]   note: {n}", file=sys.stderr)
    return rc, receipts


def sweep_dir(mirror_dir: Optional[Path] = None, **kw) -> tuple[int, list[dict]]:
    """Ingest every report-YYYY-MM-DD.json in the mirror dir (the Slice B pull
    job's post-download entry point, and the backfill for a populated dir)."""
    d = Path(mirror_dir) if mirror_dir else _default_mirror_dir()
    if not d.is_dir():
        print(f"[trend_mirror] mirror dir {d} absent — nothing to ingest "
              "(not an error).", file=sys.stderr)
        return 0, []
    files = [p for p in sorted(d.glob("report-*.json")) if _MIRROR_FILE_RE.match(p.name)]
    if not files:
        print(f"[trend_mirror] no report-*.json in {d} — nothing to ingest.", file=sys.stderr)
        return 0, []
    return run_paths(files, **kw)


def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(
        description="Ingest report-mirror JSON into trend_report_mirror (+ thumb cache "
                    "+ the brief-items adapter). Read-only against external systems.")
    ap.add_argument("--backfill", nargs="+", metavar="PATH",
                    help="Ingest these mirror JSON files (any local paths).")
    ap.add_argument("--sweep", action="store_true",
                    help=f"Ingest every report-*.json in the mirror dir "
                         f"(default: {_default_mirror_dir()}).")
    ap.add_argument("--dir", dest="mirror_dir", default=None,
                    help="Mirror dir for --sweep (default above).")
    ap.add_argument("--dry-run", action="store_true",
                    help="Parse + summarize + show adapter derivation; write nothing.")
    args = ap.parse_args(argv)
    if not args.backfill and not args.sweep:
        ap.error("pick one: --backfill PATH... or --sweep")
    if args.backfill:
        rc, _ = run_paths([Path(p) for p in args.backfill], dry_run=args.dry_run)
    else:
        rc, _ = sweep_dir(Path(args.mirror_dir) if args.mirror_dir else None,
                          dry_run=args.dry_run)
    return rc


if __name__ == "__main__":
    raise SystemExit(main())

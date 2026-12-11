"""THE transcript-index store: shard discovery, metadata, and the FTS5 build.

One place for the shard/date/build mechanics that matcher/trend_corpus/corpus_index.py
(the matcher's synchronous path) and web/archive_moments.py (the request path's
background thread) had drifted into keeping as near-identical copies. Both build the
SAME cache; they still own their own wrappers — only the shared mechanics live here.

SHARDS (append-only). The committed index is a base pair plus dated shards:

    data/title_index/
      videos.jsonl.gz  passages.jsonl.gz                    <- base, 2026-06-16, IMMUTABLE
      videos-20260716.jsonl.gz  passages-20260716.jsonl.gz  <- appended by one refresh
      index_meta.json

Shards are keyed by REFRESH DATE, not by quarter: a quarter shard would have to be
rewritten by the next refresh inside that same quarter, which is exactly what
append-only forbids. See scripts/fetch_transcripts.py.

Old shards are NEVER rewritten: match receipts persist (vid, t, text) and deep-link to
{watch_url}&t={t}s, so re-segmenting settled material would silently invalidate history.
A refresh only ever adds a new shard. The base pair is loaded FIRST and a video's first
shard wins, so a video re-declared by a later shard cannot double its passages.

FINGERPRINT, not a version int. The old gate compared index_meta.json's index_version to
the DB's; appending a shard without hand-bumping that int left the built DB stale FOREVER
(new material silently invisible in production — the DB is on the volume and survives
redeploys). The gate is now a content fingerprint over (shard name, byte size) + version,
so any added, removed, or SIZE-CHANGING shard edit forces the rebuild. Not literally
"any edit": a same-size in-place rewrite (one character swapped) would slip through. That
is an accepted tradeoff, not an oversight — shards are append-only and the writer refuses
to touch an existing one, so an in-place same-size edit means someone bypassed the tool.
A full rebuild of the whole corpus measures ~2s, so there is no reason to be clever here.

DATES are normalized to one canonical form on the way in — see normalize_upload_date.
"""
from __future__ import annotations

import gzip
import hashlib
import json
import os
import re
import sqlite3
import threading
import time
from pathlib import Path
from typing import Dict, List, Optional, Tuple

ROOT = Path(__file__).resolve().parent.parent.parent

# Fallback only — the real value lives in index_meta.json (coverage_through). Used when
# the meta file is missing/unreadable so a dev checkout without the gz still imports.
_COVERAGE_FALLBACK = "2026-03-31"

_BASE = ""  # the un-suffixed base shard's key


# --------------------------------------------------------------------------- #
# Dates
# --------------------------------------------------------------------------- #
_ISO_FULL = re.compile(r"^(\d{4})-(\d{2})-(\d{2})")
_ISO_TRUNC = re.compile(r"^(\d{4})-(\d{2})-?$")
_COMPACT = re.compile(r"^(\d{8})$")
_YYYYMM = re.compile(r"^(\d{6})$")


def normalize_upload_date(raw: Optional[str]) -> str:
    """Canonical YYYYMMDD, or '' when unknown.

    The corpus carries TWO formats: 8,695 videos as compact YYYYMMDD and 1,067 as ISO
    that scripts/build_title_index.py truncated with a naive [:8] — '2026-03-15' became
    '2026-03-', losing the day. Lexicographic sort then put every truncated video BELOW
    every compact one of the SAME year ('-' 0x2D < '0' 0x30), so a March video sorted
    beneath a January one wherever upload_date is ordered as a string.

    Day-less input maps to day '00' — a deliberate sentinel, not a fabricated date. It
    sorts correctly at month grain (20260300 > 20260228, < 20260301) and can never be
    mistaken for a real day. The day itself is NOT recoverable from the committed gz
    (it was destroyed at build time); it survives in the raw corpus JSON, so a future
    full rebuild with the [:8] fixed would restore it. Nothing displays the day today —
    every consumer renders the year only.
    """
    s = (raw or "").strip()
    if not s or s.upper() == "N/A":
        return ""
    m = _COMPACT.match(s)
    if m:
        return m.group(1)
    m = _ISO_FULL.match(s)
    if m:
        return f"{m.group(1)}{m.group(2)}{m.group(3)}"
    m = _ISO_TRUNC.match(s)
    if m:
        return f"{m.group(1)}{m.group(2)}00"   # day unknown
    m = _YYYYMM.match(s)
    if m:
        return f"{m.group(1)}00"
    return ""


def date_sort_key(upload_date: Optional[str]) -> str:
    """Sort key for a possibly-unnormalized date. '' sorts last under reverse=True."""
    return normalize_upload_date(upload_date)


# --------------------------------------------------------------------------- #
# Layout
# --------------------------------------------------------------------------- #
def index_dir() -> Path:
    return Path(os.environ.get("TITLE_INDEX_DIR") or (ROOT / "data" / "title_index"))


def shard_keys(d: Optional[Path] = None) -> List[str]:
    """Shard keys in LOAD ORDER: the base pair first, then dated shards by name.

    Order is explicit rather than glob-sorted because a plain sort is wrong here:
    'passages-20260716.jsonl.gz' < 'passages.jsonl.gz' ('-' < '.'), which would load a
    refresh shard BEFORE the base and hand it ownership of any re-declared video.

    Keys come from the UNION of videos-* and passages-*, never from videos-* alone. A
    half-committed shard (a partial `git add` — the shard is committed by hand) would
    otherwise be undiscoverable AND invisible to the fingerprint, which is derived from
    the discovered set: the loader would skip it, the gate would see no change, and the
    material would be missing from production with nothing to notice. Discovering it
    means the fingerprint moves and shard_health() can name what's wrong.
    """
    d = d or index_dir()
    keys: List[str] = []
    if (d / "videos.jsonl.gz").is_file() or (d / "passages.jsonl.gz").is_file():
        keys.append(_BASE)
    suffixed = set()
    for prefix in ("videos-", "passages-"):
        for p in d.glob(f"{prefix}*.jsonl.gz"):
            key = p.name[len(prefix):-len(".jsonl.gz")]
            if key:      # 'videos-.jsonl.gz' yields '' — the BASE key. Loading it as a
                suffixed.add(key)   # second shard would list the base twice and double
    keys.extend(sorted(suffixed))   # its passages, since ownership keys on the shard key.
    return keys


def shard_health(d: Optional[Path] = None) -> List[str]:
    """Complaints about the shard set — [] when healthy.

    A shard is a PAIR. Half of one means someone committed one file and not the other;
    loading it silently would drop videos (no videos row -> passages orphaned) or list
    videos with no passages.

    Also cross-checks index_meta.json against the disk: a meta entry naming a shard
    (or a sidecar file) that is not on disk means a partial commit. The fingerprint
    cannot catch this direction — it hashes only the DISCOVERED shard files, so a
    committed meta whose shard never landed leaves the fingerprint unchanged, the
    rebuild gate closed, and production stamping a coverage_through it does not serve.
    """
    d = d or index_dir()
    out = []
    discovered = shard_keys(d)
    for key in discovered:
        vf, pf = shard_files(key, d)
        label = key or "(base)"
        if not vf.is_file():
            out.append(f"shard {label}: {pf.name} exists but {vf.name} is missing")
        if not pf.is_file():
            out.append(f"shard {label}: {vf.name} exists but {pf.name} is missing")
    meta_shards = read_meta(d).get("shards")
    for key, entry in (meta_shards or {}).items():
        label = key or "(base)"
        if key not in discovered:
            out.append(f"shard {label}: claimed by index_meta.json but no shard files "
                       f"on disk — partial commit? (meta and shard commit TOGETHER)")
            continue
        if not isinstance(entry, dict):
            continue
        for ref_key in ("channel_sidecar", "skip_log"):
            name = entry.get(ref_key)
            if name and not (d / str(name)).is_file():
                out.append(f"shard {label}: meta names {ref_key} '{name}' but the "
                           f"file is missing")
    return out


def shard_files(key: str, d: Optional[Path] = None) -> Tuple[Path, Path]:
    """(videos_path, passages_path) for a shard key."""
    d = d or index_dir()
    suffix = f"-{key}" if key else ""
    return d / f"videos{suffix}.jsonl.gz", d / f"passages{suffix}.jsonl.gz"


def all_shard_paths(d: Optional[Path] = None) -> List[Path]:
    out: List[Path] = []
    for k in shard_keys(d):
        vf, pf = shard_files(k, d)
        out.extend(p for p in (vf, pf) if p.is_file())
    return out


# --------------------------------------------------------------------------- #
# Metadata
# --------------------------------------------------------------------------- #
_meta_cache: Dict[str, dict] = {}


def read_meta(d: Optional[Path] = None) -> dict:
    """index_meta.json, cached per directory.

    Cached for the process lifetime: the gz is baked into the image and only changes on
    a redeploy, which is a new process. Tests and the refresh script call reset_cache().
    """
    d = d or index_dir()
    k = str(d)
    # Clear-safe: reset_cache() now runs periodically in the LIVE web process (the
    # sweep scheduler's is_due tick), so a concurrent clear() must never turn the
    # membership-test-then-index pattern into a KeyError on a request path. One
    # local lookup, one local fill, return the local.
    m = _meta_cache.get(k)
    if m is None:
        try:
            m = json.loads((d / "index_meta.json").read_text())
        except Exception:  # noqa: BLE001
            m = {}
        _meta_cache[k] = m
    return m


def reset_cache() -> None:
    _meta_cache.clear()


def coverage_through(d: Optional[Path] = None) -> str:
    """THE coverage line stamped on every receipt — the date the index was crawled
    THROUGH, single-sourced from index_meta.json.

    Deliberately the crawl date, not max(upload_date): a handful of videos carry the
    crawl date as their own upload_date (livestream-ish records the crawler couldn't
    date), so deriving it from the data would launder those into a content claim.
    """
    v = read_meta(d).get("coverage_through")
    return v if isinstance(v, str) and v else _COVERAGE_FALLBACK


def coverage_year(d: Optional[Path] = None) -> int:
    try:
        return int(coverage_through(d)[:4])
    except (ValueError, TypeError):
        return int(_COVERAGE_FALLBACK[:4])


ARCHIVAL_WINDOW_DAYS = 365


def archival_cutoff(d: Optional[Path] = None) -> str:
    """THE archival boundary (decided 2026-07-17): compact YYYYMMDD exactly
    ARCHIVAL_WINDOW_DAYS before coverage_through. Evidence older than this is
    labelled archival; the label FREEZES at match time (receipts say what the
    index knew when the claim was made — same philosophy as the coverage stamp;
    the weekly re-cascade refreshes current rows anyway).

    Replaces the calendar-year step rule, whose Jan-1 cliff flipped the entire
    prior year to archival overnight (measured on the 2026-07-17 index: the
    step rule would jump 82.9% -> 100% archival at new year; the rolling rule
    moves 79.9% -> 83.0%). Single-sourced HERE for both labelling surfaces
    (matcher evidence and the archive lane) — two rules would let one screen
    call current what the other calls archival.
    """
    from datetime import datetime, timedelta  # noqa: PLC0415
    try:
        cov = datetime.strptime(coverage_through(d), "%Y-%m-%d")
    except (ValueError, TypeError):
        cov = datetime.strptime(_COVERAGE_FALLBACK, "%Y-%m-%d")
    return (cov - timedelta(days=ARCHIVAL_WINDOW_DAYS)).strftime("%Y%m%d")


def index_version(d: Optional[Path] = None) -> int:
    try:
        return int(read_meta(d).get("index_version") or 0)
    except (ValueError, TypeError):
        return 0


def fingerprint(d: Optional[Path] = None) -> str:
    """Content fingerprint over the shard set — the rebuild gate.

    (name, byte size) per shard + index_version. Any appended/edited/removed shard moves
    it, so appended material can never be silently invisible. Size (not mtime) because a
    git checkout rewrites mtimes; not a full content hash because size+name already
    changes on every real edit and this runs on every readiness check.
    """
    d = d or index_dir()
    h = hashlib.sha256()
    h.update(f"v={index_version(d)};".encode())
    for p in sorted(all_shard_paths(d)):
        h.update(f"{p.name}:{p.stat().st_size};".encode())
    return h.hexdigest()[:32]


# --------------------------------------------------------------------------- #
# Build
# --------------------------------------------------------------------------- #
_TEMP_MAX_AGE_S = 3600


def _sweep_stale_temps(dst: Path) -> None:
    """Drop abandoned .building.<pid>.<tid>.db siblings older than an hour.

    A hard-killed builder leaves its temp behind, and nothing recycles the Railway
    volume (unlike /tmp), so they would accumulate at ~132MB each. Age-gated so a
    CONCURRENT builder's live file is never touched. Best-effort: a sweep failure must
    not fail the build.
    """
    try:
        now = time.time()
        for p in dst.parent.glob(f"{dst.stem}.building.*.db"):
            try:
                if now - p.stat().st_mtime > _TEMP_MAX_AGE_S:
                    p.unlink()
            except OSError:
                pass
    except OSError:
        pass


_SCHEMA = """
PRAGMA journal_mode=OFF; PRAGMA synchronous=OFF;
CREATE TABLE meta (k TEXT PRIMARY KEY, v TEXT);
CREATE TABLE videos (vid TEXT PRIMARY KEY, title TEXT, upload_date TEXT);
CREATE TABLE passages (pid INTEGER PRIMARY KEY, vid TEXT, t INTEGER, text TEXT);
CREATE VIRTUAL TABLE passages_fts USING fts5(text, content='passages', content_rowid='pid');
"""


def build_fts(dst: Path, d: Optional[Path] = None) -> dict:
    """Build the FTS5 DB from every shard, atomically. Returns build stats.

    Dates are normalized on the way in, so the 1,067 legacy truncated-ISO rows land
    canonical in the DERIVED DB while the committed gz stays byte-untouched (append-only).
    """
    d = d or index_dir()
    keys = shard_keys(d)
    if not keys:
        raise FileNotFoundError(f"title index gz missing under {d}")
    problems = shard_health(d)
    if problems:
        # Fail loudly rather than build a quietly-incomplete index. Whatever is wrong,
        # a human committed half a shard and needs to know before this reaches a receipt.
        raise FileNotFoundError("incomplete shard set: " + "; ".join(problems))
    # Fingerprint the shard set NOW, before reading a byte. The weekly sweep can
    # land a shard in this dir while a build is in flight (the first writer that
    # appends without a fresh process); stamping a fingerprint recomputed AFTER the
    # read would mark that mid-build shard as built when it is not in the DB —
    # invisible material with a moved coverage stamp. Stamping the pre-read value
    # means a concurrent append leaves the new DB honestly STALE: fts_ready() sees
    # the mismatch and the next check rebuilds.
    fp_at_read = fingerprint(d)

    dst.parent.mkdir(parents=True, exist_ok=True)
    # Stage in the DESTINATION dir: on hosted that is the Railway volume, and a temp file
    # anywhere else (e.g. tempfile's /tmp default) makes the final rename cross-device —
    # EXDEV, the bug that already hit the CSV uploader in production.
    #
    # Staging path is UNIQUE PER BUILDER — pid AND thread id. This cache has several
    # builders that all resolve to /data/trend_corpus_index.db: the sync job's
    # trend_corpus step, web/archive_moments.py's background thread, and
    # scripts/trend_corpus_audit.py. A shared fixed ".building.db" let one unlink
    # another's LIVE staging file, and the loser raised "disk I/O error" / "attempt to
    # write a readonly database" — most likely right after a redeploy, which is exactly
    # when they all run. The thread id matters as much as the pid: two of those builders
    # live in the SAME process, so pid alone still collides. os.replace below decides the
    # winner atomically; dst was never at risk, only the builders.
    tmp = dst.with_suffix(f".building.{os.getpid()}.{threading.get_ident()}.db")
    if tmp.exists():
        tmp.unlink()
    _sweep_stale_temps(dst)

    stats = {"videos": 0, "passages": 0, "dupe_videos": 0, "orphan_passages": 0,
             "shards": keys}
    owner: Dict[str, str] = {}     # vid -> shard key that owns it (first wins)
    conn = sqlite3.connect(str(tmp))
    try:
        conn.executescript(_SCHEMA)
        for key in keys:
            vf, _ = shard_files(key, d)
            if not vf.is_file():
                continue
            rows = []
            with gzip.open(vf, "rt", encoding="utf-8") as f:
                for line in f:
                    vid, title, ud = json.loads(line)
                    if vid in owner:
                        stats["dupe_videos"] += 1
                        continue
                    owner[vid] = key
                    rows.append((vid, title, normalize_upload_date(ud)))
                    if len(rows) >= 5000:
                        conn.executemany("INSERT OR IGNORE INTO videos VALUES (?,?,?)", rows)
                        rows = []
            if rows:
                conn.executemany("INSERT OR IGNORE INTO videos VALUES (?,?,?)", rows)
        stats["videos"] = conn.execute("SELECT COUNT(*) FROM videos").fetchone()[0]

        pid = 0
        for key in keys:
            _, pf = shard_files(key, d)
            if not pf.is_file():
                continue
            batch = []
            with gzip.open(pf, "rt", encoding="utf-8") as f:
                for line in f:
                    vid, t, text = json.loads(line)
                    # Only the shard that OWNS the video contributes its passages; a
                    # video re-declared by a later shard would otherwise double its
                    # evidence rather than replace it.
                    if owner.get(vid) != key:
                        stats["orphan_passages"] += 1
                        continue
                    pid += 1
                    batch.append((pid, vid, t, text))
                    if len(batch) >= 5000:
                        conn.executemany("INSERT INTO passages VALUES (?,?,?,?)", batch)
                        batch = []
            if batch:
                conn.executemany("INSERT INTO passages VALUES (?,?,?,?)", batch)
        stats["passages"] = pid

        conn.execute("INSERT INTO passages_fts(passages_fts) VALUES('rebuild')")
        conn.executemany("INSERT INTO meta VALUES (?,?)", [
            ("index_version", str(index_version(d))),
            ("fingerprint", fp_at_read),   # pre-read, deliberately — see above
            ("coverage_through", coverage_through(d)),
        ])
        conn.commit()
    finally:
        conn.close()
    os.replace(tmp, dst)  # atomic — a reader never sees a half-built DB
    return stats


def fts_ready(dst: Path, d: Optional[Path] = None) -> bool:
    """True when dst was built from exactly the shard set now on disk."""
    if not dst.is_file():
        return False
    try:
        conn = sqlite3.connect(f"file:{dst}?mode=ro", uri=True)
        row = conn.execute("SELECT v FROM meta WHERE k='fingerprint'").fetchone()
        conn.close()
        return bool(row) and row[0] == fingerprint(d)
    except Exception:  # noqa: BLE001
        return False

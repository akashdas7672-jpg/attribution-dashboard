"""Access to Founder's corpus for the trend matcher — two evidence sources, one tokenizer.

  CHANNEL MATERIAL (transcript): the SHARDED index under data/title_index/
  (videos*.jsonl.gz = [vid, title, upload_date]; passages*.jsonl.gz = [vid, t, text]).
  Shard discovery, date normalization, the coverage line and the FTS5 build all live in
  index_store; this module is the matcher's synchronous front door onto it, and
  web/archive_moments.py builds the SAME cache from a background thread for the request
  path. Video TITLES are matched in memory (~10k is tiny); PASSAGES use FTS5 as a
  high-recall pre-filter, then we re-verify every candidate with the SAME token-aware
  contiguous match used everywhere else — FTS can only drop true hits by tokenizer
  drift, so AND-of-terms (recall) + Python verify (precision) is the safe pairing.

  PUBLISHED PACKAGING (captions): content.title hooks (our own posts' packaging, with
  ClickUp/Drive ticket lineage). Small enough (~47.5k) to tokenize once and scan in
  memory. Distinctly labeled from channel material in every receipt.

coverage_through is surfaced on every receipt; archival evidence is labelled by the
caller from upload_date, never hidden.
"""
from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import List, Optional, Sequence, Tuple

from matcher.trend_corpus import index_store
from matcher.trend_corpus.tokens import contains_phrase, tokenize

from db import db

ROOT = Path(__file__).resolve().parent.parent.parent

# coverage_through is single-sourced from data/title_index/index_meta.json — a refresh
# that appends a shard moves it there and every receipt follows. Call the function;
# the module-level name is kept only for callers that import it directly.
coverage_through = index_store.coverage_through

_FTS_FETCH_CAP = 4000   # passages fetched per anchor before Python verify (bounds pathological anchors)


@dataclass(frozen=True)
class VideoHit:
    vid: str
    title: str
    upload_date: str

    def watch_url(self, t: int = 0) -> str:
        return f"https://www.youtube.com/watch?v={self.vid}" + (f"&t={int(t)}s" if t else "")


@dataclass(frozen=True)
class PassageHit:
    vid: str
    t: int
    text: str
    title: str
    upload_date: str

    def watch_url(self) -> str:
        return f"https://www.youtube.com/watch?v={self.vid}&t={int(self.t)}s"


@dataclass(frozen=True)
class HookHit:
    content_id: str
    hook: str
    platform: Optional[str]
    clickup_task_id: Optional[str]
    clickup_url: Optional[str]
    source_drive_url: Optional[str]
    went_live_at: Optional[str]
    date_done: Optional[str]

    @property
    def has_ticket(self) -> bool:
        return bool(self.clickup_task_id)


def _default_cache_path() -> Path:
    return db.volume_path("TREND_CORPUS_INDEX_DB", "trend_corpus_index.db",
                          ROOT / "var" / "trend_corpus_index.db")


class CorpusIndex:
    """The sharded transcript index. Call ensure() once, then title_hits()/passage_hits()."""

    def __init__(self, index_dir: Optional[Path] = None, cache_path: Optional[Path] = None):
        self._dir = Path(index_dir) if index_dir else index_store.index_dir()
        self._cache = Path(cache_path) if cache_path else _default_cache_path()
        self._conn: Optional[sqlite3.Connection] = None
        # (vid, title, upload_date, title_tokens) — titles are matched in memory
        self._videos: List[Tuple[str, str, str, Tuple[str, ...]]] = []

    # -- build / open ------------------------------------------------------- #
    def _cache_ready(self) -> bool:
        return index_store.fts_ready(self._cache, self._dir)

    def _build(self) -> None:
        index_store.build_fts(self._cache, self._dir)

    def ensure(self) -> "CorpusIndex":
        if not self._cache_ready():
            self._build()
        if self._conn is None:
            self._conn = sqlite3.connect(f"file:{self._cache}?mode=ro", uri=True)
            self._conn.row_factory = sqlite3.Row
        if not self._videos:
            rows = self._conn.execute("SELECT vid, title, upload_date FROM videos").fetchall()
            self._videos = [
                (r["vid"], r["title"] or "", r["upload_date"] or "",
                 tuple(tokenize(r["title"]))) for r in rows
            ]
        return self

    def close(self) -> None:
        if self._conn is not None:
            self._conn.close()
            self._conn = None

    # -- queries ------------------------------------------------------------ #
    @property
    def video_count(self) -> int:
        return len(self._videos)

    @property
    def coverage_through(self) -> str:
        """This index's coverage line — read from THIS instance's directory.

        Callers must stamp receipts from here, not from the module-level
        coverage_through(), which answers for the default directory. They coincide in
        production (nothing passes a custom index_dir) but diverge under a custom dir —
        and a receipt claiming coverage the queried index doesn't have is exactly the
        dishonesty the stamp exists to prevent.
        """
        return index_store.coverage_through(self._dir)

    @property
    def archival_cutoff(self) -> str:
        """Compact YYYYMMDD boundary for THIS index's archival labels — rolling
        window before ITS coverage_through (index_store.archival_cutoff).
        (The old coverage_year property is gone with the calendar-year rule —
        keeping it invited the step rule back in through a live-looking input.)"""
        return index_store.archival_cutoff(self._dir)

    def title_hits(self, anchor_tokens: Sequence[str]) -> List[VideoHit]:
        """Videos whose TITLE contains the anchor as a contiguous token run."""
        toks = list(anchor_tokens)
        out = []
        for vid, title, ud, ttok in self._videos:
            if contains_phrase(ttok, toks):
                out.append(VideoHit(vid=vid, title=title, upload_date=ud))
        return out

    def passage_hits(self, anchor_tokens: Sequence[str],
                     cap: int = _FTS_FETCH_CAP) -> List[PassageHit]:
        """Passages containing the anchor phrase. FTS5 AND-of-terms is a high-recall
        pre-filter; every candidate is re-verified with contiguous token matching so a
        common-word anchor ("summer league") returns only true phrase hits."""
        assert self._conn is not None, "call ensure() first"
        toks = [t for t in anchor_tokens if t]
        if len(toks) < 2:            # anchors are multi-word by contract; guard anyway
            return []
        mq = " AND ".join('"%s"' % t.replace('"', '') for t in toks)
        try:
            rows = self._conn.execute(
                """SELECT p.vid, p.t, p.text, v.title, v.upload_date
                   FROM passages_fts
                   JOIN passages p ON p.pid = passages_fts.rowid
                   JOIN videos v ON v.vid = p.vid
                   WHERE passages_fts MATCH ? LIMIT ?""", (mq, cap)).fetchall()
        except sqlite3.OperationalError:
            return []
        out = []
        for r in rows:
            if contains_phrase(tokenize(r["text"]), toks):
                out.append(PassageHit(vid=r["vid"], t=int(r["t"]), text=r["text"],
                                      title=r["title"] or "", upload_date=r["upload_date"] or ""))
        return out


# --------------------------------------------------------------------------- #
# Published packaging — content.title hooks (our posts), scanned in memory
# --------------------------------------------------------------------------- #
@dataclass
class _Hook:
    content_id: str
    tokens: Tuple[str, ...]
    row: dict


def _hook_expr(conn: sqlite3.Connection) -> str:
    """title_hook (tag+month stripped) is the caption-match key on the hosted schema;
    the older local DB has only title. COALESCE to whichever exists."""
    cols = {r[1] for r in conn.execute("PRAGMA table_info(content)")}
    if "title_hook" in cols:
        return "COALESCE(NULLIF(TRIM(title_hook), ''), title)"
    return "title"


def load_content_hooks(conn: sqlite3.Connection) -> List[_Hook]:
    """Tokenize every titled content row ONCE (with its ticket lineage) for repeated
    anchor scans. Returns [] cleanly if the content table is absent/empty."""
    try:
        expr = _hook_expr(conn)
        rows = conn.execute(
            f"""SELECT content_id, {expr} AS hook, platform, clickup_task_id, clickup_url,
                       source_drive_url, went_live_at, date_done
                FROM content
                WHERE {expr} IS NOT NULL AND TRIM({expr}) <> ''""").fetchall()
    except sqlite3.OperationalError:
        return []
    hooks = []
    for r in rows:
        d = dict(r)
        hooks.append(_Hook(content_id=d["content_id"], tokens=tuple(tokenize(d["hook"])), row=d))
    return hooks


def hook_hits(hooks: Sequence[_Hook], anchor_tokens: Sequence[str]) -> List[HookHit]:
    """Content rows whose hook contains the anchor as a contiguous token run."""
    toks = list(anchor_tokens)
    out = []
    for h in hooks:
        if contains_phrase(h.tokens, toks):
            r = h.row
            out.append(HookHit(
                content_id=h.content_id, hook=r["hook"], platform=r.get("platform"),
                clickup_task_id=r.get("clickup_task_id"), clickup_url=r.get("clickup_url"),
                source_drive_url=r.get("source_drive_url"), went_live_at=r.get("went_live_at"),
                date_done=r.get("date_done")))
    return out

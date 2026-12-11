"""BSU Cue v0 — candidate selection.

Picks quote candidates for a deterministic typographic card from the ONE corpus the
recon found to be card-ready: `threads / @founderhq`.

Read-only. This module runs SELECTs against our own SQLite and returns rows. It writes
nothing, calls no external system, and has no scheduling/posting surface. v0's cards
travel to humans via the repo/PR only.

Grounded in `docs/bsu-cue-recon-2026-07-27/`:
  * report.md §3c   — threads/@founderhq is 33/33 class (a), median 49 chars, 32/33 card-ready.
  * report.md §5    — 47% of the flagship text corpus is already a repost; median gap between
                      repeats is 2 days. The normalization used here is that section's code, verbatim.
  * report.md §5a   — threads/@founderprime is a DIFFERENT handle holding a 1,302-quote library
                      in `"quote" - @founderhq` format. Excluded: wrong shape (attribution baked into
                      the text) and it shares zero texts with @founderhq.
  * PROVENANCE.md   — @founderhq Threads is a platform-owner-approved verbatim-Founder pipeline. That
                      guarantee is a HUMAN step outside this DB; nothing here verifies it.
  * report.md §0    — `post_format` is a CONTAINER, not a text-only guarantee. An unknown share of
                      THREADS_POST rows are captions on attached media that we cannot see. The human
                      approval step absorbs this; an unattended pipeline would not.

Method note, restated because it is easy to get wrong: `posts.handle_type` is INERT for this
question — `ingest/sprout.py` hardcodes `"alt"` on every Sprout row. The real main/alt logic is a
predicate on the handle NAME (`web.api.FOUNDER_MAIN_HANDLES`). We import that constant rather than
restating it, so this module cannot drift from the app's definition of the flagship.
"""

from __future__ import annotations

import os
import re
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

PROJECT_ROOT = Path(__file__).resolve().parent.parent

# ---------------------------------------------------------------------------- #
# Corpus predicate
# ---------------------------------------------------------------------------- #

# The source corpus. `founderhq` is asserted to be a member of FOUNDER_MAIN_HANDLES at query
# time (see `_assert_flagship`) so that a future edit dropping it from the flagship set
# fails loudly here instead of silently selecting from a non-flagship handle.
SOURCE_PLATFORM = "threads"
SOURCE_HANDLE = "founderhq"           # compared lowercase
SOURCE_FORMAT = "THREADS_POST"
SOURCE_SYSTEM = "sprout"

# The repost-window surface: FB main. Cards are destined here (probes-a-b §B3: FB main is
# the one connected, healthy Publer account; LinkedIn is a hard blocker), so a quote we
# already ran there recently is not a fresh BSU.
REPOST_PLATFORM = "facebook"
REPOST_HANDLE = "founder prime"   # compared lowercase
REPOST_FORMAT = "FACEBOOK_POST"
REPOST_WINDOW_DAYS = 30

# ---------------------------------------------------------------------------- #
# Class-(a) shape filters  (report.md §3b classification key)
# ---------------------------------------------------------------------------- #
# recon class (b) is "hashtag/link junk" and class (c) is "contextual — doesn't stand
# alone". A URL, an @-mention or a hashtag is each a marker that the post points at
# something outside itself, which a standalone quote card cannot carry.
#
# Bias note, on record: these patterns are deliberately tuned to OVER-exclude. A false
# reject costs us one candidate out of thousands; a false accept puts a broken card in
# front of a human reviewer. Every rejection is reported with its reason, never silent.

# Scheme-bearing or www-prefixed URLs, plus bare domains on common TLDs.
_URL_RE = re.compile(
    r"(https?://|www\.)"
    r"|\b[\w-]+\.(?:com|net|org|co|io|ly|me|tv|gg|app|link|xyz|info|biz)\b",
    re.IGNORECASE,
)
# An @-mention: '@' immediately followed by a handle character.
_MENTION_RE = re.compile(r"@[\w.]")
# A hashtag: '#' followed by a LETTER or underscore. `#1` ("the #1 thing") is ordinary
# English, not a hashtag, and is deliberately allowed through.
_HASHTAG_RE = re.compile(r"#[^\W\d]|#_", re.UNICODE)

SHAPE_FILTERS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("url", _URL_RE),
    ("mention", _MENTION_RE),
    ("hashtag", _HASHTAG_RE),
)


# ---------------------------------------------------------------------------- #
# Normalization — report.md §5, reused EXACTLY (do not "improve" this)
# ---------------------------------------------------------------------------- #
# Reproduced character-for-character from the recon so that the repost window this module
# enforces is the same equivalence the recon measured (47.6% dup rate, censor-folded pass).
CENSOR = [
    (r"f\*+c?k", "fuck"), (r"sh\*+t", "shit"), (r"b\*+tch", "bitch"),
    (r"a\*+s", "ass"), (r"d\*+mn", "damn"), (r"\*+", ""),
]


def norm(t: str, fold: bool = True) -> str:
    """Recon-grade normalization: lowercase -> (fold censor variants) -> strip punctuation
    -> collapse whitespace.

    `fold=True` is the default HERE (the recon ran both passes) because the corpus visibly
    carries both spellings of the same line — report.md §5 documents x #2 / x #3 as the same
    sentence a month apart in censored and uncensored form. Without folding, a censor variant
    walks straight through the repost window.

    Unicode note: `[^\\w\\s]` is unicode-aware on str, so a curly apostrophe (U+2019) and an
    ASCII one both strip to the same thing — "they're" and "they’re" normalize identically.
    """
    t = t.lower()
    if fold:
        for pat, rep in CENSOR:
            t = re.sub(pat, rep, t)
    t = re.sub(r"[^\w\s]", " ", t)
    return re.sub(r"\s+", " ", t).strip()


# ---------------------------------------------------------------------------- #
# Result types
# ---------------------------------------------------------------------------- #


@dataclass(frozen=True)
class Candidate:
    post_id: str
    text: str
    impressions: int
    published_at: str
    permalink: Optional[str]
    rank: int                       # 1-based rank by impressions within the raw ranked pool


@dataclass(frozen=True)
class Rejection:
    post_id: str
    rank: int
    reason: str                     # 'empty' | 'url' | 'mention' | 'hashtag' | 'repost_30d'
    detail: str = ""


@dataclass
class SelectionResult:
    """Everything the selection did, including what it threw away and why."""
    survivors: list[Candidate] = field(default_factory=list)
    rejections: list[Rejection] = field(default_factory=list)
    raw_considered: int = 0
    repost_corpus_size: int = 0     # distinct normalized FB-main texts in the window

    def survival_report(self) -> dict[str, int]:
        """Counts by rejection reason + the survivor count. The `raw_considered` total is
        the pool these were drawn from."""
        out: dict[str, int] = {"considered": self.raw_considered, "survived": len(self.survivors)}
        for r in self.rejections:
            out[r.reason] = out.get(r.reason, 0) + 1
        return out


# ---------------------------------------------------------------------------- #
# DB access — read-only, our own SQLite only
# ---------------------------------------------------------------------------- #


def db_path() -> Path:
    override = os.environ.get("ATTRIBUTION_DB_PATH")
    return Path(override).expanduser() if override else PROJECT_ROOT / "attribution.db"


def _connect(path: Optional[Path] = None) -> sqlite3.Connection:
    """Open the DB and pin it read-only at the engine level.

    `PRAGMA query_only` (not a `mode=ro` URI) for the same WAL reason web/api.py documents:
    a mode=ro connection cannot create the -shm sidecar and fails outright when it is absent.
    query_only rejects every write to the data, which is the guarantee we actually need.
    """
    p = path or db_path()
    conn = sqlite3.connect(f"file:{p}", uri=True)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only = ON;")
    return conn


def _assert_flagship() -> None:
    """Fail loudly if SOURCE_HANDLE ever stops being part of the app's flagship definition."""
    from web.api import FOUNDER_MAIN_HANDLES  # noqa: PLC0415 — keeps module import surface light

    if SOURCE_HANDLE not in FOUNDER_MAIN_HANDLES:
        raise RuntimeError(
            f"BSU Cue source handle {SOURCE_HANDLE!r} is no longer in "
            f"web.api.FOUNDER_MAIN_HANDLES ({sorted(FOUNDER_MAIN_HANDLES)}) — selection refuses to "
            "run against a handle the app no longer treats as Founder's flagship."
        )


# The candidate query. Latest metric snapshot per post (no fan-out across captures),
# impressions NOT NULL so the ranking key is never fabricated.
_CANDIDATE_SQL = """
with tp as (
  select p.post_id, p.permalink, p.published_at, ct.title as post_text
  from posts p
  join content ct on ct.content_id = p.content_id
  where p.source = ?
    and p.platform = ?
    and lower(p.handle) = ?
    and p.post_format = ?
    and ct.title is not null
    and trim(ct.title) <> ''
),
latest as (
  select m.post_id, max(m.captured_at) mx
  from post_metrics m
  join tp on tp.post_id = m.post_id
  where m.source_system = ?
  group by 1
)
select tp.post_id, tp.post_text, tp.permalink, tp.published_at, m.impressions
from tp
join latest l on l.post_id = tp.post_id
join post_metrics m
  on m.post_id = l.post_id and m.captured_at = l.mx and m.source_system = ?
where m.impressions is not null
  and (? is null or tp.published_at >= ?)
  and (? is null or tp.published_at <  ?)
order by m.impressions desc, tp.post_id
limit ?
"""

# FB-main posts inside the repost window, for the normalized-text exclusion set.
_REPOST_SQL = """
select ct.title as post_text
from posts p
join content ct on ct.content_id = p.content_id
where p.source = ?
  and p.platform = ?
  and lower(p.handle) = ?
  and p.post_format = ?
  and ct.title is not null
  and trim(ct.title) <> ''
  and p.published_at >= ?
"""


def _repost_block_set(conn: sqlite3.Connection, as_of: datetime) -> set[str]:
    """Normalized texts published on FB main in the trailing REPOST_WINDOW_DAYS."""
    since = (as_of - timedelta(days=REPOST_WINDOW_DAYS)).strftime("%Y-%m-%dT%H:%M:%SZ")
    rows = conn.execute(
        _REPOST_SQL,
        (SOURCE_SYSTEM, REPOST_PLATFORM, REPOST_HANDLE, REPOST_FORMAT, since),
    ).fetchall()
    blocked = {norm(r["post_text"], fold=True) for r in rows}
    blocked.discard("")     # a text that normalizes to nothing blocks nothing
    return blocked


def select_candidates(
    limit: int = 50,
    as_of: Optional[datetime] = None,
    conn: Optional[sqlite3.Connection] = None,
    db: Optional[Path] = None,
    published_since: Optional[str] = None,
    published_before: Optional[str] = None,
) -> SelectionResult:
    """Rank threads/@founderhq text posts by impressions and filter to card-ready quotes.

    `limit` bounds the RAW ranked pool that filters are applied to (so `limit=50` gives the
    "how many of the top 50 survive" reading the recon asked for). Survivors keep their raw
    rank, so a caller taking the first N survivors takes the highest-reach ones.

    `published_since` / `published_before` (ISO8601 strings) bound the CANDIDATE pool by
    publication date. Both default to None = ALL TIME, which is the intended v0 behaviour: a
    quote does not expire, and an older proven line is if anything a better BSU because the
    audience has seen it less recently. The parameters exist so the recon's 90-day window can
    be reproduced exactly for verification. They do NOT affect the repost window, which is
    always the trailing REPOST_WINDOW_DAYS from `as_of`.
    """
    _assert_flagship()
    as_of = as_of or datetime.now(timezone.utc)
    owned = conn is None
    conn = conn or _connect(db)
    try:
        rows = conn.execute(
            _CANDIDATE_SQL,
            (SOURCE_SYSTEM, SOURCE_PLATFORM, SOURCE_HANDLE, SOURCE_FORMAT,
             SOURCE_SYSTEM, SOURCE_SYSTEM,
             published_since, published_since, published_before, published_before, limit),
        ).fetchall()
        blocked = _repost_block_set(conn, as_of)
    finally:
        if owned:
            conn.close()

    result = SelectionResult(raw_considered=len(rows), repost_corpus_size=len(blocked))

    for i, row in enumerate(rows, start=1):
        text = row["post_text"]
        pid = row["post_id"]

        # Guard 0: a text that is empty or whitespace-only must never reach the renderer.
        # SQL's trim() only strips ASCII whitespace; Python's str.strip() also strips
        # unicode blanks (NBSP U+00A0, U+2007, U+200B is not whitespace but normalizes out).
        if not text or not text.strip():
            result.rejections.append(Rejection(pid, i, "empty"))
            continue

        shape_reason = _shape_reject(text)
        if shape_reason:
            result.rejections.append(Rejection(pid, i, shape_reason, _excerpt(text)))
            continue

        if norm(text, fold=True) in blocked:
            result.rejections.append(
                Rejection(pid, i, "repost_30d", f"already on FB main within {REPOST_WINDOW_DAYS}d")
            )
            continue

        result.survivors.append(Candidate(
            post_id=pid,
            text=text,
            impressions=int(row["impressions"]),
            published_at=row["published_at"],
            permalink=row["permalink"],
            rank=i,
        ))

    return result


def _shape_reject(text: str) -> Optional[str]:
    """Return the name of the first shape filter this text trips, else None."""
    for name, pattern in SHAPE_FILTERS:
        if pattern.search(text):
            return name
    return None


def _excerpt(text: str, n: int = 60) -> str:
    flat = " ".join(text.split())
    return flat if len(flat) <= n else flat[: n - 1] + "…"



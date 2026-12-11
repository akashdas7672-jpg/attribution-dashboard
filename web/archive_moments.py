"""Insights "More from the archive — same topic" — the Title Ideas replacement.

RETRIEVAL ONLY. This surface never composes words: every item is a verbatim
auto-caption excerpt from Founder's channel (with a timestamped watch link — the
receipt is the product) or a real past caption of ours (with ticket lineage
where it exists). The old Lane B (Gemini "in his style" titles) is deleted, not
flagged off: the surface must not produce words Founder didn't say.

Honesty contract (carried over verbatim from the trend→corpus matcher):
  * captions carry NO speaker attribution -> wording is "on Founder's channel",
    never "Founder said";
  * uploads older than the rolling archival window (365 days before the
    index's coverage_through) are labelled archival, never hidden — the
    boundary derives from coverage_through, never a literal date;
  * coverage_through (the index's coverage line, single-sourced from
    data/title_index/index_meta.json and moved by a refresh) is on every
    response — the index does not know newer uploads;
  * abstaining is a first-class outcome: the response lists every anchor probed
    with why it was kept or dropped, and the recon-measured steady state is
    roughly half of winners abstaining. Anchors are conservative over recall —
    a wrong "this is on topic" costs more than a miss, so the lane is never
    padded to look full.

ANCHOR RULE (caption-tuned; the trend matcher's proper-noun rule abstains 8/10
on sentence-case captions — recon 2026-07-16). Same tokenizer + contiguous
token verification as the matcher, different anchor *selection*:
  * content 2-3-grams from the caption (and, when an analyze cache exists, the
    post's own spoken transcript — labelled per-moment as spoken-derived):
    non-stopword edges, >=2 non-stop tokens, >=1 alphabetic token of >=4 chars;
  * kept only when the gram verifies in 1..GRAM_DF_CAP distinct videos AND
    contains >=1 individually-distinctive token (video-df <= TOKEN_DF_CAP).
    Measured on the 9,764-video corpus: topic vocabulary sits well under 1000
    (flip 929, garage 543, empire 296, resilience 49) while filler blows past
    it (people 7327, here 4714, game 3007, facebook 2329) — this is what kills
    rare-but-vacuous word sequences ("here on facebook", "4 people");
  * single distinctive tokens (>=SINGLE_MIN_LEN chars, video-df <=
    SINGLE_DF_CAP) only as a fallback when no gram survives.

Index: the SAME corpus cache the trend matcher builds (trend_corpus_index.db).
CorpusIndex is used for the single-flight background *build* only; queries run
on per-thread read-only connections because the endpoint executes in FastAPI's
threadpool and sqlite connections don't cross threads.

Read-only: a human copies/watches; nothing is written anywhere.
"""
from __future__ import annotations

import re
import sqlite3
import threading
import time
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence, Tuple

from fastapi import FastAPI, HTTPException, Query

from matcher.trend_corpus.anchors import _STOP, guard_terms, load_alias_table
from matcher.trend_corpus import index_store
from matcher.trend_corpus.corpus_index import (
    CorpusIndex, coverage_through, load_content_hooks, hook_hits,
)
# _excerpt is the matcher's audited anchor-windowed excerpt (read-only reuse —
# the receipt must show the phrase the match rests on; see its docstring).
from matcher.trend_corpus.match import _excerpt
from matcher.trend_corpus.tokens import contains_any, contains_phrase, tokenize

from db import db
from web import guardrails

ROOT = Path(__file__).resolve().parent.parent

GRAM_DF_CAP = 120       # a gram matching more distinct videos is generic mush
TOKEN_DF_CAP = 1000     # distinctive-token bar (measured; see module docstring)
SINGLE_DF_CAP = 80      # stricter for bare single tokens (wrong-sense risk)
SINGLE_MIN_LEN = 6
BOILERPLATE_DF = 60     # a caption sentence in >= this many DISTINCT captions is a template
BOILERPLATE_MIN_TOKENS = 3   # measured: 3 catches "thanks for watching" (574x),
                             # "fv not fv" (359x), "all posts by" (204x) and adds
                             # no real copy; 2 would start eating short captions
MAX_ANCHORS = 8         # kept anchors per request
MAX_GRAM_PROBES = 40    # FTS probes per request (bounds pathological captions)
TEXT_TOKEN_BUDGET = 80  # grams are drawn from the head of each text source
K_MOMENTS = 8           # per evidence class (one per video for other-videos)
K_PACKAGING = 8
FTS_FETCH_CAP = 4000    # passages fetched per anchor before Python verify
# The archival boundary derives from the index's own coverage line (index_meta.json),
# never a literal: a refresh moves coverage_through and the rolling cutoff follows.
# index_store.archival_cutoff is the ONE source (shared with the matcher's evidence
# labels). The rule was DECIDED 2026-07-17: rolling 365-day window, replacing the
# calendar-year step and its Jan-1 cliff — see docs/INDEX-REFRESH.md §archival.
HOOKS_TTL_S = 900       # caption-corpus reload cadence (content changes on sync)
_YT = "https://www.youtube.com/watch?v="


# --------------------------------------------------------------------------- #
# Index lifecycle — single-flight background build; per-thread ro connections
# --------------------------------------------------------------------------- #
def _index_dir() -> Path:
    return index_store.index_dir()


def _cache_path() -> Path:
    # Keep in lockstep with matcher.trend_corpus.corpus_index._default_cache_path
    # — both sides must resolve the SAME cache file or the web app builds a twin.
    return db.volume_path("TREND_CORPUS_INDEX_DB", "trend_corpus_index.db",
                          ROOT / "var" / "trend_corpus_index.db")


def _cache_ready() -> bool:
    """Is the built cache current for the shards on disk?

    Gated on index_store's content FINGERPRINT, not index_meta.json's index_version.
    The version int only moves when someone edits it by hand, so a refresh that appends
    a shard (docs/INDEX-REFRESH.md) would leave this lane serving the old index FOREVER
    — the cache lives on the Railway volume and survives redeploys, so nothing would
    ever notice. The fingerprint moves whenever the shard set does.
    """
    return index_store.fts_ready(_cache_path(), _index_dir())


_build_lock = threading.Lock()
_state = {"state": "idle", "error": None}
# Bumped whenever the cache file is (re)built. The build swaps the file via
# os.replace, so the PATH is unchanged while the inode is not: a thread holding
# a connection from before the swap would keep reading the deleted old index and
# serving stale moments forever. Connections and the df cache are keyed on this.
_generation = 0


def ensure_index() -> str:
    """Kick the single-flight build if needed; 'ready' | 'building' | 'error'."""
    global _generation
    with _build_lock:
        if _state["state"] == "building":
            return "building"
        if _cache_ready():
            _state.update(state="ready", error=None)
            return "ready"
        _state.update(state="building", error=None)

    def _ready():
        with _build_lock:
            global _generation
            _generation += 1         # retire every pre-swap connection
            _tok_df_cache.clear()    # ...and the counts read from it
            _state.update(state="ready", error=None)

    def run():
        # We are the SECOND in-process builder of this shared cache (syncjob's
        # trend_corpus step is the other). They no longer collide — each stages
        # through its own pid+tid path (index_store.build_fts, pinned by
        # tests/matcher/test_trend_corpus_index.py) — but concurrent builds still
        # race to publish, and a build can fail for ordinary reasons (a redeploy
        # swapping the gz mid-read, a full disk). Publication is atomic and `meta`
        # lands last, so a partial file reads as not-ready: re-check, and retry
        # once, before stranding the panel on our own exception.
        for attempt in (0, 1):
            try:
                CorpusIndex().ensure().close()
                _ready()
                return
            except Exception as exc:  # noqa: BLE001
                if _cache_ready():   # the other builder published — that's a win
                    _ready()
                    return
                if attempt == 0:
                    time.sleep(4.0)  # let the other builder finish, then retry
                    continue
                with _build_lock:
                    _state.update(state="error", error=str(exc))

    threading.Thread(target=run, daemon=True, name="archive-index-build").start()
    return "building"


_tls = threading.local()


def _conn() -> sqlite3.Connection:
    path, gen = str(_cache_path()), _generation
    c = getattr(_tls, "conn", None)
    if c is None or getattr(_tls, "path", None) != path or getattr(_tls, "gen", None) != gen:
        if c is not None:
            try:
                c.close()
            except Exception:  # noqa: BLE001
                pass
        c = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        c.row_factory = sqlite3.Row
        _tls.conn, _tls.path, _tls.gen = c, path, gen
    return c


# --------------------------------------------------------------------------- #
# Corpus probes — FTS as high-recall pre-filter, token-verified in Python
# --------------------------------------------------------------------------- #
_tok_df_cache: Dict[str, int] = {}
_tok_df_lock = threading.Lock()


def _token_df(tok: str) -> int:
    """Distinct videos containing the token (raw FTS count — the tokenizer
    differences vs tokenize() are negligible for the pure-alpha tokens this is
    called on). Cached per process."""
    with _tok_df_lock:
        if tok in _tok_df_cache:
            return _tok_df_cache[tok]
    try:
        n = _conn().execute(
            """SELECT COUNT(DISTINCT p.vid) FROM passages_fts
               JOIN passages p ON p.pid = passages_fts.rowid
               WHERE passages_fts MATCH ?""",
            ('"%s"' % tok.replace('"', ''),)).fetchone()[0]
    except sqlite3.OperationalError:
        n = 0
    with _tok_df_lock:
        _tok_df_cache[tok] = n
    return n


def _gram_hits(toks: Sequence[str]) -> Tuple[Dict[str, sqlite3.Row], bool]:
    """First contiguous-verified passage per video for a multi-word gram.
    Returns (by_vid, capped) — capped=True when the FTS pre-filter hit its
    fetch cap, i.e. the measured df is a floor, not the truth."""
    mq = " AND ".join('"%s"' % t.replace('"', '') for t in toks)
    try:
        rows = _conn().execute(
            """SELECT p.vid, p.t, p.text, v.title, v.upload_date
               FROM passages_fts
               JOIN passages p ON p.pid = passages_fts.rowid
               JOIN videos v ON v.vid = p.vid
               WHERE passages_fts MATCH ? LIMIT ?""",
            (mq, FTS_FETCH_CAP)).fetchall()
    except sqlite3.OperationalError:
        return {}, False
    by_vid: Dict[str, sqlite3.Row] = {}
    for r in rows:
        if r["vid"] not in by_vid and contains_phrase(tokenize(r["text"]), toks):
            by_vid[r["vid"]] = r
    return by_vid, len(rows) >= FTS_FETCH_CAP


def _single_hits(tok: str) -> Dict[str, sqlite3.Row]:
    """First token-verified passage per video for a single token."""
    try:
        rows = _conn().execute(
            """SELECT p.vid, p.t, p.text, v.title, v.upload_date
               FROM passages_fts
               JOIN passages p ON p.pid = passages_fts.rowid
               JOIN videos v ON v.vid = p.vid
               WHERE passages_fts MATCH ? LIMIT ?""",
            ('"%s"' % tok.replace('"', ''), FTS_FETCH_CAP)).fetchall()
    except sqlite3.OperationalError:
        return {}
    by_vid: Dict[str, sqlite3.Row] = {}
    for r in rows:
        if r["vid"] not in by_vid and tok in tokenize(r["text"]):
            by_vid[r["vid"]] = r
    return by_vid


# --------------------------------------------------------------------------- #
# Anchor extraction — caption-tuned, conservative over recall
# --------------------------------------------------------------------------- #
def _candidate_grams(toks: Sequence[str]) -> List[Tuple[str, ...]]:
    """Content 2-/3-grams in text order, 3-grams first (specificity wins):
    non-stop edges, >=2 non-stop tokens, >=1 alphabetic token of >=4 chars."""
    toks = list(toks)[:TEXT_TOKEN_BUDGET]
    out: List[Tuple[str, ...]] = []
    seen = set()
    for n in (3, 2):
        for i in range(len(toks) - n + 1):
            g = tuple(toks[i:i + n])
            if g in seen:
                continue
            seen.add(g)
            if g[0] in _STOP or g[-1] in _STOP:
                continue
            if sum(1 for t in g if t not in _STOP) < 2:
                continue
            if not any(t.isalpha() and len(t) >= 4 for t in g):
                continue
            out.append(g)
    return out


def _distinctive(tok: str) -> bool:
    return tok.isalpha() and len(tok) >= 4 and 0 < _token_df(tok) <= TOKEN_DF_CAP


def extract_anchors(caption: str, spoken: str = "") -> Tuple[List[dict], List[dict]]:
    """(kept, tried). Each kept anchor: {phrase, tokens, source, by_vid}.
    Each tried entry: {phrase, source, n_videos, kept, drop_reason} — the
    honest record the abstain display shows. Caption grams are probed before
    spoken-transcript grams; single tokens only when no gram survives."""
    kept: List[dict] = []
    tried: List[dict] = []
    probes = 0
    seen_phrases = set()

    def probe_grams(text: str, source: str) -> None:
        nonlocal probes
        for g in _candidate_grams(tokenize(text)):
            if probes >= MAX_GRAM_PROBES or len(kept) >= MAX_ANCHORS:
                return
            phrase = " ".join(g)
            if phrase in seen_phrases:
                continue
            seen_phrases.add(phrase)
            # Distinctiveness first: a cached COUNT per token prunes filler grams
            # ("here on facebook", "4 people") before the expensive phrase probe,
            # so n_videos stays None for them — honestly "not probed", not "0".
            if not any(_distinctive(t) for t in g):
                tried.append({"phrase": phrase, "source": source, "n_videos": None,
                              "kept": False, "drop_reason": "no_distinctive_term"})
                continue
            probes += 1
            by_vid, capped = _gram_hits(g)
            df = len(by_vid)
            rec = {"phrase": phrase, "source": source, "n_videos": df, "kept": False,
                   "drop_reason": None}
            if df == 0:
                rec["drop_reason"] = "not_found"
            elif capped or df > GRAM_DF_CAP:
                rec["drop_reason"] = "too_common"
            else:
                rec["kept"] = True
                kept.append({"phrase": phrase, "tokens": g, "source": source,
                             "by_vid": by_vid, "n_videos": df,
                             "n_distinctive": sum(1 for t in g if _distinctive(t))})
            tried.append(rec)

    probe_grams(caption, "caption")
    if spoken:
        probe_grams(spoken, "spoken")

    if not kept:
        singles_probed = 0
        for t in list(tokenize(caption))[:TEXT_TOKEN_BUDGET]:
            if len(kept) >= 3 or singles_probed >= 10:
                break
            if t in _STOP or not t.isalpha() or len(t) < SINGLE_MIN_LEN:
                continue
            if t in seen_phrases:
                continue
            seen_phrases.add(t)
            singles_probed += 1
            df = _token_df(t)
            rec = {"phrase": t, "source": "caption", "n_videos": df, "kept": False,
                   "drop_reason": None}
            if df == 0:
                rec["drop_reason"] = "not_found"
            elif df > SINGLE_DF_CAP:
                rec["drop_reason"] = "too_common"
            else:
                by_vid = _single_hits(t)
                if by_vid:
                    rec["kept"] = True
                    rec["n_videos"] = len(by_vid)
                    kept.append({"phrase": t, "tokens": (t,), "source": "caption",
                                 "by_vid": by_vid, "n_videos": len(by_vid),
                                 "n_distinctive": 1})
                else:
                    rec["drop_reason"] = "not_found"
            tried.append(rec)
    return kept, tried


# --------------------------------------------------------------------------- #
# Source-video lineage — exact YouTube identity only, never inferred
# --------------------------------------------------------------------------- #
_VID_RE = re.compile(r"(?:v=|youtu\.be/|shorts/|/embed/)([A-Za-z0-9_-]{11})")


def _yt_vid(native_post_id: Optional[str], permalink: Optional[str]) -> Optional[str]:
    if native_post_id and len(native_post_id) == 11 and " " not in native_post_id:
        return native_post_id
    m = _VID_RE.search(permalink or "")
    return m.group(1) if m else None


def source_video(conn, post_id: str) -> Optional[dict]:
    """{vid, how, in_corpus} when the winner has EXACT YouTube lineage — it is
    a YouTube post itself, or shares content_id with a YouTube upload of the
    same asset. Topical matches never masquerade as source lineage."""
    row = conn.execute(
        """SELECT content_id, platform, native_post_id, permalink
           FROM posts WHERE post_id = ?""", (post_id,)).fetchone()
    if not row:
        return None
    vid, how = None, None
    if row["platform"] == "youtube":
        vid = _yt_vid(row["native_post_id"], row["permalink"])
        how = "this winner is a YouTube post"
    if vid is None and row["content_id"]:
        for sib in conn.execute(
                """SELECT native_post_id, permalink FROM posts
                   WHERE content_id = ? AND platform = 'youtube' AND post_id <> ?""",
                (row["content_id"], post_id)):
            vid = _yt_vid(sib["native_post_id"], sib["permalink"])
            if vid:
                how = "same asset was uploaded to YouTube"
                break
    if not vid:
        return None
    in_corpus = bool(_conn().execute(
        "SELECT 1 FROM videos WHERE vid = ?", (vid,)).fetchone()) if _cache_ready() else False
    return {"vid": vid, "how": how, "in_corpus": in_corpus}


# --------------------------------------------------------------------------- #
# Moments + packaging
# --------------------------------------------------------------------------- #
def _year(upload_date: Optional[str]) -> str:
    return (upload_date or "")[:4]


def _is_archival(upload_date: Optional[str]) -> bool:
    # Rolling window (decided 2026-07-17), single-sourced with the matcher's
    # evidence labels in index_store.archival_cutoff — two rules would let the
    # archive lane call current what a match receipt calls archival.
    ud = index_store.normalize_upload_date(upload_date)
    return bool(ud) and ud < index_store.archival_cutoff()


def _u16(text: str, i: int) -> int:
    """Python code-point index -> JavaScript UTF-16 code-unit index.

    The client highlights with String.prototype.slice, which counts UTF-16 units:
    every astral char (emoji) before a span is 2 units but 1 Python char, so raw
    Python offsets slide the <mark> left by one per preceding emoji. Founder's
    captions are full of emoji — 4.2% of our caption corpus carries one, and on
    a real request 7 of 8 packaging highlights marked the wrong words. A
    highlight that points at text which did NOT match is the lane lying about
    its own evidence, so the offsets are converted here, once, server-side."""
    return len(text[:i].encode("utf-16-le")) // 2


def _spans(text: str, anchor_tokens: Sequence[str], cap: int = 8) -> List[List[int]]:
    """UTF-16 spans of the anchor inside `text` so the UI can highlight exactly
    what scored. Empty when the normalized anchor isn't regex-locatable in the
    raw text (e.g. a collapsed contraction) — no highlight, no guess."""
    pat = r"\b" + r"\W+".join(re.escape(t) for t in anchor_tokens) + r"\b"
    out = []
    try:
        for m in re.finditer(pat, text, re.IGNORECASE):
            out.append([_u16(text, m.start()), _u16(text, m.end())])
            if len(out) >= cap:
                break
    except re.error:
        return []
    return out


def _guard_ok(text: str, title: str, guard) -> bool:
    if not guard:
        return True
    return contains_any(tokenize(text), guard) or contains_any(tokenize(title), guard)


def _strength(a: dict) -> tuple:
    """Anchor ranking key (descending): how many DISTINCTIVE words it carries,
    then how RARE it is across videos. Recency deliberately comes last — on this
    surface the best evidence is the most specific match, not the newest one.
    (Measured on real winners: sorting by date alone filled all 8 slots of the
    "climb the empire state" winner with "held accountable" (52 videos) and
    buried "empire state" (7) — the actual topic — off the bottom.)"""
    return (a.get("n_distinctive", 0), -a.get("n_videos", 0))


def _moment(r: sqlite3.Row, anchor: dict) -> dict:
    ex = _excerpt(r["text"], anchor["tokens"])
    return {
        "vid": r["vid"],
        "anchor_videos": anchor.get("n_videos"),
        "anchor_distinctive": anchor.get("n_distinctive", 0),
        "title": r["title"] or "",
        "upload_date": r["upload_date"] or "",
        "year": _year(r["upload_date"]),
        "archival": _is_archival(r["upload_date"]),
        "watch_url": f'{_YT}{r["vid"]}&t={int(r["t"])}s',
        "t": int(r["t"]),
        "excerpt": ex,
        "anchor": anchor["phrase"],
        "anchor_source": anchor["source"],
        "spans": _spans(ex, anchor["tokens"]),
    }


def collect_moments(kept: List[dict], src_vid: Optional[str],
                    alias_table) -> Tuple[List[dict], List[dict]]:
    """(same_video, other_videos). One moment per video for other-videos, ranked
    STRONGEST ANCHOR FIRST then newest (see _strength); the source video keeps
    its own timeline (t ascending) because there the order IS the video."""
    # Strongest anchors first, so a video reachable by several anchors is
    # attributed to the best one — the moment's "matched on" line must name the
    # reason it actually ranks, not whichever anchor happened to be scanned first.
    ranked = sorted(kept, key=_strength, reverse=True)
    same: Dict[int, dict] = {}
    other: Dict[str, dict] = {}
    for a in ranked:
        guard = guard_terms(a["phrase"], alias_table)
        for vid, r in a["by_vid"].items():
            if not _guard_ok(r["text"], r["title"] or "", guard):
                continue
            if src_vid and vid == src_vid:
                same.setdefault(int(r["t"]), _moment(r, a))
            elif vid not in other:
                other[vid] = _moment(r, a)
    # Gate BEFORE the K slice — a BLOCK item must not consume a display slot and
    # leave the lane short (the mandatory gate: BLOCK dropped, CAUTION flagged).
    same_list = guardrails.screen([same[t] for t in sorted(same)],
                                  lambda m: m["excerpt"])[:K_MOMENTS]
    other_ranked = sorted(
        other.values(),
        key=lambda m: (m.get("anchor_distinctive", 0), -(m.get("anchor_videos") or 0),
                       m["upload_date"]),
        reverse=True)
    other_list = guardrails.screen(other_ranked, lambda m: m["excerpt"])[:K_MOMENTS]
    return same_list, other_list


_hooks_cache = {"at": 0.0, "hooks": None, "boiler": None}
_hooks_lock = threading.Lock()

_SENT_SPLIT = re.compile(r"(?<=[.!?])\s+|\n+")


def _sentences(text: str) -> List[str]:
    return [s for s in _SENT_SPLIT.split(text or "") if s.strip()]


def _sent_key(s: str) -> str:
    return " ".join(tokenize(s))


def _boilerplate_set(hooks: Sequence) -> frozenset:
    """Sentences that appear in >= BOILERPLATE_DF DISTINCT captions of our own
    corpus — i.e. templates, not topics: Founder's standard YouTube bio block, the
    Willow Market promo footer, internal production tags ("gvtv igtv video content
    60 sec"), "follow founder online here".

    DERIVED, never hardcoded, so it tracks the templates the team actually uses.
    Threshold measured on the live corpus (51,381 captions), where the two
    populations separate cleanly with nothing in between:
        real reused Founder copy  <= 48x  ("stop overthinking and start executing" 45,
                                        "great things take time" 38)
        template boilerplate   >= 73x  ("shop now at willowmarket com" 73,
                                        the bio block 578, "founder is an entrepreneur
                                        at heart..." 782)
    This matters because a YouTube caption is USUALLY the bio (546 of 5,948 YT
    posts start with it): without the strip the lane mined "chairman of agency"
    and "leading global minds" out of the bio and served 8 confident moments for
    a topic the post was never about."""
    df: Dict[str, int] = {}
    for h in hooks:
        seen = set()
        for s in _sentences(h.row.get("hook") or ""):
            k = _sent_key(s)
            if len(k.split()) >= BOILERPLATE_MIN_TOKENS and k not in seen:
                seen.add(k)
                df[k] = df.get(k, 0) + 1
    return frozenset(k for k, n in df.items() if n >= BOILERPLATE_DF)


def strip_boilerplate(text: str, boiler: frozenset) -> str:
    """The caption minus its template sentences. Empty when the caption WAS the
    template — the honest outcome there is to abstain, not to mine the bio."""
    keep = [s for s in _sentences(text) if _sent_key(s) not in boiler]
    return " ".join(" ".join(s.split()) for s in keep).strip()


def _hooks_and_boiler(conn):
    with _hooks_lock:
        if _hooks_cache["hooks"] is not None and time.time() - _hooks_cache["at"] < HOOKS_TTL_S:
            return _hooks_cache["hooks"], _hooks_cache["boiler"]
    hooks = load_content_hooks(conn)   # ~51k rows tokenized once per TTL window
    boiler = _boilerplate_set(hooks)
    with _hooks_lock:
        _hooks_cache.update(at=time.time(), hooks=hooks, boiler=boiler)
    return hooks, boiler


def _hooks(conn) -> list:
    return _hooks_and_boiler(conn)[0]


def _echo_key(toks: Sequence[str]) -> Tuple[str, ...]:
    return tuple(toks[:10])


_DUP_CONTAINMENT = 0.7   # of the shorter caption's CONTENT vocabulary
_DUP_MIN_TOKENS = 4      # CONTENT words; below this, overlap is noise, not identity


def _content_vocab(toks: Sequence[str]) -> set:
    return {t for t in toks if t not in _STOP}


def _near_duplicate(a: Sequence[str], b: Sequence[str]) -> bool:
    """True when two captions are the SAME creative rather than two posts on a
    topic. The winner's own text reaches the caption corpus under more than one
    content_id (the ClickUp ticket row carries the full caption, the post row a
    trimmed half), so excluding by content_id and by leading tokens is not
    enough: on a real winner the lane's top "we've packaged this before" hit was
    the winner's own caption with one extra leading sentence.

    CONTENT WORDS ONLY, and callers pass boilerplate-stripped text: counting
    stopwords and shared template footers let two unrelated captions clear 0.7
    on function words alone, which dropped 57% of packaging candidates and
    emptied the section on 15% of winners (measured over 150 real winners)."""
    sa, sb = _content_vocab(a), _content_vocab(b)
    small = min(len(sa), len(sb))
    if small < _DUP_MIN_TOKENS:
        return False
    return len(sa & sb) / small >= _DUP_CONTAINMENT


def collect_packaging(conn, kept: List[dict], caption: str,
                      own_content_id: Optional[str]) -> List[dict]:
    """Past packaging (our content hooks) matching a kept anchor — distinctly
    labelled from channel material; carries ticket lineage where it exists.
    The winner's own row and same-text mirrors/truncations are excluded: the
    post being its own evidence is not evidence.

    Ordered ticketed-first, then newest: only ~14% of hooks carry a ticket
    (measured), and a ticketed hit is the actionable one — an arbitrary scan
    order would spend all 8 slots on link-less rows while assets existed.

    `caption` must already be boilerplate-stripped — the near-duplicate test
    compares real creative, not the template footer both rows happen to carry."""
    hooks, boiler = _hooks_and_boiler(conn)
    cap_toks = tokenize(caption)
    out: List[dict] = []
    seen_keys = {_echo_key(cap_toks)} if cap_toks else set()
    seen_content = {own_content_id} if own_content_id else set()
    for a in sorted(kept, key=_strength, reverse=True):   # strongest anchor wins the row
        for h in hook_hits(hooks, a["tokens"]):
            if h.content_id in seen_content:
                continue
            h_toks = tokenize(h.hook)
            k = _echo_key(h_toks)
            if k in seen_keys:      # same-text mirror/truncation of an already-shown hook
                continue
            if cap_toks and _near_duplicate(tokenize(strip_boilerplate(h.hook, boiler)),
                                            cap_toks):
                continue            # the winner's own creative under another content_id
            seen_keys.add(k)
            seen_content.add(h.content_id)
            out.append({
                "content_id": h.content_id,
                "hook": h.hook,
                "platform": h.platform,
                "date": h.went_live_at or h.date_done,
                "clickup_url": h.clickup_url,
                "source_drive_url": h.source_drive_url,
                "has_ticket": h.has_ticket,
                "anchor": a["phrase"],
                "anchor_source": a["source"],
                "spans": _spans(h.hook, a["tokens"]),
            })
    out.sort(key=lambda p: p["date"] or "", reverse=True)   # newest first; undated last
    out.sort(key=lambda p: 0 if p["has_ticket"] else 1)     # stable — keeps date order within
    return guardrails.screen(out, lambda p: p["hook"])[:K_PACKAGING]


# --------------------------------------------------------------------------- #
# Endpoint
# --------------------------------------------------------------------------- #
def _caption_expr(conn) -> str:
    # Same COALESCE the matcher's caption corpus uses (title_hook is the
    # tag+month-stripped key on the hosted schema; older DBs have only title).
    cols = {r[1] for r in conn.execute("PRAGMA table_info(content)")}
    if "title_hook" in cols:
        return "COALESCE(NULLIF(TRIM(title_hook), ''), title)"
    return "title"


def _spoken_text(post_id: str) -> str:
    """The post's OWN spoken words from the analyze cache (Track B), when one
    exists — IG-only and sparse, so its absence is normal and unremarked.
    Moments matched through it are labelled per-moment, never implied globally."""
    try:
        from web import analyze  # noqa: PLC0415
        cached = analyze.read_cache(post_id)
        if cached and cached.get("analysis"):
            a = cached["analysis"]
            lines = [seg.get("line", "") for seg in (a.get("transcript") or [])]
            return " ".join([a.get("hook", "")] + lines).strip()
    except Exception:  # noqa: BLE001
        pass
    return ""


def attach(app: FastAPI, db_conn: Callable) -> None:
    """GET /api/archive-moments?post_id=... — member-tier; writes nothing, so
    not WRITE_ENABLED-gated."""

    @app.get("/api/archive-moments")
    def archive_moments(post_id: str = Query(...)) -> dict:
        with db_conn() as conn:
            expr = _caption_expr(conn)
            row = conn.execute(
                f"""SELECT p.content_id, {expr} AS caption FROM posts p
                    LEFT JOIN content ct ON ct.content_id = p.content_id
                    WHERE p.post_id = ?""", (post_id,)).fetchone()
            if row is None:
                raise HTTPException(status_code=404, detail="unknown post_id")
            caption = (row["caption"] or "").strip()
            own_content_id = row["content_id"]

            idx = ensure_index()
            base = {
                "post_id": post_id,
                "caption": caption or None,
                "index_state": idx,
                "index_error": _state["error"] if idx == "error" else None,
                "coverage_through": coverage_through(),
                "anchors": [],
                "source_video": None,
                "same_video": [],
                "other_videos": [],
                "packaging": [],
                "spoken_lead": False,
                "abstain": None,
            }
            if idx != "ready":
                return base

            spoken = _spoken_text(post_id)
            base["spoken_lead"] = bool(spoken)
            if not caption and not spoken:
                base["abstain"] = {"reason": "no_caption"}
                return base

            # Mine the post's OWN words, never the channel's template. A YouTube
            # caption is usually Founder's standard bio (546 of 5,948 YT posts start
            # with it); un-stripped it yielded anchors like "chairman of agency"
            # and 8 confident moments for a topic the post was never about.
            _hooks_list, boiler = _hooks_and_boiler(conn)
            topic_caption = strip_boilerplate(caption, boiler)
            if not topic_caption and not spoken:
                base["abstain"] = {"reason": "boilerplate_caption"}
                return base

            kept, tried = extract_anchors(topic_caption, spoken)
            base["anchors"] = tried
            if not kept:
                base["abstain"] = {"reason": "no_anchor"}
                return base

            src = source_video(conn, post_id)
            base["source_video"] = src
            alias_table = load_alias_table()
            same, other = collect_moments(
                kept, src["vid"] if (src and src["in_corpus"]) else None, alias_table)
            base["same_video"] = same
            base["other_videos"] = other
            base["packaging"] = collect_packaging(conn, kept, topic_caption, own_content_id)
            if not same and not other and not base["packaging"]:
                base["abstain"] = {"reason": "no_evidence"}
        return base

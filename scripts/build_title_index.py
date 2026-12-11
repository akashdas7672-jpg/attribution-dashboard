#!/usr/bin/env python3
"""Build the transcript index from the FounderHQ corpus — the frozen archive that
web/archive_moments.py (Insights) and the trend->corpus matcher both read.

Idempotent: re-running rebuilds the SQLite index from scratch. The raw corpus
(~167MB, founderhq_transcripts_with_timestamps.json) is NEVER committed or shipped
to the client — only the compact index this produces is.

Cleaning (recon-confirmed):
  * Drop content-junk records: the Rick Astley test entry (dFakeFak051),
    upload_date == "N/A", placeholder "Video <id>" titles, transcripts under
    200 chars, and records with no ts timing array.
  * Transcripts are ROLLING YouTube auto-captions — consecutive caption windows
    overlap, so the concatenated text duplicates phrases. We exact-dedup the
    overlap (collapse a run of words that repeats the immediately-preceding run)
    WITHOUT rewriting words — original char offsets are preserved through the
    dedup so each passage still maps to its true moment via the ts array.
  * Segment into quotable passages (~200 chars, snapped to sentence ends) and
    drop the still-garbled ones with a type-token-ratio floor (fuzzy caption
    overlap that exact-dedup can't catch shows up as low lexical diversity).

Per passage we keep: verbatim text (auto-caption excerpt — NEVER edited),
the source video (title + date + id), and the start time in seconds, so the UI
can build the receipt link {youtube_url}&t={t}s — the moment Founder says it.

Usage:
    python scripts/build_title_index.py [--corpus PATH] [--out PATH]
"""
from __future__ import annotations

import argparse
import bisect
import html
import os
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
DEFAULT_CORPUS = os.environ.get(
    "TITLE_CORPUS_PATH",
    str(Path.home() / "Downloads" / "founderhq_transcripts_with_timestamps.json"))
# The committed index DIRECTORY (build writes passages/videos .jsonl.gz + index_meta.json
# into it). The old default named a .db file — a leftover from when this wrote SQLite
# directly, which would have created a DIRECTORY called "title_index.db".
DEFAULT_OUT = str(ROOT / "data" / "title_index")

RICKROLL_ID = "dFakeFak051"
MIN_TRANSCRIPT_CHARS = 200
PLACEHOLDER_TITLE = re.compile(r"^Video [\w-]{11}$")
WORD = re.compile(r"\S+")
SENT_END = (".", "!", "?")

# Passage segmentation + quality
PASSAGE_TARGET = 200      # aim for ~200-char quotable chunks
PASSAGE_MAX = 340         # hard cap
PASSAGE_MIN_CHARS = 80
PASSAGE_MIN_WORDS = 12
TTR_MIN = 0.55            # unique/total words; below = garbled caption overlap


def _is_junk(rec: dict) -> bool:
    if rec.get("id") == RICKROLL_ID:
        return True
    if (rec.get("upload_date") or "") == "N/A":
        return True
    if PLACEHOLDER_TITLE.match((rec.get("title") or "").strip()):
        return True
    if not rec.get("ts"):
        return True
    if len((rec.get("transcript") or "").strip()) < MIN_TRANSCRIPT_CHARS:
        return True
    return False


def _dedup_tokens(text: str):
    """(words, offsets) with rolling-caption overlap collapsed.

    Exact-match only: a window of up to 14 upcoming words that equals the
    immediately-preceding emitted window is dropped. Words are NEVER changed;
    each kept word keeps its ORIGINAL char offset so timing stays accurate."""
    toks = [(m.group(), m.start()) for m in WORD.finditer(text)]
    words = [w for w, _ in toks]
    low = [w.lower() for w in words]
    out_w: list[str] = []
    out_o: list[int] = []
    out_low: list[str] = []
    i, n = 0, len(words)
    while i < n:
        hit = False
        hi = min(14, len(out_w), n - i)
        for L in range(hi, 2, -1):
            if out_low[-L:] == low[i:i + L]:
                i += L
                hit = True
                break
        if not hit:
            out_w.append(words[i])
            out_o.append(toks[i][1])
            out_low.append(low[i])
            i += 1
    return out_w, out_o


_CENSOR = re.compile(r"\[\s*_+\s*\]")


def _clean_text(text: str) -> str:
    """Display cleanup applied to the PASSAGE TEXT only (never the transcript
    before offset computation, so the ts->seconds mapping stays exact): unescape
    HTML entities (&nbsp;/&amp;), drop the auto-caption profanity placeholders
    ([ __ ]), and collapse whitespace. Words themselves are never changed."""
    text = html.unescape(text).replace("\xa0", " ")
    text = _CENSOR.sub(" ", text)
    return re.sub(r"\s+", " ", text).strip()


def _ttr(words: list[str]) -> float:
    if not words:
        return 0.0
    return len({w.lower() for w in words}) / len(words)


def _segment(words, offs):
    """Yield (text, start_offset) passages, snapped to sentence ends."""
    buf_w, start = [], None
    cur_len = 0
    for w, o in zip(words, offs):
        if start is None:
            start = o
        buf_w.append(w)
        cur_len += len(w) + 1
        end_sentence = w.endswith(SENT_END)
        if (cur_len >= PASSAGE_TARGET and end_sentence) or cur_len >= PASSAGE_MAX:
            yield " ".join(buf_w), start
            buf_w, start, cur_len = [], None, 0
    if buf_w:
        yield " ".join(buf_w), start


def _seconds_at(ts_offsets, ts_seconds, off):
    i = bisect.bisect_right(ts_offsets, off) - 1
    return ts_seconds[max(i, 0)] if ts_seconds else 0


INDEX_VERSION = 2  # bump when cleaning/segmentation changes (forces runtime FTS rebuild)


def passage_rows(rec: dict):
    """([vid, sec, text], n_garbled) for ONE corpus record — the whole cleaning +
    segmentation contract in one place.

    scripts/fetch_transcripts.py calls this for every newly-fetched video so appended
    shards are segmented byte-identically to the base index. If this ever forks, old and
    new passages drift apart while looking the same in the UI — bump INDEX_VERSION and
    rebuild the world rather than letting two implementations diverge.
    """
    if _is_junk(rec):
        return [], 0
    vid = rec["id"]
    ts = rec.get("ts") or []
    ts_off = [p[0] for p in ts]
    ts_sec = [p[1] for p in ts]
    words, offs = _dedup_tokens(rec.get("transcript") or "")
    rows, garbled = [], 0
    for raw, start in _segment(words, offs):
        text = _clean_text(raw)          # display cleanup; start offset unchanged
        pw = text.split()
        if len(text) < PASSAGE_MIN_CHARS or len(pw) < PASSAGE_MIN_WORDS:
            continue
        if _ttr(pw) < TTR_MIN:
            garbled += 1
            continue
        sec = int(_seconds_at(ts_off, ts_sec, start))
        rows.append([vid, sec, text])
    return rows, garbled


def video_row(rec: dict):
    """[vid, title, upload_date] — the videos.jsonl.gz line for one record."""
    from matcher.trend_corpus.index_store import normalize_upload_date  # noqa: PLC0415
    return [rec["id"], rec.get("title") or "",
            normalize_upload_date(rec.get("upload_date"))]


def build(corpus_path: str, out_dir: str, coverage_through: str) -> dict:
    """Write the COMPACT, committable BASE index: two gzipped JSONL files. The FTS5
    search DB is built from these at runtime (matcher/trend_corpus/index_store.py, used
    by the matcher and by web/archive_moments.py) — the raw corpus and the bulky FTS
    index are never committed.

    This rebuilds the base from scratch and so REPLACES it — it is not the refresh path.
    Incremental refreshes append a shard via scripts/fetch_transcripts.py and never touch
    what is already committed. coverage_through is the date the corpus was CRAWLED (not
    max(upload_date) — a few videos carry the crawl date as their own upload_date).
    """
    import gzip
    import json

    data = json.load(open(corpus_path))
    total = len(data)

    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    pass_path = out / "passages.jsonl.gz"
    vid_path = out / "videos.jsonl.gz"
    meta_path = out / "index_meta.json"

    dropped = {"rickroll": 0, "na_date": 0, "placeholder_title": 0,
               "no_ts": 0, "short": 0}
    kept_videos = 0
    n_pass = 0
    garbled_passages = 0

    with gzip.open(pass_path, "wt", encoding="utf-8", compresslevel=9) as pf, \
            gzip.open(vid_path, "wt", encoding="utf-8", compresslevel=9) as vf:
        for rec in data:
            if _is_junk(rec):
                if rec.get("id") == RICKROLL_ID:
                    dropped["rickroll"] += 1
                elif (rec.get("upload_date") or "") == "N/A":
                    dropped["na_date"] += 1
                elif PLACEHOLDER_TITLE.match((rec.get("title") or "").strip()):
                    dropped["placeholder_title"] += 1
                elif not rec.get("ts"):
                    dropped["no_ts"] += 1
                else:
                    dropped["short"] += 1
                continue

            rows, garbled = passage_rows(rec)
            garbled_passages += garbled
            if rows:
                # video_row normalizes the date. The old code wrote
                # (upload_date or "")[:8], which silently turned ISO '2026-03-15' into
                # '2026-03-' for 1,067 videos — day destroyed, and sorting broken within
                # the year. A rebuild from the raw corpus now recovers those days.
                vf.write(json.dumps(video_row(rec), ensure_ascii=False) + "\n")
                for r in rows:
                    pf.write(json.dumps(r, ensure_ascii=False) + "\n")
                    n_pass += 1
                kept_videos += 1

    meta_path.write_text(json.dumps({
        "index_version": INDEX_VERSION,
        "coverage_through": coverage_through,
        "passages": n_pass,
        "videos": kept_videos, "source_records": total,
        "shards": {"": {"coverage_through": coverage_through, "videos": kept_videos,
                        "passages": n_pass,
                        "note": "base index; immutable once committed"}},
    }, indent=1) + "\n")

    sz = pass_path.stat().st_size + vid_path.stat().st_size
    return {
        "total_records": total,
        "dropped": dropped,
        "dropped_total": sum(dropped.values()),
        "clean_videos_with_passages": kept_videos,
        "passages": n_pass,
        "garbled_passages_dropped": garbled_passages,
        "committed_bytes": sz,
        "committed_mb": round(sz / 1e6, 1),
        "out_dir": str(out),
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--corpus", default=DEFAULT_CORPUS)
    ap.add_argument("--out", default=DEFAULT_OUT)
    ap.add_argument("--coverage-through", default="2026-03-31",
                    help="date the corpus was CRAWLED through (stamped on every receipt)")
    args = ap.parse_args()
    if not Path(args.corpus).is_file():
        print(f"corpus not found: {args.corpus}", file=sys.stderr)
        return 1
    stats = build(args.corpus, args.out, args.coverage_through)
    print("=== title index build ===")
    for k, v in stats.items():
        print(f"  {k}: {v}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

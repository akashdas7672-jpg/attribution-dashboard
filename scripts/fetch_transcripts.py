#!/usr/bin/env python3
"""Fetch auto-captions for videos published since the index's coverage_through and
write them as a NEW, immutable shard under data/title_index/.

    ./.venv/bin/python scripts/fetch_transcripts.py            # resumable; writes a shard
    ./.venv/bin/python scripts/fetch_transcripts.py --dry-run  # list the gap, fetch nothing

Run it from a RESIDENTIAL connection (a laptop). YouTube blocks caption requests from
cloud-provider IP ranges, so this cannot run on Railway — which is why the refresh is a
human-triggered local step and not a scheduler daemon. See docs/INDEX-REFRESH.md.

WHAT IT IS NOT
  * Not a re-segmenter. Committed shards are never touched: match receipts persist
    (vid, t, text) and deep-link to {watch}&t={t}s, so re-cutting settled passages would
    silently invalidate every historical receipt. Only NEW videos are appended.
  * Not a channel-complete crawl. It lists the three OWNED channels' uploads, so Founder's
    guest appearances on other people's channels (~2% of the base index — Sinead Bovell,
    The Pivot Podcast, Earn Your Leisure ...) are NOT picked up. The base index has them
    because its crawl found them some other way; how is unknown. Documented, not solved.
  * Not an ASR path. Every post-cutoff video sampled (24/24 across all three channels)
    carries YouTube ASR auto-captions, so caption-less videos are skipped and logged
    rather than transcribed. If that log ever grows, revisit — don't pre-build for it.

RECORD SHAPE — reverse-engineered from the base corpus and verified against it
(scripts/verify_fetch_format.py):

    transcript : caption event texts joined by a single space; no newlines, no runs.
    ts         : [[char offset of event N's first char, event N start seconds], ...]
                 monotonic, offsets landing on word boundaries of THIS transcript.

The base corpus stored YouTube's RAW rolling windows, where each caption line is emitted
twice (partial, then cumulative) — which is why build_title_index._dedup_tokens exists.
youtube-transcript-api returns those windows already collapsed, so a fetched record is
byte-different from a base-era record but converges to 95-98% word-identical AFTER the
builder's dedup (measured on 9GRGZyuVu4A / X18psR3hxgs / TeaXiT_RqU8; the residual is
'&gt;&gt;' vs '>>', which _clean_text's html.unescape settles). Byte-exact reproduction
is impossible anyway: YouTube re-transcribes, and ~34 base records carry a cumulative
off-by-N offset drift that we deliberately do NOT reproduce. Offsets here are computed
against the emitted string, so they cannot drift.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Tuple

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from matcher.trend_corpus import index_store  # noqa: E402
from scripts.build_title_index import passage_rows, video_row  # noqa: E402

# The three channels the base index actually spans, verified three ways (oEmbed
# author_url, the channel page's canonical link, and each video's watch-page channelId).
CHANNELS = {
    "UCctXZhXmG-kf3tlIXgVZUlw": "FounderHQ",                 # @founderhq — 2007-, the archive
    "UCOEMEjL1GBJ41uCWur5VXWQ": "FounderHQ Video Experience",  # @FounderHQVideoExperience
    "UC2dVKNLiblLfMwAozygsk_A": "FounderHQ Unfiltered",      # @founderhqrawfootage — new in 2026
}

API = "https://www.googleapis.com/youtube/v3"
_UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
       "(KHTML, like Gecko) Chrome/120.0 Safari/537.36")


# --------------------------------------------------------------------------- #
# HTTP
# --------------------------------------------------------------------------- #
def _get_json(url: str, tries: int = 4) -> dict:
    """GET with backoff. 403/429 mean quota or rate-limit — worth waiting out."""
    delay = 2.0
    for attempt in range(tries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": _UA})
            with urllib.request.urlopen(req, timeout=45) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            body = ""
            try:
                body = e.read().decode()[:300]
            except Exception:  # noqa: BLE001
                pass
            if e.code in (403, 429, 500, 503) and attempt < tries - 1:
                time.sleep(delay)
                delay *= 2
                continue
            raise RuntimeError(f"HTTP {e.code}: {body}") from e
        except Exception:  # noqa: BLE001
            if attempt < tries - 1:
                time.sleep(delay)
                delay *= 2
                continue
            raise
    raise RuntimeError("unreachable")


def _day_before(compact: str) -> str:
    """'20260401' -> '2026-03-31'. Used to hold coverage_through behind an unresolved
    video, so the next run's `since` still reaches it."""
    c = (compact or "")[:8]
    if len(c) == 8 and c.endswith("00"):
        c = c[:6] + "01"        # day-unknown sentinel -> treat as the 1st, conservatively
    try:
        d = datetime.strptime(c, "%Y%m%d") - timedelta(days=1)
        return d.strftime("%Y-%m-%d")
    except (ValueError, TypeError):
        return ""


def _iso_duration_seconds(s: str) -> int:
    """PT1H2M3S -> 3723. Returns 0 for the live/unknown shapes YouTube also emits."""
    m = re.fullmatch(r"P(?:(\d+)D)?T?(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?", s or "")
    if not m:
        return 0
    d, h, mi, sec = (int(x or 0) for x in m.groups())
    return d * 86400 + h * 3600 + mi * 60 + sec


# --------------------------------------------------------------------------- #
# Listing — Data API (preferred) or yt-dlp
# --------------------------------------------------------------------------- #
def list_via_api(key: str, channel_id: str, since: str,
                 log=print) -> List[str]:
    """Video ids published on/after `since` (YYYYMMDD), newest first.

    Reads the channel's uploads playlist (UC... -> UU...), which is reverse-chronological,
    so we stop at the first video older than `since`. ~1 quota unit per 50 videos.
    """
    playlist = "UU" + channel_id[2:]
    out: List[str] = []
    token = None
    while True:
        q = {"part": "contentDetails", "playlistId": playlist,
             "maxResults": "50", "key": key}
        if token:
            q["pageToken"] = token
        d = _get_json(f"{API}/playlistItems?{urllib.parse.urlencode(q)}")
        stop = False
        for it in d.get("items", []):
            cd = it.get("contentDetails", {})
            vid = cd.get("videoId")
            pub = (cd.get("videoPublishedAt") or "")[:10].replace("-", "")
            if not vid or not pub:
                continue
            if pub < since:
                stop = True          # reverse-chronological: everything after is older
                continue
            out.append(vid)
        token = d.get("nextPageToken")
        if stop or not token:
            break
    log(f"    {CHANNELS[channel_id]}: {len(out)} since {since}")
    return out


def _ytdlp_bin() -> str:
    """Prefer the yt-dlp next to the interpreter running us: the runbook says
    `./.venv/bin/python scripts/fetch_transcripts.py`, and the venv's bin/ is NOT on
    PATH in that form — a bare "yt-dlp" then dies with a confusing ENOENT."""
    local = Path(sys.executable).parent / "yt-dlp"
    return str(local) if local.is_file() else "yt-dlp"


# All three tabs, deliberately:
#   * The UU uploads playlist LOOKS like the one-stop list and is what you'd reach for
#     first — but yt-dlp returns exactly 100 entries for it and stops, silently. A fetch
#     built on it reports success having seen only the newest 100 per channel.
#   * /videos alone misses Shorts, and 45% of the base corpus is <=60s. Dropping Shorts
#     would quietly halve the refresh.
# Measured on @founderhq: /videos 3,092 + /shorts 3,982 + /streams 214.
_TABS = ("videos", "shorts", "streams")


def list_via_ytdlp(channel_id: str, known: set, log=print) -> List[str]:
    """Every upload id across all three tabs, flat and newest-first.

    Flat mode carries id + title only — upload_date/duration/view_count come back "NA" —
    so date filtering happens later, per video, from metadata. The full tab is listed
    (never --playlist-end capped): the index membership is what bounds the work, and a
    cap is exactly how the UU-playlist trap hides.
    """
    ids: List[str] = []
    for tab in _TABS:
        url = f"https://www.youtube.com/channel/{channel_id}/{tab}"
        p = subprocess.run([_ytdlp_bin(), "--flat-playlist", "--print", "%(id)s", url],
                           capture_output=True, text=True, timeout=3600)
        if p.returncode != 0:
            # A channel legitimately may not have a /streams or /shorts tab.
            if "does not have" in p.stderr or "Not Found" in p.stderr:
                log(f"      {tab}: absent")
                continue
            raise RuntimeError(f"yt-dlp listing failed ({tab}): {p.stderr[:300]}")
        got = [x.strip() for x in p.stdout.splitlines() if x.strip()]
        if len(got) == 100:
            # The UU-playlist truncation signature. Loud, because the failure mode is a
            # successful-looking run that quietly indexed a fraction of the gap.
            log(f"      WARNING {tab}: exactly 100 ids — suspected silent truncation")
        log(f"      {tab}: {len(got)}")
        ids.extend(got)
    uniq = list(dict.fromkeys(ids))
    fresh = [i for i in uniq if i not in known]
    log(f"    {CHANNELS[channel_id]}: {len(uniq)} uploads, {len(fresh)} not yet indexed")
    return fresh


def meta_via_api(key: str, vids: List[str]) -> Dict[str, dict]:
    out: Dict[str, dict] = {}
    for i in range(0, len(vids), 50):
        chunk = vids[i:i + 50]
        q = {"part": "snippet,contentDetails,statistics", "id": ",".join(chunk), "key": key}
        d = _get_json(f"{API}/videos?{urllib.parse.urlencode(q)}")
        for it in d.get("items", []):
            sn, cd = it.get("snippet", {}), it.get("contentDetails", {})
            out[it["id"]] = {
                "title": sn.get("title") or "",
                "upload_date": (sn.get("publishedAt") or "")[:10].replace("-", ""),
                "duration_sec": _iso_duration_seconds(cd.get("duration") or ""),
                "views": int((it.get("statistics") or {}).get("viewCount") or 0),
            }
    return out


def meta_via_ytdlp(vids: List[str], batch: int = 40, log=print,
                   on_batch=None) -> Dict[str, dict]:
    """Metadata for many videos, batched.

    player_client=android is REQUIRED: the default web client fails these videos with
    "The page needs to be reloaded" (YouTube's SABR rollout). The android client emits a
    PO-Token warning, but that only concerns media formats — the metadata we want comes
    back fine. %(title)j is JSON-escaped so a title containing a tab or newline cannot
    desync the parse.
    """
    out: Dict[str, dict] = {}
    for i in range(0, len(vids), batch):
        chunk = vids[i:i + batch]
        p = subprocess.run(
            [_ytdlp_bin(), "--skip-download", "--ignore-errors",
             "--extractor-args", "youtube:player_client=android",
             "--print", "%(id)s\t%(upload_date)s\t%(duration)s\t%(view_count)s\t%(title)j",
             *[f"https://www.youtube.com/watch?v={v}" for v in chunk]],
            capture_output=True, text=True, timeout=1800)
        before = len(out)
        for line in p.stdout.splitlines():
            parts = line.split("\t")
            if len(parts) < 5:
                continue
            vid, ud, dur, views, title_j = parts[0], parts[1], parts[2], parts[3], parts[4]
            try:
                title = json.loads(title_j)
            except json.JSONDecodeError:
                title = title_j
            out[vid] = {
                "title": title if isinstance(title, str) else "",
                "upload_date": index_store.normalize_upload_date(ud),
                "duration_sec": int(dur) if dur.isdigit() else 0,
                "views": int(views) if views.isdigit() else 0,
            }
        if len(out) == before and p.returncode != 0:
            # --ignore-errors makes a non-zero exit normal when SOME videos are private,
            # so returncode alone is not the signal. Zero parsed rows for a whole batch
            # AND a non-zero exit is a total failure (yt-dlp broken/blocked) — raising
            # beats returning {} and reporting a clean "nothing to fetch".
            raise RuntimeError(
                f"yt-dlp metadata returned nothing for a batch of {len(chunk)} "
                f"(rc={p.returncode}): {p.stderr[:240]}")
        if on_batch:
            on_batch(out)          # persist incrementally — a Ctrl-C must not discard it
        log(f"    metadata {min(i + batch, len(vids))}/{len(vids)}")
    return out


# --------------------------------------------------------------------------- #
# Captions -> the corpus record shape
# --------------------------------------------------------------------------- #
class NoCaptions(Exception):
    """PERMANENT: this video has no English caption track. Skipping is correct."""


class TransientFetchError(Exception):
    """TEMPORARY: a network/rate-limit failure. Must be retried, never sealed over —
    see the coverage_through contract in main()."""


# youtube_transcript_api raises a different class per outcome. Only these three mean
# "there is genuinely nothing to fetch"; everything else (connection resets, 429s,
# IP blocks, parse hiccups) is transient and MUST NOT be recorded as a permanent skip.
_PERMANENT_CAPTION_ERRORS = (
    "TranscriptsDisabled", "NoTranscriptFound", "VideoUnavailable",
    "VideoUnplayable", "NotTranslatable",
)


def fetch_captions(vid: str, tries: int = 3, backoff: float = 3.0) -> Tuple[str, List[list]]:
    """(transcript, ts) for one video, in the base corpus's exact shape.

    Retries transient failures. A run fetches ~1000 videos over hours from a laptop, so
    a connection reset is near-certain; without retry it would be recorded as a skip,
    and a skip is forever (see main()'s coverage contract).
    """
    try:
        from youtube_transcript_api import YouTubeTranscriptApi  # noqa: PLC0415
    except ImportError as e:  # noqa: BLE001
        raise SystemExit(
            "youtube-transcript-api is required:\n"
            "    ./.venv/bin/pip install -r requirements-dev.txt") from e

    fetched = None
    delay = backoff
    for attempt in range(tries):
        try:
            fetched = YouTubeTranscriptApi().fetch(vid, languages=["en"])
            break
        except Exception as e:  # noqa: BLE001
            name = type(e).__name__
            if name in _PERMANENT_CAPTION_ERRORS:
                raise NoCaptions(f"{name}: {str(e)[:110]}") from e
            if attempt == tries - 1:
                raise TransientFetchError(f"{name}: {str(e)[:110]}") from e
            time.sleep(delay)
            delay *= 2

    parts: List[str] = []
    ts: List[list] = []
    cursor = 0
    for sn in fetched:
        # Collapse internal whitespace: caption lines carry newlines, and the corpus
        # transcript is single-space joined throughout (verified: the ONLY separator
        # between words across all 9,809 usable base records is a single space).
        text = " ".join((sn.text or "").split())
        if not text:
            continue
        ts.append([cursor, round(float(sn.start), 2)])
        parts.append(text)
        cursor += len(text) + 1        # +1 for the space this event's text is joined by
    if not parts:
        raise NoCaptions("empty caption track")
    return " ".join(parts), ts


def build_record(vid: str, meta: dict) -> dict:
    transcript, ts = fetch_captions(vid)
    return {
        "id": vid,
        "title": meta.get("title") or "",
        "duration_sec": meta.get("duration_sec") or "",
        "upload_date": meta.get("upload_date") or "",
        "views": meta.get("views") or 0,
        "url": f"https://www.youtube.com/watch?v={vid}",
        "transcript": transcript,
        "ts": ts,
    }


# --------------------------------------------------------------------------- #
# Shard writing
# --------------------------------------------------------------------------- #
def existing_vids(d: Path) -> set:
    """Every vid already in ANY committed shard — the fetcher's de-dup source of truth."""
    import gzip  # noqa: PLC0415
    out = set()
    for key in index_store.shard_keys(d):
        vf, _ = index_store.shard_files(key, d)
        if not vf.is_file():
            continue
        try:
            with gzip.open(vf, "rt", encoding="utf-8") as f:
                for line in f:
                    out.add(json.loads(line)[0])
        except (OSError, EOFError, json.JSONDecodeError) as e:
            raise SystemExit(
                f"cannot read committed shard {vf.name}: {type(e).__name__}: {e}\n"
                f"The index is unreadable, so the fetcher cannot tell what is already "
                f"indexed and would re-fetch or duplicate. Restore it "
                f"(git checkout -- data/title_index/) before retrying.") from e
    return out


def assert_shard_free(out_dir: Path, key: str) -> None:
    """Refuse an existing shard — called BEFORE any fetching.

    Shards are immutable. Checking this only at write time meant a same-day re-run
    fetched for hours and *then* died.
    """
    vf, pf = index_store.shard_files(key, out_dir)
    if vf.exists() or pf.exists():
        raise SystemExit(
            f"shard '{key}' already exists ({vf.name}).\n"
            f"Shards are immutable. To add material on top of it, pick a new key:\n"
            f"    --shard {key}b\n"
            f"(videos already in that shard are seen as indexed, so the new run only "
            f"fetches what it is actually missing.)")


def write_shard(records: List[dict], out_dir: Path, key: str,
                coverage_through: str, log=print,
                provenance: Optional[dict] = None) -> dict:
    """Segment records through the SHARED builder and write the shard + meta.

    `provenance` replaces the default fetched_from claim in the shard's meta entry —
    the import path (scripts/import_transcript_backfill.py) passes where the material
    actually came from, so the meta never transits through a false "fetched from the
    three channels" state. One writer, one meta write.
    """
    import gzip  # noqa: PLC0415

    assert_shard_free(out_dir, key)
    vf, pf = index_store.shard_files(key, out_dir)

    n_pass = n_vid = garbled = 0
    with gzip.open(pf, "wt", encoding="utf-8", compresslevel=9) as pfh, \
            gzip.open(vf, "wt", encoding="utf-8", compresslevel=9) as vfh:
        for rec in records:
            rows, g = passage_rows(rec)
            garbled += g
            if not rows:
                continue
            vfh.write(json.dumps(video_row(rec), ensure_ascii=False) + "\n")
            for r in rows:
                pfh.write(json.dumps(r, ensure_ascii=False) + "\n")
                n_pass += 1
            n_vid += 1

    if n_vid == 0:   # never commit an empty shard — it only muddies the fingerprint
        pf.unlink(missing_ok=True)
        vf.unlink(missing_ok=True)
        log("  no videos yielded passages — no shard written")
        return {"videos": 0, "passages": 0}

    meta_path = out_dir / "index_meta.json"
    meta = json.loads(meta_path.read_text()) if meta_path.is_file() else {}
    shards = meta.setdefault("shards", {})
    entry = {"coverage_through": coverage_through, "videos": n_vid, "passages": n_pass}
    entry.update(provenance if provenance is not None
                 else {"fetched_from": sorted(CHANNELS.values())})
    shards[key] = entry
    meta["coverage_through"] = coverage_through          # the index now reaches this far
    meta["videos"] = int(meta.get("videos") or 0) + n_vid
    meta["passages"] = int(meta.get("passages") or 0) + n_pass
    # Atomic: a kill mid-write must never leave a torn index_meta.json — the boot
    # merge (scripts/seed_title_index_volume.py) treats an unreadable volume meta as
    # "volume shards unclaimed", and the coverage machinery reads this file on every
    # receipt. tmp + os.replace, same discipline as the FTS cache install.
    tmp = meta_path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(meta, indent=1) + "\n")
    os.replace(tmp, meta_path)
    index_store.reset_cache()
    log(f"  shard {key}: {n_vid} videos / {n_pass} passages "
        f"({garbled} garbled passages dropped)")
    return {"videos": n_vid, "passages": n_pass, "garbled": garbled}


def write_fetch_skip_log(records: List[dict], skip_path: Path, out_dir: Path,
                         shard_key: str) -> Tuple[dict, int]:
    """COMMITTED skip log for a fetch run, same convention as the import path
    (docs/INDEX-REFRESH.md, "Backfill import"). Returns (provenance, n_landed) for
    write_shard and the caller's landed-count reconciliation.

    The var/ skip file is RESUME STATE and dies with the laptop, but the PERMANENT
    class it records is the worklist for any future authenticated-access pass —
    that permanence must not depend on which door the material came through.
    ONLY genuinely permanent classes are committed:
      * no_captions — youtube_transcript_api's typed permanent outcomes, retried 3x;
      * no_passages — the builder's deterministic junk floor.
    no_metadata / no_upload_date deliberately STAY in var/: a metadata miss is one
    absent line in an --ignore-errors yt-dlp batch (unretried, often a blip), and
    the next weekly run re-lists and usually lands the video — committing it as
    "restricted" would let the index simultaneously contain a video and assert it
    was permanently skipped, the exact contradiction the import gate refuses.

    Written BEFORE write_shard (whose shard+meta write is the committing act), so
    a crash leaves a stray json and an untouched index. When a run has zero
    permanent skips, no file is written and the meta entry names none.
    """
    landed = {r["id"] for r in records if passage_rows(r)[0]}
    no_passages = [{"id": r["id"], "title": r.get("title"),
                    "upload_date": index_store.normalize_upload_date(r.get("upload_date"))}
                   for r in records if r["id"] not in landed]
    caption_skips: List[dict] = []
    if skip_path.is_file():
        with skip_path.open() as sf_in:
            for line in sf_in:
                try:
                    entry = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if entry.get("reason") == "no_captions":
                    caption_skips.append(entry)
    provenance = {"fetched_from": sorted(CHANNELS.values())}
    if caption_skips or no_passages:
        skip_log = out_dir / f"skips-{shard_key}.json"
        skip_log.write_text(json.dumps({
            "note": ("RESOLVED skips — permanent classes, not pending fetches; "
                     "coverage_through advances past them. Enumerated for a future "
                     "authenticated-access pass."),
            "caption_skips": caption_skips,
            "no_passages": no_passages,
        }, indent=1) + "\n")
        provenance["skip_log"] = skip_log.name
        provenance["resolved_skips"] = {"caption_skips": len(caption_skips),
                                        "no_passages": len(no_passages)}
    return provenance, len(landed)


# --------------------------------------------------------------------------- #
# Main
# --------------------------------------------------------------------------- #
def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--since", help="YYYY-MM-DD; default = index coverage_through")
    ap.add_argument("--shard", help="shard key; default = today (YYYYMMDD)")
    ap.add_argument("--out", default=str(index_store.index_dir()))
    ap.add_argument("--source", choices=("api", "yt-dlp"), default=None,
                    help="default: api when YOUTUBE_API_KEY is set, else yt-dlp")
    ap.add_argument("--sleep", type=float, default=1.0,
                    help="seconds between caption fetches (be polite)")
    ap.add_argument("--limit", type=int, default=0, help="cap videos fetched (testing)")
    ap.add_argument("--dry-run", action="store_true",
                    help="report the gap and exit; fetch nothing")
    args = ap.parse_args()

    out_dir = Path(args.out)
    index_store.reset_cache()
    since = (args.since or index_store.coverage_through(out_dir)).replace("-", "")
    today = datetime.now(timezone.utc).strftime("%Y%m%d")
    # Shard key = the refresh DATE, not a quarter: a quarter shard would have to be
    # rewritten by the next refresh inside that same quarter, and shards are immutable.
    # Date keys sort chronologically and every refresh owns a fresh file.
    shard_key = args.shard or today
    coverage = f"{today[:4]}-{today[4:6]}-{today[6:]}"

    key = (os.environ.get("YOUTUBE_API_KEY") or "").strip()
    source = args.source or ("api" if key else "yt-dlp")
    if source == "api" and not key:
        print("--source api needs YOUTUBE_API_KEY (it is currently empty/unset).",
              file=sys.stderr)
        return 2

    print(f"index dir       : {out_dir}")
    print(f"coverage_through: {index_store.coverage_through(out_dir)}  ->  {coverage}")
    print(f"since           : {since}   source: {source}   shard: {shard_key}")

    # Refuse an occupied shard NOW, not after hours of fetching.
    if not args.dry_run:
        assert_shard_free(out_dir, shard_key)

    known = existing_vids(out_dir)
    print(f"already indexed : {len(known):,} videos")

    print("listing channels:")
    candidates: List[str] = []
    for cid in CHANNELS:
        try:
            got = (list_via_api(key, cid, since) if source == "api"
                   else list_via_ytdlp(cid, known))
        except Exception as e:  # noqa: BLE001
            print(f"    {CHANNELS[cid]}: LISTING FAILED — {e}", file=sys.stderr)
            return 3
        candidates.extend(got)

    todo = [v for v in dict.fromkeys(candidates) if v not in known]
    print(f"new videos       : {len(todo):,}")
    if args.limit:
        # Caps CANDIDATES (the newest first), not fetchable videos — the date filter
        # runs later. In practice the listing head is the newest material, so this is
        # what you want for a smoke test; the message below covers the other case.
        todo = todo[:args.limit]
        print(f"  (limited to {len(todo)} candidates — newest first)")
    if not todo:
        print("nothing to fetch — index already current")
        return 0
    if args.dry_run:
        print("dry run — nothing fetched")
        return 0

    # Resumable: records land in var/ (gitignored) as we go, so an interrupted run
    # (or a rate-limit wall) resumes without re-fetching what already succeeded.
    # Scoped by (index dir, shard key), not shard key alone: the key defaults to today,
    # so two runs on one day against DIFFERENT --out dirs would otherwise share state and
    # replay each other's records into the wrong index.
    state_dir = ROOT / "var" / "index_refresh"
    state_dir.mkdir(parents=True, exist_ok=True)
    scope = hashlib.sha256(str(out_dir.resolve()).encode()).hexdigest()[:8]
    rec_path = state_dir / f"records-{shard_key}-{scope}.jsonl"
    skip_path = state_dir / f"skipped-{shard_key}-{scope}.jsonl"
    done: Dict[str, dict] = {}
    if rec_path.is_file():
        with rec_path.open() as f:
            for line in f:
                try:
                    r = json.loads(line)
                    done[r["id"]] = r
                except json.JSONDecodeError:
                    continue          # a torn last line from a hard kill; refetch it
        print(f"resuming        : {len(done):,} already fetched")
    skipped_ids = set()
    if skip_path.is_file():
        with skip_path.open() as f:
            for line in f:
                try:
                    skipped_ids.add(json.loads(line)["id"])
                except json.JSONDecodeError:
                    continue

    pending = [v for v in todo if v not in done and v not in skipped_ids]

    # Metadata FIRST, for everything, cached to disk. Two reasons it is not folded into
    # the caption loop: it is the only way to learn a video's date (the flat listing has
    # none), and most unindexed ids are pre-cutoff gaps the base crawl missed — knowing
    # dates up front means we skip them before paying for a caption fetch.
    meta_path = state_dir / f"meta-{shard_key}-{scope}.json"
    metas: Dict[str, dict] = {}
    if meta_path.is_file():
        try:
            metas = json.loads(meta_path.read_text())
        except json.JSONDecodeError:
            metas = {}
    need_meta = [v for v in pending if v not in metas]
    if need_meta:
        print(f"fetching metadata for {len(need_meta):,} "
              f"({len(metas):,} cached)…")

        def _persist(partial: Dict[str, dict]) -> None:
            # After EVERY batch: this is ~25 subprocess calls / tens of minutes over a
            # full gap, and a Ctrl-C used to discard all of it.
            merged = dict(metas)
            merged.update(partial)
            meta_path.write_text(json.dumps(merged))

        try:
            if source == "api":
                metas.update(meta_via_api(key, need_meta))
            else:
                metas.update(meta_via_ytdlp(need_meta, on_batch=_persist))
        finally:
            meta_path.write_text(json.dumps(metas))

    in_window, no_meta, undated, older = [], [], [], []
    for v in pending:
        m = metas.get(v)
        if not m:
            no_meta.append(v)
            continue
        ud = index_store.normalize_upload_date(m.get("upload_date"))
        if not ud:
            undated.append(v)      # counted and logged, never absorbed into "older"
        elif ud >= since:
            in_window.append(v)
        else:
            older.append(v)
    print(f"in window (>= {since}): {len(in_window):,}   older: {len(older):,}   "
          f"undated: {len(undated):,}   no metadata: {len(no_meta):,}")
    if undated or no_meta:
        with skip_path.open("a") as sf:
            for v in undated:
                sf.write(json.dumps({"id": v, "reason": "no_upload_date",
                                     "title": (metas.get(v) or {}).get("title")}) + "\n")
            for v in no_meta:
                sf.write(json.dumps({"id": v, "reason": "no_metadata"}) + "\n")
        print(f"  (logged to {skip_path.name} — undated videos are NOT indexed)")
    if args.limit and not in_window:
        print("  NOTE: every --limit'd candidate was outside the window. Raise --limit "
              "or pass --since.")
    pending = in_window

    print(f"fetching captions for {len(pending):,} (~{args.sleep}s apart)…")
    fetched = no_caps = 0
    unresolved: Dict[str, str] = {}      # vid -> upload_date, for the coverage contract
    with rec_path.open("a") as rf, skip_path.open("a") as sf:
        for i, vid in enumerate(pending, 1):
            meta = metas.get(vid) or {}
            ud = index_store.normalize_upload_date(meta.get("upload_date"))
            try:
                rec = build_record(vid, meta)
            except NoCaptions as e:
                # PERMANENT and expected — no captions exist. Recording it as a skip is
                # honest, and coverage may advance past it.
                sf.write(json.dumps({"id": vid, "reason": "no_captions", "detail": str(e),
                                     "upload_date": ud, "title": meta.get("title")}) + "\n")
                sf.flush()
                no_caps += 1
                continue
            except Exception as e:  # noqa: BLE001 — TransientFetchError and anything unforeseen
                # TRANSIENT. NOT written to the skip file: skips are excluded on resume,
                # so recording a network blip there would retire the video forever.
                # It stays unresolved, which holds coverage back (see below).
                unresolved[vid] = ud
                print(f"  ! {vid} transient: {type(e).__name__}: {str(e)[:70]}")
                continue
            done[vid] = rec
            rf.write(json.dumps(rec, ensure_ascii=False) + "\n")
            rf.flush()               # flush per record: a kill costs one video, not all
            fetched += 1
            if i % 25 == 0 or i == len(pending):
                print(f"  {i}/{len(pending)}  fetched={fetched} "
                      f"no-captions={no_caps} unresolved={len(unresolved)}")
            time.sleep(args.sleep)

    # EVERY record fetched under this shard key, not just those still in `todo`. todo is
    # rebuilt from a live listing each run, so a video published between an interrupt and
    # the resume shifts it — filtering by todo silently dropped already-fetched records
    # from the shard while still reporting them as fetched.
    records = sorted(done.values(),
                     key=lambda r: index_store.normalize_upload_date(r.get("upload_date")))
    print(f"\nfetched {len(records):,} records; {no_caps} had no captions "
          f"(see {skip_path.relative_to(ROOT)})")
    if not records:
        print("nothing to write")
        return 0

    # THE COVERAGE CONTRACT.
    # coverage_through says "everything up to this date is IN the index". Stamping it
    # with today's date regardless of what actually landed is the one unrecoverable
    # mistake here: `since` derives from coverage_through, so anything missed inside the
    # window is silently re-classified as "older" on the next run and never fetched
    # again. So we only ever claim up to the day BEFORE the earliest unresolved video.
    coverage = f"{today[:4]}-{today[4:6]}-{today[6:]}"
    if args.limit:
        # A --limit run is partial BY CONSTRUCTION — it truncates candidates before their
        # dates are even known, so we cannot say which in-window videos were left behind
        # or hold coverage behind the earliest of them. Never advance the claim.
        coverage = index_store.coverage_through(out_dir)
        print(f"\n  --limit was used: this fetch is partial by construction, so "
              f"coverage_through stays at {coverage}.")
        print("  (A shard written this way is for testing. Don't commit it as a refresh.)")
    elif unresolved:
        earliest = min((d for d in unresolved.values() if d), default="")
        if earliest:
            claim = _day_before(earliest)
            print(f"\n  WARNING: {len(unresolved)} video(s) failed transiently.")
            print(f"  Holding coverage_through at {claim} (the day before the earliest "
                  f"unresolved video) instead of {coverage},")
            print(f"  so the next run re-fetches them rather than sealing them out.")
            coverage = min(coverage, claim)
        else:
            print(f"\n  WARNING: {len(unresolved)} video(s) failed transiently with no "
                  f"known date; NOT advancing coverage_through.")
            coverage = index_store.coverage_through(out_dir)
        for vid, d in list(unresolved.items())[:5]:
            print(f"    unresolved: {vid} ({d or 'undated'})")

    if args.limit:
        # A --limit shard is a smoke test built from a truncated candidate list; a
        # committed skip log would assert RESOLVED skips for a window the run never
        # evaluated (and coverage does not advance). No skip log, plain provenance.
        provenance, n_landed = {"fetched_from": sorted(CHANNELS.values())}, -1
    else:
        provenance, n_landed = write_fetch_skip_log(records, skip_path, out_dir,
                                                    shard_key)

    stats = write_shard(records, out_dir, shard_key, coverage, provenance=provenance)
    if not stats["videos"]:
        # write_shard already said why. Do NOT also print a success line — an operator
        # reading the tail would see "wrote shard" over a run that wrote nothing.
        (out_dir / f"skips-{shard_key}.json").unlink(missing_ok=True)
        return 1
    if n_landed >= 0 and stats["videos"] != n_landed:
        # Deterministic segmentation makes this unreachable; if it fires, the skip
        # log's no_passages enumeration disagrees with the shard — same guard as
        # apply_import's. Loud, and do not let the runbook line below say "commit".
        print(f"  WARNING: shard wrote {stats['videos']} videos but the skip log's "
              f"landed count is {n_landed} — DO NOT COMMIT until reconciled.",
              file=sys.stderr)
        return 1
    print(f"\nwrote shard '{shard_key}' -> {out_dir}")
    print(f"  coverage_through now: {coverage}")
    print(f"  fingerprint now: {index_store.fingerprint(out_dir)}")
    if unresolved:
        print(f"  {len(unresolved)} unresolved — re-run to pick them up BEFORE committing.")
    # Name the WHOLE committed unit: the meta entry may reference skips-<key>.json,
    # and shard_health fails the deploy loudly if a named sidecar is missing — an
    # operator committing only what an older message named would brick the boot.
    print("\nNext: commit data/title_index/ (shard pair + index_meta.json + any "
          "skips-<key>.json TOGETHER), push, and let the deploy rebuild."
          "\n      See docs/INDEX-REFRESH.md.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

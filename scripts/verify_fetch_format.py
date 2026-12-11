#!/usr/bin/env python3
"""Prove the fetcher reproduces the base corpus's record shape — the load-bearing risk.

    ./.venv/bin/python scripts/verify_fetch_format.py --corpus ~/Downloads/Downloads/founderhq_transcripts_with_timestamps.json

Fetches videos that ALREADY exist in the base corpus and compares. Two checks, because
they answer different questions:

  STRUCTURE (must pass, always): is `ts` the contract the builder relies on? Offsets
      monotonic, landing on word boundaries of the emitted transcript, in range, first at
      0, seconds monotonic. A violation here silently mistimes every receipt link.

  CONVERGENCE (informational): does our text agree with the base record? NOT byte-for-byte
      — it cannot be. The base stored YouTube's raw ROLLING caption windows (every line
      emitted twice, partial then cumulative), which build_title_index._dedup_tokens exists
      to collapse; youtube-transcript-api returns them pre-collapsed. So we compare
      dedup(base) against ours, which is the state the passages are actually cut from.
      Expect ~0.95+; the residual is '&gt;&gt;' vs '>>' (html.unescape settles it in
      _clean_text) and YouTube re-transcribing since the 2026-03-31 crawl.

Read-only. Needs a residential IP.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from difflib import SequenceMatcher
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from scripts.build_title_index import _dedup_tokens  # noqa: E402
from scripts.fetch_transcripts import NoCaptions, fetch_captions  # noqa: E402

WORD = re.compile(r"\S+")


def check_structure(transcript: str, ts: list) -> list:
    """Every invariant the builder's _seconds_at() bisect depends on. [] == pass."""
    fails = []
    if not ts:
        return ["ts is empty"]
    offs = [p[0] for p in ts]
    secs = [p[1] for p in ts]
    if offs[0] != 0:
        fails.append(f"first offset is {offs[0]}, expected 0")
    if any(offs[i] > offs[i + 1] for i in range(len(offs) - 1)):
        fails.append("offsets not monotonic")
    if any(secs[i] > secs[i + 1] for i in range(len(secs) - 1)):
        fails.append("seconds not monotonic")
    if any(o < 0 or o > len(transcript) for o in offs):
        fails.append("offset out of range")
    word_starts = {m.start() for m in WORD.finditer(transcript)}
    stray = [o for o in offs if o not in word_starts and o != len(transcript)]
    if stray:
        # This is the base corpus's ~34-record drift bug (cumulative off-by-N landing
        # mid-word). Ours computes offsets against the string it emits, so it cannot.
        fails.append(f"{len(stray)} offsets land mid-word (e.g. {stray[:3]})")
    if not all(isinstance(o, int) for o in offs):
        fails.append("offsets must be int")
    if not all(isinstance(s, float) for s in secs):
        fails.append("seconds must be float")
    return fails


def norm_words(s: str) -> list:
    return re.findall(r"[a-z0-9']+", s.lower())


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--corpus", required=True)
    ap.add_argument("--n", type=int, default=5, help="how many corpus videos to re-fetch")
    ap.add_argument("--vids", nargs="*", default=None)
    args = ap.parse_args()

    corpus = {r["id"]: r for r in json.load(open(args.corpus))}
    if args.vids:
        vids = args.vids
    else:
        # Prefer the unpunctuated (raw-ASR) class — 80% of the corpus and the one whose
        # rolling duplication makes the dedup convergence claim falsifiable.
        vids = []
        for r in corpus.values():
            t = r.get("transcript") or ""
            if len(t) < 600 or not r.get("ts"):
                continue
            if sum(t.count(c) for c in ".,?!") / max(len(t.split()), 1) < 0.005:
                vids.append(r["id"])
            if len(vids) >= args.n:
                break

    struct_fail = conv = 0
    for vid in vids:
        base = corpus.get(vid)
        if not base:
            print(f"{vid}: not in corpus — skipped")
            continue
        try:
            transcript, ts = fetch_captions(vid)
        except NoCaptions as e:
            print(f"{vid}: NO CAPTIONS ({e}) — skipped")
            continue

        fails = check_structure(transcript, ts)
        dedup_base = " ".join(_dedup_tokens(base["transcript"])[0])
        ratio = SequenceMatcher(None, norm_words(dedup_base), norm_words(transcript)).ratio()
        ok = "PASS" if not fails else "FAIL"
        if fails:
            struct_fail += 1
        if ratio >= 0.90:
            conv += 1
        print(f"\n=== {vid} ===")
        print(f"  STRUCTURE   : {ok}" + ("" if not fails else "  -> " + "; ".join(fails)))
        print(f"  CONVERGENCE : {ratio:.4f} word-similarity vs dedup(base)")
        print(f"  base raw {len(base['transcript']):>7} chars / {len(base['ts']):>5} ts")
        print(f"  dedup(base) {len(dedup_base):>6} chars")
        print(f"  ours        {len(transcript):>6} chars / {len(ts):>5} ts")

    n = len([v for v in vids if v in corpus])
    print(f"\n{'='*58}\nSTRUCTURE : {n - struct_fail}/{n} pass  (must be all)")
    print(f"CONVERGENCE: {conv}/{n} at >=0.90 word-similarity vs dedup(base)")
    return 1 if struct_fail else 0


if __name__ == "__main__":
    raise SystemExit(main())

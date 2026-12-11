#!/usr/bin/env python3
"""Import a PREPARED transcript backfill (a Drive drop: records jsonl + manifest)
as a new, immutable shard under data/title_index/.

    ./.venv/bin/python scripts/import_transcript_backfill.py \
        --jsonl ~/Downloads/transcripts-2026-07-17.jsonl \
        --manifest ~/Downloads/manifest-2026-07-17.json \
        [--expect-sha256 HEX] [--converge-records var/index_refresh/records-*.jsonl] \
        [--apply]

This is the OTHER way material enters the index. scripts/fetch_transcripts.py fetches
captions itself (laptop, residential IP); this script ingests records somebody else
fetched — the weekly Drive drop — through the pinned record contract
(scripts/verify_fetch_format.check_structure), then through the SAME shard writer, so
an imported shard is indistinguishable from a fetched one downstream. Dry-run by
default: without --apply it validates, reports, and writes NOTHING.

THE GATE (all of it, before any write; every failure is a named refusal, never a
traceback — a malformed payload is a report, not a crash):
  * SHA-256 of the jsonl must equal the manifest's output_sha256 (and --expect-sha256
    when given — pass it when the hash was communicated out-of-band, so a tampered
    manifest can't vouch for a tampered payload).
  * Every record must carry EXACTLY the contract fields (id,title,duration_sec,
    upload_date,views,url,transcript,ts) plus channel_id, and pass the pinned ts
    invariants — a violation silently mistimes every receipt link, which is why this
    is a refusal and not a warning. Integral ts seconds are coerced to float on load
    (a non-Python producer legally serializes 5.0 as 5).
  * THE COVERAGE CONTRACT, importer's side. coverage_through says "everything up to
    this date is IN the index", so:
      - the manifest window must be CONTIGUOUS with current coverage (start no later
        than the day after coverage_through) — a window starting past the boundary
        would seal the intervening gap forever;
      - records must lie inside the manifest's DECLARED range [start, end], and end
        must not trail run_date by more than it claims — material outside the
        inventoried window was never assessed for skips;
      - skip reasons must be PERMANENT classes (no caption track / restricted).
        A transient reason (fetch_error, timeout...) means the producer is asking us
        to seal over fetchable videos — refused, loudly. This mirrors the fetcher's
        transient-vs-permanent discrimination (unresolved videos hold coverage back).
  * Records already in committed shards are DROPPED and logged, not refused: the
    fetcher's boundary convention is inclusive re-fetch (dedup by id), and a weekly
    drop built with since = coverage_through legitimately overlaps the boundary day.
  * Optional convergence (--converge-records): any id also present in a local fetcher
    records file (e.g. the run an IP block cut short) must agree at >= 0.95
    word-similarity AFTER the builder's dedup. autojunk is disabled — the default
    silently zeroes the ratio on long transcripts with scattered diffs (measured
    0.0959 vs 0.9499 on a 95%-identical pair); quick_ratio() prefilters so only
    near-bar pairs pay the quadratic cost.

WHAT --apply WRITES, in crash-safe order (sidecars first; the shard + meta write is
the LAST act, so an interrupted run leaves stray sidecar files and an unchanged index
rather than a live shard with missing provenance):
  1. channels-<key>.json — vid -> channel_id for the videos that actually land. The
     shard row schema ([vid,title,upload_date]) predates channel_id and
     index_store.build_fts unpacks it STRICTLY; nothing at runtime consumes
     channel_id yet, so it is preserved in a sidecar rather than widening a row
     format three live surfaces load. If a consumer ever materializes, promote it
     deliberately (bump INDEX_VERSION, extend build_fts) instead of letting two row
     shapes coexist by accident. shard_health() verifies the sidecar exists whenever
     the meta names it.
  2. skips-<key>.json — the manifest's caption-skips and restricted ids (RESOLVED:
     permanent classes, not pending fetches, so coverage_through advances past them
     honestly — same rule the fetcher applies to caption-less videos), plus records
     the junk filter dropped and records dropped as already-indexed. Enumerated (not
     just counted) so a future authenticated-access pass has a worklist.
  3. passages-<key>.jsonl.gz + videos-<key>.jsonl.gz + index_meta.json via
     fetch_transcripts.write_shard with a provenance dict — the one shard path, one
     meta write, no post-patching.

Read-only against everything external. Writes only under --out (default
data/title_index/). See docs/INDEX-REFRESH.md ("Backfill import").
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
from datetime import datetime
from difflib import SequenceMatcher
from pathlib import Path
from typing import Dict, List, Optional, Tuple

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from matcher.trend_corpus import index_store  # noqa: E402
from scripts.build_title_index import _dedup_tokens, passage_rows  # noqa: E402
from scripts.fetch_transcripts import _day_before, existing_vids, write_shard  # noqa: E402
from scripts.verify_fetch_format import check_structure, norm_words  # noqa: E402

CONTRACT_FIELDS = {"id", "title", "duration_sec", "upload_date", "views", "url",
                   "transcript", "ts"}
RECORD_FIELDS = CONTRACT_FIELDS | {"channel_id"}
CONVERGENCE_BAR = 0.95
MAX_FAIL_LINES = 12          # display cap only — validate() always returns everything

# The ONLY skip classes coverage may advance past. Anything else (fetch_error,
# timeout, rate_limited, ...) is transient: sealing over it retires fetchable videos
# forever, the exact mistake the fetcher's unresolved-video holdback exists to prevent.
PERMANENT_SKIP_REASONS = {"no_english_caption_track", "no_captions",
                          "empty_caption_track"}
PERMANENT_ERROR_REASONS = {"metadata_unavailable"}


def sha256_file(p: Path) -> str:
    h = hashlib.sha256()
    with p.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


_ISO_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _compact_date(raw, what: str, fails: List[str]) -> str:
    """Manifest date -> canonical YYYYMMDD with a real day, else a named refusal.

    The manifest contract requires ISO 'YYYY-MM-DD' — enforced HERE, not just
    normalized away. A compact run_date that slipped through used to be stamped
    verbatim into coverage_through, where '20260720' compares GREATER than every
    ISO date ('-' < '0') and silently bricks every coverage comparison (is_due,
    candidate selection, contiguity) with no alert. Drift refuses; it never bends.
    """
    s = raw if isinstance(raw, str) else ""
    if not _ISO_DATE.match(s):
        fails.append(f"{what} must be ISO YYYY-MM-DD, got: {raw!r}")
        return ""
    c = index_store.normalize_upload_date(s)
    if len(c) != 8 or c.endswith("00"):
        fails.append(f"{what} is not a full calendar date: {raw!r}")
        return ""
    try:
        datetime.strptime(s, "%Y-%m-%d")
    except ValueError:
        fails.append(f"{what} is not a real calendar date: {raw!r}")
        return ""
    return c


def check_manifest(manifest) -> List[str]:
    """Shape-validate the manifest deeply enough that validate() cannot crash on it."""
    fails: List[str] = []
    if not isinstance(manifest, dict):
        return ["manifest is not a JSON object"]
    for k in ("run_date", "date_range", "video_count", "output_sha256",
              "skips", "inventory_errors", "channels"):
        if k not in manifest:
            fails.append(f"manifest is missing required key: {k}")
    if fails:
        return fails
    if not isinstance(manifest["video_count"], int):
        fails.append("manifest video_count must be an int")
    if not isinstance(manifest["output_sha256"], str):
        fails.append("manifest output_sha256 must be a string")
    if not isinstance(manifest["date_range"], dict):
        fails.append("manifest date_range must be an object with start/end")
    else:
        _compact_date(manifest["date_range"].get("start"), "date_range.start", fails)
        _compact_date(manifest["date_range"].get("end"), "date_range.end", fails)
    _compact_date(manifest.get("run_date"), "run_date", fails)
    if not (isinstance(manifest["channels"], list) and manifest["channels"] and
            all(isinstance(c, dict) and isinstance(c.get("channel_id"), str)
                for c in manifest["channels"])):
        fails.append("manifest channels must be a non-empty list of "
                     "{channel_id, ...} objects")
    for list_key, allowed in (("skips", PERMANENT_SKIP_REASONS),
                              ("inventory_errors", PERMANENT_ERROR_REASONS)):
        items = manifest[list_key]
        if not isinstance(items, list) or \
                not all(isinstance(s, dict) and isinstance(s.get("id"), str)
                        for s in items):
            fails.append(f"manifest {list_key} must be a list of {{id, reason, ...}} "
                         f"objects")
            continue
        bad = sorted({str(s.get("reason")) for s in items} - allowed)
        if bad:
            fails.append(
                f"manifest {list_key} carries non-permanent reason(s) {bad} — "
                f"coverage may only advance past permanent classes "
                f"({sorted(allowed)}); a transient reason means fetchable videos "
                f"would be sealed out forever. Refusing the whole drop.")
    return fails


def _check_record(r, known_channels: set, start: str, end: str) -> List[str]:
    """Contract problems for ONE record. Type-guarded: malformed input is a named
    problem, never an exception — one bad record must not cost the whole report."""
    if not isinstance(r, dict):
        return ["record is not a JSON object"]
    got = set(r.keys())
    if got != RECORD_FIELDS:
        return [f"fields {sorted(got ^ RECORD_FIELDS)} unexpected/missing"]
    problems = []
    vid, t, ts, ud = r["id"], r["transcript"], r["ts"], r["upload_date"]
    if not (isinstance(vid, str) and vid):
        return [f"id must be a non-empty string, got {vid!r}"]
    if not isinstance(t, str):
        problems.append("transcript must be a string")
    if not (isinstance(ts, list) and
            all(isinstance(p, list) and len(p) == 2 for p in ts)):
        problems.append("ts must be a list of [offset, seconds] pairs")
    if problems:
        return problems
    problems += check_structure(t, ts)
    if "\n" in t or "  " in t or t != t.strip():
        problems.append("transcript violates single-space join convention")
    if r["url"] != f"https://www.youtube.com/watch?v={vid}":
        problems.append(f"url does not match id: {r['url']!r}")
    if not isinstance(ud, str) or index_store.normalize_upload_date(ud) != ud \
            or len(ud) != 8 or ud.endswith("00"):
        problems.append(f"upload_date not canonical compact with a real day: {ud!r}")
    elif not (start <= ud <= end):
        problems.append(f"upload_date {ud} outside the manifest's declared range "
                        f"[{start}, {end}] — material the inventory never assessed")
    if r["channel_id"] not in known_channels:
        problems.append(f"channel_id {r['channel_id']!r} not in manifest channels")
    if not isinstance(r["views"], int) or not isinstance(r["duration_sec"], int):
        problems.append("views/duration_sec must be int")
    elif r["duration_sec"] and ts and ts[-1][1] > r["duration_sec"] * 1.5 + 30:
        # ASR tails run a little past the metadata duration; a UNITS mistake
        # (milliseconds where seconds belong) blows straight through this bound.
        problems.append(f"last ts second {ts[-1][1]} vastly exceeds duration "
                        f"{r['duration_sec']} — wrong units?")
    return problems


def validate(records: List[dict], manifest: dict,
             out_dir: Path) -> Tuple[List[str], List[str]]:
    """(refusals, already_indexed_ids). Refusals block the import; already-indexed
    ids are dropped-and-logged by the caller (the fetcher's boundary convention is
    inclusive re-fetch, so a weekly drop legitimately overlaps the boundary day)."""
    fails: List[str] = []
    known_channels = {c["channel_id"] for c in manifest["channels"]}
    start = _compact_date(manifest["date_range"]["start"], "date_range.start", fails)
    end = _compact_date(manifest["date_range"]["end"], "date_range.end", fails)
    run_compact = _compact_date(manifest["run_date"], "run_date", fails)
    coverage_iso = index_store.coverage_through(out_dir)
    if fails:            # check_manifest already vouched; belt-and-braces
        return fails, []

    ids = [r.get("id") for r in records if isinstance(r, dict)]
    uniq = set(ids)
    if len(uniq) != len(ids):
        fails.append(f"duplicate ids in payload: {len(ids) - len(uniq)}")
    if len(records) != manifest["video_count"]:
        fails.append(f"record count {len(records)} != manifest video_count "
                     f"{manifest['video_count']}")

    skip_ids = {s["id"] for s in manifest["skips"]}
    err_ids = {e["id"] for e in manifest["inventory_errors"]}
    both = uniq & (skip_ids | err_ids)
    if both:
        fails.append(f"{len(both)} ids appear in BOTH the payload and a manifest skip "
                     f"list (e.g. {sorted(both)[:3]}) — the manifest contradicts itself")

    # THE COVERAGE CONTRACT, manifest-level.
    if run_compact <= coverage_iso.replace("-", ""):
        fails.append(f"manifest run_date {manifest['run_date']} does not advance "
                     f"coverage_through (currently {coverage_iso})")
    if not (start <= end <= run_compact):
        fails.append(f"manifest dates out of order: need start <= end <= run_date, "
                     f"got [{start}, {end}], run {run_compact}")
    if _day_before(start) > coverage_iso:
        fails.append(
            f"manifest window starts {manifest['date_range']['start']} but coverage "
            f"only reaches {coverage_iso} — importing would claim coverage through "
            f"{manifest['run_date']} over a gap the drop never inventoried. The "
            f"window must start no later than the day after coverage_through.")

    per_record: List[str] = []
    for r in records:
        problems = _check_record(r, known_channels, start, end)
        if problems:
            rid = r.get("id", "?") if isinstance(r, dict) else "?"
            per_record.append(f"record {rid}: " + "; ".join(problems))
    fails.extend(per_record)

    already = sorted(uniq & existing_vids(out_dir)) if not fails else []
    return fails, already


def converge(records: List[dict], ref_path: Path) -> dict:
    """Compare against an independent local fetch of the same videos.

    Returns {"overlap", "below": [(vid, ratio)...], "ref_records", "skipped_ref"}.
    The bar applies AFTER the builder's dedup, because that is the state passages
    are cut from — raw caption windows legitimately differ between fetch tools
    (rolling vs collapsed, NBSP vs space) while the indexed material is identical.

    autojunk=False throughout: difflib's default junks every token above 1%
    frequency once a sequence passes ~200 items, which collapses the ratio on long
    transcripts with ordinary scattered diffs (measured 0.0959 with autojunk vs
    0.9499 without on a 95%-identical pair). quick_ratio() — a cheap upper bound —
    prefilters, so only pairs near the bar pay the real comparison.
    """
    ref: Dict[str, dict] = {}
    skipped_ref = 0
    with ref_path.open() as f:
        for line in f:
            try:
                r = json.loads(line)
            except json.JSONDecodeError:
                continue          # a torn line in a resume file
            if isinstance(r, dict) and isinstance(r.get("id"), str) \
                    and isinstance(r.get("transcript"), str):
                ref[r["id"]] = r
            else:
                skipped_ref += 1
    by_id = {r["id"]: r for r in records}
    below = []
    overlap = sorted(set(ref) & set(by_id))
    for vid in overlap:
        a = norm_words(" ".join(_dedup_tokens(ref[vid]["transcript"])[0]))
        b = norm_words(" ".join(_dedup_tokens(by_id[vid]["transcript"])[0]))
        sm = SequenceMatcher(None, a, b, autojunk=False)
        if sm.quick_ratio() < CONVERGENCE_BAR:      # upper bound: guaranteed fail
            below.append((vid, round(sm.quick_ratio(), 4)))
            continue
        ratio = sm.ratio()
        if ratio < CONVERGENCE_BAR:
            below.append((vid, round(ratio, 4)))
    return {"overlap": len(overlap), "below": below,
            "ref_records": len(ref), "skipped_ref": skipped_ref}


def load_records(jsonl: Path) -> Tuple[List[dict], Optional[str]]:
    """(records, error). Integral ts seconds are coerced to float on the way in:
    a non-Python producer legally serializes 5.0 as 5, and the pinned contract
    (check_structure) wants float. Lossless, and confined to this one boundary."""
    records: List[dict] = []
    try:
        with jsonl.open(encoding="utf-8") as f:
            for n, line in enumerate(f, 1):
                try:
                    r = json.loads(line)
                except json.JSONDecodeError as e:
                    return [], f"line {n} is not valid JSON: {e}"
                if isinstance(r, dict) and isinstance(r.get("ts"), list):
                    for p in r["ts"]:
                        if isinstance(p, list) and len(p) == 2 and isinstance(p[1], int) \
                                and not isinstance(p[1], bool):
                            p[1] = float(p[1])
                records.append(r)
    except (UnicodeDecodeError, OSError) as e:
        # Invalid UTF-8 whose SHA still matches (the producer hashed the same bad
        # bytes) must be a REFUSAL, not a crash — a crash skips the refusal memo
        # and turns the scheduler into a download-and-die loop.
        return [], f"payload is not readable UTF-8 jsonl: {e}"
    return records, None


def apply_import(records: List[dict], already: List[str], manifest: dict,
                 digest: str, out_dir: Path, key: str, log=print) -> dict:
    """Write the shard + sidecars for an ALREADY-VALIDATED payload, in crash-safe
    order (sidecars first; write_shard's shard+meta write is the last, committing
    act). Takes the FULL record list plus the already-indexed ids and derives the
    eligible set itself — two callers each filtering their own copy is how an
    unfiltered list eventually reaches the shard writer.

    Returns {"ok", "committed", "videos", "passages", "no_passages", "error"}.
    `committed` is the recovery signal: False means nothing reached the index
    (safe to retry / treat as refusal); True with ok=False means the shard IS
    live but a post-commit consistency check failed — that is an operator alert,
    NOT a drop refusal, and the payload must still be treated as ingested.

    Callers (the CLI below, ingest/transcript_sweep.py) must have run
    check_manifest + validate first — this function trusts its input otherwise.
    """
    known = set(already)
    eligible = sorted((r for r in records if r["id"] not in known),
                      key=lambda r: r["upload_date"])
    if not eligible:
        return {"ok": False, "committed": False, "videos": 0, "passages": 0,
                "no_passages": 0, "error": "every record is already indexed"}

    # Segment ONCE ourselves to learn which records land — write_shard applies the
    # identical deterministic filter, so this is the same set it will write. Knowing
    # it up front lets the sidecars go down FIRST: a crash before write_shard leaves
    # only stray sidecar files and an untouched index (re-run safe) instead of a
    # live shard with missing provenance.
    landed = {r["id"] for r in eligible if passage_rows(r)[0]}
    dropped = [r for r in eligible if r["id"] not in landed]
    if not landed:
        return {"ok": False, "committed": False, "videos": 0, "passages": 0,
                "no_passages": len(dropped),
                "error": "no records yield passages — nothing to import"}

    sidecar = out_dir / f"channels-{key}.json"
    sidecar.write_text(json.dumps(
        {r["id"]: r["channel_id"] for r in eligible if r["id"] in landed},
        indent=0, sort_keys=True) + "\n")

    skip_log = out_dir / f"skips-{key}.json"
    skip_log.write_text(json.dumps({
        "note": ("RESOLVED skips — permanent classes, not pending fetches; "
                 "coverage_through advances past them. Enumerated for a future "
                 "authenticated-access pass."),
        "caption_skips": manifest["skips"],
        "restricted": manifest["inventory_errors"],
        "no_passages": [{"id": r["id"], "title": r["title"],
                         "upload_date": r["upload_date"]} for r in dropped],
        "already_indexed": already,
    }, indent=1) + "\n")

    provenance = {
        "source": "drive-backfill",
        "jsonl_sha256": digest,
        "manifest_run_date": manifest["run_date"],
        "drive_folder_id": (manifest.get("drive") or {}).get("folder_id"),
        "channels": sorted({r["channel_id"] for r in eligible if r["id"] in landed}),
        "channel_sidecar": sidecar.name,
        "skip_log": skip_log.name,
        "resolved_skips": {"caption_skips": len(manifest["skips"]),
                           "restricted": len(manifest["inventory_errors"]),
                           "no_passages": len(dropped),
                           "already_indexed": len(already)},
    }
    # Stamp coverage from the VALIDATED compact, reconstructed to ISO — never the
    # manifest's raw string. check_manifest enforces ISO, but this is the value
    # every coverage comparison in the system keys on; reconstruct, don't trust.
    rc = index_store.normalize_upload_date(manifest["run_date"])
    coverage_iso = f"{rc[:4]}-{rc[4:6]}-{rc[6:]}"
    stats = write_shard(eligible, out_dir, key, coverage_iso, log=log,
                        provenance=provenance)
    if not stats["videos"]:
        sidecar.unlink(missing_ok=True)
        skip_log.unlink(missing_ok=True)
        return {"ok": False, "committed": False, "videos": 0, "passages": 0,
                "no_passages": len(dropped), "error": "write_shard wrote nothing"}
    if stats["videos"] != len(landed):
        # Deterministic segmentation makes this unreachable; if it ever fires, the
        # sidecar and shard disagree and BOTH need eyes before committing.
        return {"ok": False, "committed": True, "videos": stats["videos"],
                "passages": stats["passages"], "no_passages": len(dropped),
                "error": f"shard wrote {stats['videos']} videos but the sidecar "
                         f"covers {len(landed)} — do not commit until reconciled"}
    problems = index_store.shard_health(out_dir)
    if problems:
        return {"ok": False, "committed": True, "videos": stats["videos"],
                "passages": stats["passages"], "no_passages": len(dropped),
                "error": "shard_health complains: " + "; ".join(problems)}
    return {"ok": True, "committed": True, "videos": stats["videos"],
            "passages": stats["passages"], "no_passages": len(dropped), "error": None}


def advance_coverage(out_dir: Path, run_date: str) -> str:
    """Advance coverage_through WITHOUT a shard — the all-known drop case: every
    record is already in committed shards (a laptop fetch banked them while its
    coverage stamp trailed), the manifest + permanent skips vouch for the window,
    so the claim 'everything through run_date is IN the index' is TRUE and holding
    the stamp back would loop the scheduler forever (is_due never clears, the next
    week's window fails contiguity). Atomic write; returns the new coverage.

    Only call after check_manifest + validate passed and the eligible set proved
    empty. No shard entry, no fingerprint move (there is no new material to
    rebuild for) — just the honest stamp.
    """
    rc = index_store.normalize_upload_date(run_date)
    coverage_iso = f"{rc[:4]}-{rc[4:6]}-{rc[6:]}"
    meta_path = out_dir / "index_meta.json"
    meta = json.loads(meta_path.read_text()) if meta_path.is_file() else {}
    if not (isinstance(meta.get("coverage_through"), str)
            and meta["coverage_through"] >= coverage_iso):
        meta["coverage_through"] = coverage_iso
        tmp = meta_path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(meta, indent=1) + "\n")
        os.replace(tmp, meta_path)
    index_store.reset_cache()
    return index_store.coverage_through(out_dir)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--jsonl", required=True)
    ap.add_argument("--manifest", required=True)
    ap.add_argument("--expect-sha256", default="",
                    help="out-of-band SHA-256 of the jsonl; must ALSO match")
    ap.add_argument("--converge-records", default="",
                    help="local fetcher records jsonl to cross-check overlapping ids")
    ap.add_argument("--shard", default="",
                    help="shard key; default = manifest run_date compact (YYYYMMDD)")
    ap.add_argument("--out", default=str(index_store.index_dir()))
    ap.add_argument("--apply", action="store_true",
                    help="write the shard; default is validate-and-report only")
    args = ap.parse_args()

    jsonl, out_dir = Path(args.jsonl).expanduser(), Path(args.out)
    try:
        manifest = json.loads(Path(args.manifest).expanduser().read_text())
    except (OSError, json.JSONDecodeError) as e:
        print(f"REFUSED: cannot read manifest: {e}", file=sys.stderr)
        return 1
    m_fails = check_manifest(manifest)
    if m_fails:
        print(f"REFUSED — manifest failed shape validation:", file=sys.stderr)
        for f_ in m_fails:
            print(f"  * {f_}", file=sys.stderr)
        return 1
    key = args.shard or manifest["run_date"].replace("-", "")
    index_store.reset_cache()

    # The cheap contradiction first: if the out-of-band pin and the manifest already
    # disagree, say so before hashing anything.
    if args.expect_sha256 and \
            args.expect_sha256.lower() != manifest["output_sha256"].lower():
        print(f"REFUSED: --expect-sha256 disagrees with manifest output_sha256 "
              f"BEFORE hashing — one of them is not describing this drop.",
              file=sys.stderr)
        return 1
    digest = sha256_file(jsonl)
    if digest != manifest["output_sha256"]:
        print(f"REFUSED: jsonl SHA-256 {digest} != manifest output_sha256 "
              f"{manifest['output_sha256']}", file=sys.stderr)
        return 1
    print(f"sha256          : {digest}  (manifest agrees"
          + (", out-of-band pin agrees)" if args.expect_sha256 else ")"))

    records, load_err = load_records(jsonl)
    if load_err:
        print(f"REFUSED: {load_err}", file=sys.stderr)
        return 1
    print(f"records         : {len(records):,}   shard key: {key}   out: {out_dir}")

    fails, already = validate(records, manifest, out_dir)
    if fails:
        print(f"\nREFUSED — {len(fails)} validation failure(s):", file=sys.stderr)
        for f_ in fails[:MAX_FAIL_LINES]:
            print(f"  * {f_}", file=sys.stderr)
        if len(fails) > MAX_FAIL_LINES:
            print(f"  ... and {len(fails) - MAX_FAIL_LINES} more", file=sys.stderr)
        return 1
    if already:
        # Dropped, not refused: the boundary day is inclusive by fetcher convention,
        # and first-shard-wins ownership makes a re-declared video harmless anyway.
        print(f"already indexed : {len(already)} record(s) dropped "
              f"(boundary-day overlap is expected; enumerated in the skip log)")
    eligible = [r for r in records if r["id"] not in set(already)]
    if not eligible:
        # The window is fully banked already — advance the honest stamp, or the
        # coverage machinery treats the drop as forever-pending (and next week's
        # window fails contiguity). See advance_coverage's docstring.
        if args.apply:
            cov = advance_coverage(out_dir, manifest["run_date"])
            print(f"every record already indexed — coverage_through advanced to "
                  f"{cov} (no shard written; the manifest and its permanent skips "
                  f"vouch for the window)")
        else:
            print("every record already indexed — an --apply run would only "
                  "advance coverage_through (no shard)")
        return 0
    print(f"contract        : all {len(records):,} records pass (fields, ts "
          f"invariants, dates, uniqueness, skip-list disjointness)")

    if args.converge_records:
        c = converge(eligible, Path(args.converge_records).expanduser())
        if c["ref_records"] == 0:
            print(f"\nREFUSED — --converge-records parsed to zero usable records "
                  f"({c['skipped_ref']} skipped): wrong file?", file=sys.stderr)
            return 1
        if c["below"]:
            print(f"\nREFUSED — convergence below {CONVERGENCE_BAR} on "
                  f"{len(c['below'])}/{c['overlap']} overlapping ids:", file=sys.stderr)
            for vid, ratio in c["below"][:10]:
                print(f"  * {vid}: {ratio}", file=sys.stderr)
            return 1
        if c["overlap"] == 0:
            print("convergence     : WARNING — no overlapping ids to cross-check; "
                  "the payload has no independent corroboration")
        else:
            print(f"convergence     : {c['overlap']}/{c['overlap']} overlapping ids "
                  f">= {CONVERGENCE_BAR} vs {Path(args.converge_records).name}")

    if not args.apply:
        print("\ndry run — nothing written. Re-run with --apply to import.")
        return 0

    res = apply_import(records, already, manifest, digest, out_dir, key)
    if not res["ok"]:
        kind = ("POST-COMMIT INCONSISTENCY (shard IS live — do not retry blindly)"
                if res.get("committed") else "IMPORT FAILED")
        print(f"{kind}: {res['error']}", file=sys.stderr)
        return 1

    print(f"\nimported shard '{key}': {res['videos']} videos / "
          f"{res['passages']} passages ({res['no_passages']} records yielded no "
          f"passages — enumerated in skips-{key}.json)")
    print(f"  coverage_through now: {index_store.coverage_through(out_dir)}")
    print(f"  fingerprint now     : {index_store.fingerprint(out_dir)}")
    print("\nNext: commit data/title_index/ (shard + sidecar + skip log + "
          "index_meta.json TOGETHER), push, let the deploy rebuild. "
          "See docs/INDEX-REFRESH.md.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

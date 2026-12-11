#!/usr/bin/env python3
"""Seed/merge the RUNTIME title-index dir on the volume from the IMAGE copy.

    python scripts/seed_title_index_volume.py --dst /data/title_index

Run by scripts/railway-entrypoint.sh on every boot, BEFORE the app starts and
before TITLE_INDEX_DIR is pointed at --dst. Exists because the index now has
two writers on two lifecycles: git shards ship baked into the image (the
laptop fetcher and the manual importer commit them), while the weekly Drive
sweep (ingest/transcript_sweep.py) lands shards on the VOLUME between deploys.
This merge is what lets both coexist without either becoming the lie.

MERGE RULES (by shard key — the unit of immutability):
  * an IMAGE shard whose files exist is copied over the volume copy of the same
    key. Git is the authority for any key it actually carries: when the git
    twin of a swept shard ships (the deterministic local re-import of the same
    SHA-pinned drop), it REPLACES the volume original — content is identical
    (vid,t,text), so receipts are unaffected.
  * an image meta ENTRY whose files are MISSING from the image is a partial
    commit. The claim is DROPPED (loudly) rather than let a same-key volume
    twin masquerade under the image entry's provenance — if a volume twin
    exists it is kept as volume-only under its OWN meta entry, which is the
    truth about those bytes.
  * volume-only shards with a complete pair are KEPT and their meta entries
    grafted; a grafted entry naming a sidecar that is missing on disk has that
    reference STRIPPED (logged) — degrading provenance beats failing every
    subsequent boot over a lost json.
  * a volume HALF-pair with no meta entry is a crashed import: deleted, loudly.
    A COMPLETE volume pair with no meta entry is kept — write_shard crashed
    between gz and meta; the material is real, shard_keys discovers it from
    disk, and the next sweep's all-known path heals the coverage stamp.
  * if the volume meta is UNREADABLE (torn write), NOTHING is deleted this
    boot: volume-only shards are left on disk (discovered and served), the
    merged meta carries only the image's entries, and the loss of provenance
    is logged. Deleting on a torn meta would mass-drop every pending swept
    shard over one interrupted write.
  * coverage_through = max over surviving claims, NORMALIZED to ISO first (a
    legacy compact value must never win a lexicographic max by its '0' > '-').
    Totals are RECOMPUTED from the merged entries, never incremented.
  * sidecar names from meta entries are used as BASENAMES only — a corrupted
    or tampered entry naming '../attribution.db' must not reach outside the
    index dir.

Idempotent: crash mid-seed and the next boot redoes it. Exit is non-zero when
the MERGED dir fails shard_health — fail the boot loudly (the entrypoint's
set -e) rather than serve an index whose meta and disk disagree.

SINGLE-WRITER ASSUMPTION (documented, not enforced): this merge runs before
uvicorn and assumes no OTHER container is sweeping into --dst concurrently.
Railway stops a volume-attached deploy before starting its successor, which
guarantees it today; an operator running `python -m ingest.transcript_sweep`
via railway ssh DURING a redeploy would violate it (worst case: a mid-write
pair read as complete, or the old sweep's meta write clobbering the merge —
the next boot re-merges and the all-known path heals coverage). If Railway's
deploy semantics ever change, add a boot-scoped lockfile here.
"""
from __future__ import annotations

import argparse
import json
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from matcher.trend_corpus import index_store  # noqa: E402

_SIDECAR_KEYS = ("channel_sidecar", "skip_log")


def _sidecar_names(entry) -> list:
    """Basenames only — never let a meta entry path-traverse out of the dir."""
    out = []
    if isinstance(entry, dict):
        for k in _SIDECAR_KEYS:
            name = entry.get(k)
            if name:
                out.append(Path(str(name)).name)
    return out


def _entry_files(d: Path, key: str, entry) -> list:
    """Every file that belongs to a shard: the gz pair + meta-named sidecars."""
    vf, pf = index_store.shard_files(key, d)
    return [vf, pf] + [d / n for n in _sidecar_names(entry)]


def _iso(cov) -> str:
    """Normalize a coverage claim for comparison; '' when unusable."""
    c = index_store.normalize_upload_date(cov if isinstance(cov, str) else "")
    return f"{c[:4]}-{c[4:6]}-{c[6:]}" if len(c) == 8 else ""


def merge(src: Path, dst: Path, log=print) -> dict:
    if not src.is_dir() or not (src / "index_meta.json").is_file():
        raise SystemExit(f"image index dir missing or has no meta: {src}")
    index_store.reset_cache()
    src_meta = json.loads((src / "index_meta.json").read_text())
    src_shards = src_meta.get("shards") or {}
    dst.mkdir(parents=True, exist_ok=True)

    dst_meta, dst_meta_torn = {}, False
    if (dst / "index_meta.json").is_file():
        try:
            dst_meta = json.loads((dst / "index_meta.json").read_text())
        except Exception as e:  # noqa: BLE001 — OSError, JSONDecode, UnicodeDecode
            dst_meta_torn = True
            log(f"[seed] volume index_meta.json unreadable ({type(e).__name__}: {e}) "
                f"— keeping ALL volume files, grafting nothing, deleting nothing "
                f"this boot; swept-shard provenance is lost but the material "
                f"survives and the next sweep heals the coverage stamp")
    dst_shards = dst_meta.get("shards") or {}

    stats = {"copied": [], "kept": [], "removed": [], "dropped_claims": [],
             "stripped_sidecars": []}
    merged = json.loads(json.dumps(src_meta))          # deep copy; image is the base
    merged_shards = merged.setdefault("shards", {})

    # 1. IMAGE shards -> volume. Only entries whose files actually exist in the
    #    image carry authority; a files-less claim is a partial commit and is
    #    dropped rather than allowed to adopt a same-key volume twin's bytes.
    for key, entry in list(src_shards.items()):
        vf, pf = index_store.shard_files(key, src)
        if not (vf.is_file() and pf.is_file()):
            del merged_shards[key]
            stats["dropped_claims"].append(key or "(base)")
            log(f"[seed] image meta claims shard '{key or '(base)'}' but the image "
                f"has no files — partial commit? claim dropped; a volume twin (if "
                f"any) is kept under its own provenance")
            continue
        for f in _entry_files(src, key, entry):
            if f.is_file():
                shutil.copy2(f, dst / f.name)
        # Remove volume sidecars the image entry does not name (a swept twin's
        # provenance files), so the merged meta's claims match the merged disk.
        if not dst_meta_torn:
            old = dst_shards.get(key)
            image_names = {f.name for f in _entry_files(src, key, entry)}
            for n in _sidecar_names(old):
                if n not in image_names:
                    (dst / n).unlink(missing_ok=True)
        stats["copied"].append(key or "(base)")

    # 2. Volume-only material. Meta-claimed complete pairs are grafted (with
    #    dangling sidecar refs stripped); disk-discovered keys with no usable
    #    claim are kept when complete (crashed-before-meta import — the next
    #    sweep's all-known path heals the stamp) and deleted when half.
    if not dst_meta_torn:
        for key, entry in dst_shards.items():
            if key in merged_shards:
                continue        # image copy won this key
            if not isinstance(entry, dict):
                continue        # unusable claim; the disk pass below decides
            vf, pf = index_store.shard_files(key, dst)
            if vf.is_file() and pf.is_file():
                entry = dict(entry)
                for k in _SIDECAR_KEYS:
                    name = entry.get(k)
                    if name and not (dst / Path(str(name)).name).is_file():
                        entry.pop(k, None)
                        stats["stripped_sidecars"].append(f"{key}:{k}")
                        log(f"[seed] volume shard '{key}' names {k} '{name}' but "
                            f"the file is missing — reference stripped (provenance "
                            f"degraded, material kept)")
                merged_shards[key] = entry
                stats["kept"].append(key or "(base)")
    for key in index_store.shard_keys(dst):
        if key in merged_shards:
            continue
        vf, pf = index_store.shard_files(key, dst)
        if vf.is_file() and pf.is_file():
            stats["kept"].append((key or "(base)") + " (unclaimed, complete)")
            log(f"[seed] volume shard '{key}' has no meta claim but a complete "
                f"pair — kept; it is discovered from disk and the next sweep "
                f"heals the coverage stamp")
        elif dst_meta_torn:
            stats["kept"].append((key or "(base)") + " (half, torn meta — kept)")
        else:
            for f in [vf, pf, dst / f"channels-{key}.json", dst / f"skips-{key}.json"]:
                if f.is_file():
                    f.unlink()
                    stats["removed"].append(f.name)
            log(f"[seed] volume shard '{key}' is a half-pair with no claim — "
                f"crashed import removed; the drop re-imports cleanly")

    # 3. Meta: coverage = furthest surviving claim (ISO-normalized before max —
    #    a compact legacy value must not win on '0' > '-'); totals recomputed.
    coverages = [_iso(e.get("coverage_through")) for e in merged_shards.values()
                 if isinstance(e, dict)]
    coverages.append(_iso(src_meta.get("coverage_through")))
    if not dst_meta_torn:
        # a volume-only advance_coverage() stamp (all-known drop, no shard entry)
        coverages.append(_iso(dst_meta.get("coverage_through")))
    coverages = [c for c in coverages if c]
    if coverages:
        merged["coverage_through"] = max(coverages)
    merged["videos"] = sum(int(e.get("videos") or 0) for e in merged_shards.values()
                           if isinstance(e, dict))
    merged["passages"] = sum(int(e.get("passages") or 0) for e in merged_shards.values()
                             if isinstance(e, dict))
    tmp = dst / ".index_meta.json.tmp"
    tmp.write_text(json.dumps(merged, indent=1) + "\n")
    tmp.replace(dst / "index_meta.json")

    index_store.reset_cache()
    stats["health"] = index_store.shard_health(dst)
    stats["coverage_through"] = index_store.coverage_through(dst)
    return stats


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--src", default=str(ROOT / "data" / "title_index"),
                    help="image copy (git truth)")
    ap.add_argument("--dst", required=True, help="runtime dir on the volume")
    args = ap.parse_args()
    stats = merge(Path(args.src), Path(args.dst))
    print(f"[seed] title index merged -> {args.dst}: "
          f"copied {stats['copied']}, kept volume-only {stats['kept'] or 'none'}, "
          f"removed {stats['removed'] or 'none'}, "
          f"dropped claims {stats['dropped_claims'] or 'none'}, "
          f"coverage_through {stats['coverage_through']}")
    if stats["health"]:
        print("[seed] MERGED DIR UNHEALTHY: " + "; ".join(stats["health"]),
              file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

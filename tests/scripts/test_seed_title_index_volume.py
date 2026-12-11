"""Tests for the boot-time volume merge (scripts/seed_title_index_volume.py).

The one risky piece of the volume overlay: git shards (image) and swept shards
(volume) must merge without either becoming the lie. Proves: fresh seed, git-wins
by shard key (a committed twin REPLACES the volume original and its orphaned
sidecars), volume-only shards + sidecars survive with their meta entries grafted,
unclaimed shard files (crashed half-import) are removed, coverage/totals are
recomputed not incremented, idempotency, and health-gated exit. No pytest:
    ./.venv/bin/python tests/scripts/test_seed_title_index_volume.py
"""
from __future__ import annotations

import gzip
import json
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

from matcher.trend_corpus import index_store  # noqa: E402
from scripts.seed_title_index_volume import merge  # noqa: E402

FAILURES = []


def check(name, got, want):
    if got != want:
        FAILURES.append(f"{name}: got {got!r}, want {want!r}")


def check_true(name, cond, note=""):
    if not cond:
        FAILURES.append(f"{name}: {note}")


def gz_write(path: Path, rows: list) -> None:
    with gzip.open(path, "wt", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps(r) + "\n")


def make_image(d: Path, with_extra_shard: bool = False) -> None:
    """Image dir: base shard (+ optionally shard 20260717 with sidecars)."""
    d.mkdir(parents=True, exist_ok=True)
    gz_write(d / "videos.jsonl.gz", [["basevid0001", "Base", "20260101"]])
    gz_write(d / "passages.jsonl.gz", [["basevid0001", 5, "base passage text here"]])
    meta = {"index_version": 2, "coverage_through": "2026-03-31",
            "videos": 1, "passages": 1,
            "shards": {"": {"coverage_through": "2026-03-31",
                            "videos": 1, "passages": 1}}}
    if with_extra_shard:
        gz_write(d / "videos-20260717.jsonl.gz", [["gitvid00001", "Git twin", "20260701"]])
        gz_write(d / "passages-20260717.jsonl.gz", [["gitvid00001", 9, "git twin passage"]])
        (d / "channels-20260717.json").write_text('{"gitvid00001": "UCx"}\n')
        (d / "skips-20260717.json").write_text('{"note": "git"}\n')
        meta["shards"]["20260717"] = {
            "coverage_through": "2026-07-17", "videos": 1, "passages": 1,
            "source": "drive-backfill", "channel_sidecar": "channels-20260717.json",
            "skip_log": "skips-20260717.json"}
        meta["coverage_through"] = "2026-07-17"
        meta["videos"], meta["passages"] = 2, 2
    (d / "index_meta.json").write_text(json.dumps(meta) + "\n")


def add_volume_shard(d: Path, key: str, coverage: str) -> None:
    """A swept shard on the volume: pair + sidecars + meta entry."""
    gz_write(d / f"videos-{key}.jsonl.gz", [[f"vol{key}x1", "Swept", coverage.replace("-", "")]])
    gz_write(d / f"passages-{key}.jsonl.gz", [[f"vol{key}x1", 3, "swept passage text"]])
    (d / f"channels-{key}.json").write_text(json.dumps({f"vol{key}x1": "UCy"}) + "\n")
    (d / f"skips-{key}.json").write_text('{"note": "swept"}\n')
    meta = json.loads((d / "index_meta.json").read_text())
    meta["shards"][key] = {"coverage_through": coverage, "videos": 1, "passages": 1,
                           "source": "drive-backfill",
                           "channel_sidecar": f"channels-{key}.json",
                           "skip_log": f"skips-{key}.json"}
    meta["coverage_through"] = max(meta["coverage_through"], coverage)
    meta["videos"] += 1
    meta["passages"] += 1
    (d / "index_meta.json").write_text(json.dumps(meta) + "\n")
    index_store.reset_cache()


TMP = Path(tempfile.mkdtemp(prefix="seed_title_index_test_"))


def test_fresh_seed():
    src, dst = TMP / "img1", TMP / "vol1"
    make_image(src)
    stats = merge(src, dst)
    check("fresh: health", stats["health"], [])
    check("fresh: coverage", stats["coverage_through"], "2026-03-31")
    check_true("fresh: base pair copied", (dst / "videos.jsonl.gz").is_file()
               and (dst / "passages.jsonl.gz").is_file())


def test_volume_only_shard_survives_and_totals_recompute():
    src, dst = TMP / "img2", TMP / "vol2"
    make_image(src)
    merge(src, dst)
    add_volume_shard(dst, "20260720", "2026-07-20")
    stats = merge(src, dst)   # a redeploy
    check("survive: health", stats["health"], [])
    check("survive: kept", stats["kept"], ["20260720"])
    check("survive: coverage is the volume shard's", stats["coverage_through"],
          "2026-07-20")
    merged = json.loads((dst / "index_meta.json").read_text())
    check("survive: totals recomputed", (merged["videos"], merged["passages"]), (2, 2))
    check_true("survive: sidecars kept", (dst / "channels-20260720.json").is_file()
               and (dst / "skips-20260720.json").is_file())
    # Idempotent: run again, same result.
    stats2 = merge(src, dst)
    check("idempotent: kept again", stats2["kept"], ["20260720"])
    check("idempotent: health", stats2["health"], [])


def test_git_twin_replaces_volume_original():
    src, dst = TMP / "img3", TMP / "vol3"
    make_image(src)
    merge(src, dst)
    add_volume_shard(dst, "20260717", "2026-07-17")   # swept first...
    make_image(src := TMP / "img3b", with_extra_shard=True)  # ...then git catches up
    stats = merge(src, dst)
    check("twin: nothing volume-only anymore", stats["kept"], [])
    check("twin: health", stats["health"], [])
    with gzip.open(dst / "videos-20260717.jsonl.gz", "rt") as f:
        vid = json.loads(f.readline())[0]
    check("twin: git bytes won", vid, "gitvid00001")
    merged = json.loads((dst / "index_meta.json").read_text())
    check("twin: meta entry is the image's", merged["shards"]["20260717"].get("source"),
          "drive-backfill")
    check("twin: totals", (merged["videos"], merged["passages"]), (2, 2))


def test_unclaimed_half_is_removed_but_complete_pair_is_kept():
    src, dst = TMP / "img4", TMP / "vol4"
    make_image(src)
    merge(src, dst)
    # HALF pair, no meta claim: a crash mid-write_shard — removed.
    gz_write(dst / "videos-20260721.jsonl.gz", [["crashvid001", "x", "20260721"]])
    # COMPLETE pair, no meta claim: write_shard finished the gz but died before
    # meta — the material is real and discoverable; KEPT (all-known heals later).
    gz_write(dst / "videos-20260722.jsonl.gz", [["crashvid002", "y", "20260722"]])
    gz_write(dst / "passages-20260722.jsonl.gz", [["crashvid002", 1, "complete pair"]])
    stats = merge(src, dst)
    check("half: removed", stats["removed"], ["videos-20260721.jsonl.gz"])
    check_true("half: file gone", not (dst / "videos-20260721.jsonl.gz").exists())
    check_true("complete unclaimed: kept on disk",
               (dst / "videos-20260722.jsonl.gz").is_file()
               and (dst / "passages-20260722.jsonl.gz").is_file())
    check_true("complete unclaimed: named as kept",
               any("20260722" in k for k in stats["kept"]), f"kept: {stats['kept']}")
    check("health", stats["health"], [])


def test_torn_volume_meta_deletes_nothing():
    src, dst = TMP / "img5", TMP / "vol5"
    make_image(src)
    merge(src, dst)
    add_volume_shard(dst, "20260720", "2026-07-20")
    (dst / "index_meta.json").write_text('{"index_version": 2, "shards": {"tor')  # torn
    stats = merge(src, dst)
    check_true("torn: swept shard files survive",
               (dst / "videos-20260720.jsonl.gz").is_file()
               and (dst / "passages-20260720.jsonl.gz").is_file(),
               "a torn meta must never mass-delete pending swept shards")
    check("torn: nothing removed", stats["removed"], [])
    check("torn: health (shard discovered from disk, meta silent)", stats["health"], [])
    # provenance is lost (not grafted) — coverage falls back to the image's...
    check("torn: coverage from image", stats["coverage_through"], "2026-03-31")
    # ...and the next boot, with the rewritten (healthy) meta, is clean again.
    stats2 = merge(src, dst)
    check("post-torn reboot: health", stats2["health"], [])


def test_image_claim_without_files_is_dropped_not_masked():
    src, dst = TMP / "img6", TMP / "vol6"
    make_image(src)
    merge(src, dst)
    add_volume_shard(dst, "20260717", "2026-07-17")     # swept twin lives on volume
    # git catch-up gone wrong: meta committed, gz files NOT — image claims 20260717
    # with different provenance but ships no bytes.
    make_image(src2 := TMP / "img6b")
    meta = json.loads((src2 / "index_meta.json").read_text())
    meta["shards"]["20260717"] = {"coverage_through": "2026-07-17", "videos": 1,
                                  "passages": 1, "jsonl_sha256": "IMAGECLAIM"}
    meta["coverage_through"] = "2026-07-17"
    (src2 / "index_meta.json").write_text(json.dumps(meta) + "\n")
    stats = merge(src2, dst)
    check("dropped claim named", stats["dropped_claims"], ["20260717"])
    merged = json.loads((dst / "index_meta.json").read_text())
    check("volume twin kept under its OWN provenance",
          merged["shards"]["20260717"].get("source"), "drive-backfill")
    check_true("volume twin's bytes survive", (dst / "videos-20260717.jsonl.gz").is_file())
    check("health", stats["health"], [])


def test_compact_coverage_cannot_win_lexicographic_max():
    src, dst = TMP / "img7", TMP / "vol7"
    make_image(src)                                     # image coverage 2026-03-31
    merge(src, dst)
    # legacy/drifted compact stamp on a volume entry: '20260101' would beat every
    # ISO string lexicographically ('0' > '-') despite being the OLDEST claim
    add_volume_shard(dst, "20260101", "20260101")
    stats = merge(src, dst)
    check("compact claim normalized, image's later date wins",
          stats["coverage_through"], "2026-03-31")


def test_grafted_entry_with_missing_sidecar_is_stripped_not_fatal():
    src, dst = TMP / "img8", TMP / "vol8"
    make_image(src)
    merge(src, dst)
    add_volume_shard(dst, "20260720", "2026-07-20")
    (dst / "channels-20260720.json").unlink()           # sidecar vanished
    stats = merge(src, dst)
    check("stripped ref recorded", stats["stripped_sidecars"], ["20260720:channel_sidecar"])
    check("health clean after strip", stats["health"], [])
    merged = json.loads((dst / "index_meta.json").read_text())
    check_true("skip_log ref (file present) survives",
               merged["shards"]["20260720"].get("skip_log") == "skips-20260720.json")
    check_true("channel_sidecar ref gone",
               "channel_sidecar" not in merged["shards"]["20260720"])


def test_sidecar_name_is_basename_only():
    src, dst = TMP / "img9", TMP / "vol9"
    make_image(src)
    merge(src, dst)
    add_volume_shard(dst, "20260720", "2026-07-20")
    victim = TMP / "vol9-victim.txt"
    victim.write_text("do not delete")
    meta = json.loads((dst / "index_meta.json").read_text())
    meta["shards"]["20260720"]["channel_sidecar"] = "../vol9-victim.txt"
    (dst / "index_meta.json").write_text(json.dumps(meta) + "\n")
    index_store.reset_cache()
    merge(src, dst)
    check_true("path traversal in a sidecar name cannot reach outside the dir",
               victim.is_file(), "the victim file outside the index dir was deleted")


def main() -> int:
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
    if FAILURES:
        print(f"FAIL ({len(FAILURES)}):")
        for f in FAILURES:
            print("  -", f)
        return 1
    print("OK — volume merge: fresh seed, volume-only survival + recomputed totals, "
          "git-twin replacement, unclaimed cleanup, idempotency")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

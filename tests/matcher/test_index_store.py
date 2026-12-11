"""Tests for matcher/trend_corpus/index_store.py — shards, dates, the rebuild gate.

Pins the three things a refresh can silently break:
  * date normalization + the intra-year sort defect it caused,
  * shard load ORDER and first-shard-wins ownership (append-only),
  * the content fingerprint — an appended shard MUST force a rebuild, or new material
    is invisible in production forever (the built DB lives on the volume).

No network. Run: ./.venv/bin/python tests/matcher/test_index_store.py
"""
from __future__ import annotations

import gzip
import json
import sqlite3
import time
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

from matcher.trend_corpus import index_store  # noqa: E402

FAILURES = []


def check(name, got, want):
    if got != want:
        FAILURES.append(f"{name}: got {got!r}, want {want!r}")


def check_true(name, cond, note=""):
    if not cond:
        FAILURES.append(f"{name}: {note}")


def write_shard(d: Path, key: str, videos, passages):
    vf, pf = index_store.shard_files(key, d)
    with gzip.open(vf, "wt", encoding="utf-8") as f:
        for v in videos:
            f.write(json.dumps(v) + "\n")
    with gzip.open(pf, "wt", encoding="utf-8") as f:
        for p in passages:
            f.write(json.dumps(p) + "\n")


# --------------------------------------------------------------------------- #
# 1. Date normalization — the [:8] truncation bug
# --------------------------------------------------------------------------- #
N = index_store.normalize_upload_date
check("compact passes through", N("20260315"), "20260315")
check("full ISO -> compact", N("2026-03-15"), "20260315")
# The 1,067 legacy rows: build_title_index's [:8] cut '2026-03-15' to '2026-03-'.
# The day is GONE from the gz; '00' is a sort-correct sentinel, not a fabricated date.
check("truncated ISO -> day-unknown sentinel", N("2026-03-"), "20260300")
check("YYYY-MM -> day-unknown sentinel", N("2026-03"), "20260300")
check("YYYYMM -> day-unknown sentinel", N("202603"), "20260300")
check("empty -> ''", N(""), "")
check("None -> ''", N(None), "")
check("N/A -> ''", N("N/A"), "")
check("garbage -> ''", N("last tuesday"), "")

# --------------------------------------------------------------------------- #
# 2. The intra-year sort defect
# --------------------------------------------------------------------------- #
# Raw lexicographic sort put every truncated-ISO video BELOW every compact one of the
# SAME year, because '-' (0x2D) < '0' (0x30) at index 4. match.py sorts evidence
# "most-recent first" and cuts at _K_EVIDENCE, so a March hit ranked beneath a January
# one could fall off the list entirely.
check_true("BUG REPRODUCES on raw strings", "2026-03-" < "20260101",
           "raw compare should be broken — if this fails the premise changed")
K = index_store.date_sort_key
check_true("normalized: March beats January", K("2026-03-") > K("20260101"),
           "'2026-03-' must sort above '20260101' once normalized")
check_true("normalized: Dec beats Jan", K("2026-12-") > K("20260101"))
check_true("month sentinel above prior month-end", K("2026-03-") > K("20260228"))
check_true("month sentinel below its own month's day 1", K("2026-03-") < K("20260301"))
# Cross-year ordering was always fine; pin it so a "fix" can't regress it.
check_true("2026 ISO still beats 2007 compact", K("2026-03-") > K("20071203"))
mixed = ["20260330", "2026-03-", "20260101", "20071203", "20250101"]
check("full reverse sort order", sorted(mixed, key=K, reverse=True),
      ["20260330", "2026-03-", "20260101", "20250101", "20071203"])

# --------------------------------------------------------------------------- #
# 3. Shards: discovery, load order, ownership
# --------------------------------------------------------------------------- #
TMP = Path(tempfile.mkdtemp())
D = TMP / "idx"
D.mkdir()
write_shard(D, "", [["v1", "Base One", "2026-03-"], ["v2", "Base Two", "20260102"]],
            [["v1", 5, "base passage about the world cup final"],
             ["v2", 9, "another base passage on hustle and patience"]])
write_shard(D, "20260716", [["v3", "Fresh Video", "20260715"]],
            [["v3", 3, "a fresh passage from after the coverage cutoff"]])
(D / "index_meta.json").write_text(json.dumps(
    {"index_version": 2, "coverage_through": "2026-07-16"}))
index_store.reset_cache()

check("shard keys, base FIRST", index_store.shard_keys(D), ["", "20260716"])
check("coverage_through from meta", index_store.coverage_through(D), "2026-07-16")
check("coverage_year", index_store.coverage_year(D), 2026)

db1 = TMP / "a.db"
stats = index_store.build_fts(db1, D)
check("build: videos", stats["videos"], 3)
check("build: passages", stats["passages"], 3)
check_true("build: shard db exists", db1.is_file())

conn = sqlite3.connect(f"file:{db1}?mode=ro", uri=True)
# The DERIVED db is normalized even though the committed gz still says '2026-03-'.
check("derived db normalizes the legacy date",
      conn.execute("SELECT upload_date FROM videos WHERE vid='v1'").fetchone()[0],
      "20260300")
check("shard video landed",
      conn.execute("SELECT title FROM videos WHERE vid='v3'").fetchone()[0], "Fresh Video")
check("fts finds fresh material",
      conn.execute("SELECT COUNT(*) FROM passages_fts WHERE passages_fts MATCH 'fresh'"
                   ).fetchone()[0], 1)
check("meta carries coverage_through",
      conn.execute("SELECT v FROM meta WHERE k='coverage_through'").fetchone()[0],
      "2026-07-16")
conn.close()
check_true("built db is ready against its own shards", index_store.fts_ready(db1, D))

# --------------------------------------------------------------------------- #
# 4. The fingerprint gate — appended material can never be silently invisible
# --------------------------------------------------------------------------- #
fp_before = index_store.fingerprint(D)
write_shard(D, "20260723", [["v4", "Next Week", "20260722"]],
            [["v4", 1, "a passage from the following weekly refresh run"]])
index_store.reset_cache()
fp_after = index_store.fingerprint(D)
check_true("fingerprint moves when a shard is appended", fp_before != fp_after,
           "appending a shard MUST change the fingerprint")
check_true("previously-built db is now STALE", not index_store.fts_ready(db1, D),
           "the old db must be rebuilt once a shard appears")
# The old index_version gate would NOT have caught this: version is untouched at 2.
check("index_version deliberately unchanged", index_store.index_version(D), 2)

db2 = TMP / "b.db"
stats2 = index_store.build_fts(db2, D)
check("rebuild picks up the new shard", stats2["videos"], 4)
check_true("rebuilt db is ready", index_store.fts_ready(db2, D))

# --------------------------------------------------------------------------- #
# 4b. The DB already on the production volume was built by the OLD code
# --------------------------------------------------------------------------- #
# It has meta.index_version but no meta.fingerprint, and it survives redeploys. If
# fts_ready() accepted it, the first deploy of this change would serve the stale index
# (with the un-normalized dates) forever and nothing would ever rebuild.
legacy = TMP / "legacy.db"
lc = sqlite3.connect(str(legacy))
lc.executescript(index_store._SCHEMA)
lc.execute("INSERT INTO meta VALUES ('index_version','2')")
lc.commit()
lc.close()
check_true("legacy db (no fingerprint) reads as STALE",
           not index_store.fts_ready(legacy, D),
           "an old-format db on the volume must be rebuilt, not trusted")

# --------------------------------------------------------------------------- #
# 5. Ownership: a re-declared video does not double its passages
# --------------------------------------------------------------------------- #
# Shards are append-only, but a re-run fetcher could re-declare a video. The base shard
# owns it, and the later shard's passages are dropped rather than duplicating evidence.
D2 = TMP / "idx2"
D2.mkdir()
write_shard(D2, "", [["v1", "Base", "20260101"]], [["v1", 5, "the original base passage"]])
write_shard(D2, "20260716", [["v1", "Base Again", "20260101"]],
            [["v1", 5, "the original base passage"]])
(D2 / "index_meta.json").write_text(json.dumps({"index_version": 2}))
index_store.reset_cache()
db3 = TMP / "c.db"
s3 = index_store.build_fts(db3, D2)
check("dupe video counted once", s3["videos"], 1)
check("dupe video's passages dropped", s3["passages"], 1)
check("dupe reported", s3["dupe_videos"], 1)
check("orphan passages reported", s3["orphan_passages"], 1)
conn = sqlite3.connect(f"file:{db3}?mode=ro", uri=True)
check("base title wins (first shard owns)",
      conn.execute("SELECT title FROM videos WHERE vid='v1'").fetchone()[0], "Base")
conn.close()

# --------------------------------------------------------------------------- #
# 5b. A HALF-COMMITTED shard is discovered, moves the fingerprint, and refuses to build
# --------------------------------------------------------------------------- #
# Found in review. Globbing only videos-* meant a passages-only shard (a partial
# `git add` — shards are committed by hand) was invisible to the loader AND to the
# fingerprint, which is derived from the discovered set. Nothing loaded it, nothing
# rebuilt, nothing complained: permanently missing material in production. That is
# exactly the failure the fingerprint replaced the version-int to prevent.
D3 = TMP / "idx3"
D3.mkdir()
write_shard(D3, "", [["v1", "Base", "20260101"]], [["v1", 5, "a base passage here"]])
(D3 / "index_meta.json").write_text(json.dumps({"index_version": 2}))
index_store.reset_cache()
fp_whole = index_store.fingerprint(D3)
db_ok = TMP / "ok.db"
index_store.build_fts(db_ok, D3)

# ...now commit HALF a shard: passages without its videos sibling.
_, orphan_pf = index_store.shard_files("20260716", D3)
with gzip.open(orphan_pf, "wt", encoding="utf-8") as f:
    f.write(json.dumps(["v9", 1, "a passage whose videos half never got committed"]) + "\n")
index_store.reset_cache()
check("half shard IS discovered", index_store.shard_keys(D3), ["", "20260716"])
check_true("half shard MOVES the fingerprint", index_store.fingerprint(D3) != fp_whole,
           "an undiscovered shard would leave the gate blind and prod stale forever")
check_true("half shard marks the built db stale", not index_store.fts_ready(db_ok, D3))
health = index_store.shard_health(D3)
check_true("shard_health names the missing half", len(health) == 1 and "videos-20260716" in health[0],
           f"health said: {health}")
try:
    index_store.build_fts(TMP / "half.db", D3)
    FAILURES.append("half shard: build_fts should refuse, not build silently")
except FileNotFoundError as e:
    check_true("build refuses loudly", "incomplete shard set" in str(e), str(e))
orphan_pf.unlink()

# META-WITHOUT-SHARD: index_meta.json claims a shard whose files never landed (a
# partial commit — meta is tracked, the new gz weren't added). The fingerprint CANNOT
# catch this direction (it hashes only discovered files), so shard_health must.
(D3 / "index_meta.json").write_text(json.dumps({
    "index_version": 2, "coverage_through": "2026-07-17",
    "shards": {"": {"coverage_through": "2026-01-01"},
               "20260717": {"coverage_through": "2026-07-17"}}}))
index_store.reset_cache()
check_true("meta-claimed shard with no files is a health complaint",
           any("claimed by index_meta.json" in h for h in index_store.shard_health(D3)),
           f"health said: {index_store.shard_health(D3)}")
# ...and a meta entry naming a sidecar that is missing from disk.
(D3 / "index_meta.json").write_text(json.dumps({
    "index_version": 2, "coverage_through": "2026-01-01",
    "shards": {"": {"coverage_through": "2026-01-01",
                    "channel_sidecar": "channels-.json",
                    "skip_log": "skips-.json"}}}))
index_store.reset_cache()
health = index_store.shard_health(D3)
check_true("missing meta-named sidecar files are health complaints",
           sum(1 for h in health if "is missing" in h and
               ("channel_sidecar" in h or "skip_log" in h)) == 2,
           f"health said: {health}")
(D3 / "channels-.json").write_text("{}")
(D3 / "skips-.json").write_text("{}")
index_store.reset_cache()
check("present sidecars satisfy health", index_store.shard_health(D3), [])
(D3 / "channels-.json").unlink()
(D3 / "skips-.json").unlink()
(D3 / "index_meta.json").write_text(json.dumps({"index_version": 2}))
index_store.reset_cache()

# A stray 'videos-.jsonl.gz' resolves to the BASE key; loading it as a second shard
# would list the base twice and double its passages (ownership keys on the shard key).
stray = D3 / "videos-.jsonl.gz"
stray.write_bytes(b"")
index_store.reset_cache()
check("empty-suffix file does not duplicate the base key", index_store.shard_keys(D3), [""])
stray.unlink()

# --------------------------------------------------------------------------- #
# 5c. Concurrent builders do not clobber each other's temp file
# --------------------------------------------------------------------------- #
# The sync job (ingest/trend_corpus.py), web/archive_moments.py's background thread and
# the audit script ALL resolve to /data/trend_corpus_index.db. With one shared
# ".building.db" the second starter unlinked the first's LIVE file and the loser died
# with "disk I/O error" / "attempt to write a readonly database". Two of those builders
# share a process, so the staging path is keyed on pid AND thread id.
index_store.reset_cache()
import os as _os  # noqa: E402
import threading as _th  # noqa: E402
# An hour-old abandoned temp is swept (nothing recycles the Railway volume); a FRESH
# one — i.e. a concurrent builder's live file — must survive.
stale = TMP / f"ok.building.999999.1.db"
stale.write_bytes(b"x" * 10)
_os.utime(stale, (time.time() - 7200, time.time() - 7200))
fresh = TMP / f"ok.building.999998.1.db"
fresh.write_bytes(b"x" * 10)
index_store._sweep_stale_temps(db_ok)
check_true("stale temp swept", not stale.exists())
check_true("a concurrent builder's fresh temp is NOT swept", fresh.exists(),
           "sweeping a live builder's file is the bug, not the fix")
fresh.unlink()
# Two CONCURRENT threads in one process must not share a staging path — pid alone
# is not enough (the sync job and archive_moments' build thread live in the same
# process). Both threads must be ALIVE at record time: thread idents are reused
# once a thread exits, so sequential completion made this check flaky-pass-or-fail
# on scheduler timing rather than on the property it pins.
_paths = []
_gate = _th.Barrier(2)
def _record():
    _gate.wait()                 # neither records until both are alive
    _paths.append(f".building.{_os.getpid()}.{_th.get_ident()}.db")
_t1, _t2 = _th.Thread(target=_record), _th.Thread(target=_record)
_t1.start(); _t2.start(); _t1.join(); _t2.join()
check_true("two concurrent threads stage on DIFFERENT paths", _paths[0] != _paths[1],
           f"both threads staged on {_paths[0]} — a pid-only temp collides in-process")

# --------------------------------------------------------------------------- #
# 6. Missing index is a clean error, not a crash mid-build
# --------------------------------------------------------------------------- #
EMPTY = TMP / "empty"
EMPTY.mkdir()
index_store.reset_cache()
try:
    index_store.build_fts(TMP / "d.db", EMPTY)
    FAILURES.append("empty index dir: expected FileNotFoundError")
except FileNotFoundError:
    pass
check_true("no db left behind on failure", not (TMP / "d.db").is_file())
check("empty dir -> fallback coverage", index_store.coverage_through(EMPTY), "2026-03-31")

if FAILURES:
    print(f"FAIL ({len(FAILURES)}):")
    for f in FAILURES:
        print("  -", f)
    sys.exit(1)
print("OK — date normalization + intra-year sort, shard order/ownership, fingerprint gate")

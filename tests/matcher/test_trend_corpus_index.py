"""Tests for matcher/trend_corpus/corpus_index.py (Slice 2).

Builds a tiny synthetic transcript index (temp gz) + synthetic content tables and
pins: title phrase matching, passage FTS-prefilter + contiguous verify (order matters;
common words don't leak), the content-hook scan with ticket lineage, the
title_hook->title COALESCE fallback, and coverage_through.

No network. Run: ./.venv/bin/python tests/matcher/test_trend_corpus_index.py
"""
from __future__ import annotations

import gzip
import json
import sqlite3
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

from matcher.trend_corpus import index_store  # noqa: E402
from matcher.trend_corpus.corpus_index import (  # noqa: E402
    CorpusIndex, coverage_through, hook_hits, load_content_hooks,
)

FAILURES = []


def check(name, got, want):
    if got != want:
        FAILURES.append(f"{name}: got {got!r}, want {want!r}")


def check_true(name, cond, note=""):
    if not cond:
        FAILURES.append(f"{name}: {note}")


# --------------------------------------------------------------------------- #
# synthetic transcript index
# --------------------------------------------------------------------------- #
TMP = Path(tempfile.mkdtemp())
IDX = TMP / "idx"
IDX.mkdir()

VIDEOS = [
    ["v1", "Founder's 2022 World Cup Reaction - Soccer", "20221215"],
    ["v2", "Fortnite World Cup Highlights", "20190728"],
    ["v3", "Big Brother House Recap", "20230101"],
    ["v4", "My Big Brother Taught Me Everything", "20180101"],
    ["v5", "Random Business Advice", "20200101"],
    ["v6", "NBA Summer League Rookies", "20240710"],
]
PASSAGES = [
    ["v1", 10, "the world cup final was incredible soccer at its best"],
    ["v1", 40, "messi and the world cup moment nobody forgets"],
    ["v2", 5, "epic games world cup fortnite prize pool"],
    ["v3", 7, "the houseguest eviction on big brother was wild"],
    ["v4", 3, "my big brother is older than me"],
    ["v5", 1, "unbanked youth need patience and hustle"],
    ["v6", 2, "summer league rookies in las vegas nba future stars"],
]
with gzip.open(IDX / "videos.jsonl.gz", "wt", encoding="utf-8") as f:
    for v in VIDEOS:
        f.write(json.dumps(v) + "\n")
with gzip.open(IDX / "passages.jsonl.gz", "wt", encoding="utf-8") as f:
    for p in PASSAGES:
        f.write(json.dumps(p) + "\n")
(IDX / "index_meta.json").write_text(json.dumps(
    {"index_version": 1, "coverage_through": "2024-08-09"}))
index_store.reset_cache()

idx = CorpusIndex(index_dir=IDX, cache_path=TMP / "cache.db").ensure()

# coverage_through is READ FROM index_meta.json, never hardcoded — a refresh that
# appends a shard moves it there and every receipt follows. The fixture's odd date
# would be impossible if this were still a constant.
check("coverage_through from meta", coverage_through(IDX), "2024-08-09")
check("coverage_year derived", index_store.coverage_year(IDX), 2024)
check("video_count", idx.video_count, 6)
check_true("cache file built", (TMP / "cache.db").is_file())

# -- title matching (phrase, contiguous) ------------------------------------ #
check("title 'world cup' -> v1,v2",
      sorted(h.vid for h in idx.title_hits(["world", "cup"])), ["v1", "v2"])
check("title 'big brother' -> v3,v4",
      sorted(h.vid for h in idx.title_hits(["big", "brother"])), ["v3", "v4"])
check("title 'summer league' -> v6",
      sorted(h.vid for h in idx.title_hits(["summer", "league"])), ["v6"])
check("title absent phrase -> none", idx.title_hits(["worldwide", "cup"]), [])
check("title upload_date carried",
      next(h.upload_date for h in idx.title_hits(["summer", "league"])), "20240710")

# -- passage matching (FTS prefilter + contiguous verify) ------------------- #
wc = idx.passage_hits(["world", "cup"])
check("passage 'world cup' distinct vids", sorted({h.vid for h in wc}), ["v1", "v2"])
check("passage 'world cup' count", len(wc), 3)
check("passage order matters ('cup world')", idx.passage_hits(["cup", "world"]), [])
check("passage 'big brother' distinct vids",
      sorted({h.vid for h in idx.passage_hits(["big", "brother"])}), ["v3", "v4"])
check("passage 'summer league' -> v6",
      sorted({h.vid for h in idx.passage_hits(["summer", "league"])}), ["v6"])
check("passage absent phrase 'call of duty'", idx.passage_hits(["call", "of", "duty"]), [])
check("passage single-token guarded out", idx.passage_hits(["nba"]), [])
# passage receipt fields
one = idx.passage_hits(["summer", "league"])[0]
check_true("passage carries t + watch_url", one.t == 2 and one.watch_url().endswith("&t=2s"))

# --------------------------------------------------------------------------- #
# content hooks — with title_hook column (COALESCE prefers the stripped hook)
# --------------------------------------------------------------------------- #
def _content_conn(with_hook: bool):
    c = sqlite3.connect(":memory:")
    c.row_factory = sqlite3.Row
    extra = "title_hook TEXT," if with_hook else ""
    c.execute(f"""CREATE TABLE content (content_id TEXT, title TEXT, {extra}
                  platform TEXT, clickup_task_id TEXT, clickup_url TEXT,
                  source_drive_url TEXT, went_live_at TEXT, date_done TEXT)""")
    return c


ch = _content_conn(with_hook=True)
ch.executemany(
    """INSERT INTO content (content_id,title,title_hook,platform,clickup_task_id,clickup_url,
       source_drive_url,went_live_at,date_done) VALUES (?,?,?,?,?,?,?,?,?)""",
    [
        ("c1", "[IG] World Cup reel - Jun 2026", "World Cup reel", "instagram", "T1",
         "https://app.clickup.com/t/T1", "https://drive/x", "2026-06-20", "2026-06-19"),
        ("c2", "Big Brother energy all day", "Big Brother energy all day", "x", "T2",
         "https://app.clickup.com/t/T2", None, "2026-05-01", "2026-05-01"),
        ("c3", None, None, "x", None, None, None, None, None),          # untitled -> skipped
        ("c4", "unbanked youth", "unbanked youth", "x", None, None, None, None, None),
    ])
ch.commit()
hooks = load_content_hooks(ch)
check("hooks loaded (untitled skipped)", len(hooks), 3)

wc_hooks = hook_hits(hooks, ["world", "cup"])
check("hook 'world cup' -> c1", [h.content_id for h in wc_hooks], ["c1"])
check("hook COALESCE prefers title_hook", wc_hooks[0].hook, "World Cup reel")
check_true("hook carries ticket lineage", wc_hooks[0].has_ticket and wc_hooks[0].clickup_task_id == "T1")
check("hook 'big brother' -> c2", [h.content_id for h in hook_hits(hooks, ["big", "brother"])], ["c2"])
check("hook 'nba' never fires on 'unbanked'", hook_hits(hooks, ["nba"]), [])

# content hooks — WITHOUT title_hook column (older local schema -> falls back to title)
cp = _content_conn(with_hook=False)
cp.executemany(
    """INSERT INTO content (content_id,title,platform,clickup_task_id,clickup_url,
       source_drive_url,went_live_at,date_done) VALUES (?,?,?,?,?,?,?,?)""",
    [("p1", "World Cup wisdom", "x", "T9", None, None, None, None)])
cp.commit()
hooks_p = load_content_hooks(cp)
check("fallback: title-only hook loads", len(hooks_p), 1)
check("fallback: hook matches on title", [h.content_id for h in hook_hits(hooks_p, ["world", "cup"])], ["p1"])

# absent content table -> clean empty
empty = sqlite3.connect(":memory:")
check("no content table -> []", load_content_hooks(empty), [])

# ensure() is reused without rebuild (version match) — second open sees the same data
idx2 = CorpusIndex(index_dir=IDX, cache_path=TMP / "cache.db").ensure()
check("reuse cache: same video_count", idx2.video_count, 6)
idx.close(); idx2.close()

# --------------------------------------------------------------------------- #
# CONCURRENT BUILDERS — this cache has two in-process builders: the sync job's
# trend_corpus step and web/archive_moments.py's background thread. They used to
# stage through one fixed "<cache>.building.db", so a sync tick landing inside a
# cold build made the loser raise ("table meta already exists" / "disk I/O
# error"). Each builder now stages through its own pid+tid path; os.replace still
# publishes atomically, so whoever finishes last wins and both see a good cache.
# --------------------------------------------------------------------------- #
import threading as _threading  # noqa: E402

_cc_cache = TMP / "concurrent.db"
_cc_errors, _cc_counts = [], []
_cc_barrier = _threading.Barrier(3)


def _cc_build():
    try:
        _cc_barrier.wait(timeout=30)          # maximize overlap on the staging path
        i = CorpusIndex(index_dir=IDX, cache_path=_cc_cache).ensure()
        _cc_counts.append(i.video_count)
        i.close()
    except Exception as exc:  # noqa: BLE001
        _cc_errors.append(f"{type(exc).__name__}: {exc}")


_cc_threads = [_threading.Thread(target=_cc_build) for _ in range(3)]
for t in _cc_threads:
    t.start()
for t in _cc_threads:            # the barrier has exactly 3 parties — the builders.
    t.join(timeout=60)           # the main thread must NOT wait on it.

check("concurrent builders: none raised", _cc_errors, [])
check("concurrent builders: all saw a complete cache", _cc_counts, [6, 6, 6])
check_true("concurrent builders: cache published",
           CorpusIndex(index_dir=IDX, cache_path=_cc_cache)._cache_ready(),
           "cache not ready after concurrent builds")
check_true("concurrent builders: no staging files left behind",
           not list(TMP.glob("concurrent.building*")),
           f"leftover staging DBs: {[p.name for p in TMP.glob('concurrent.building*')]}")

if FAILURES:
    print(f"FAIL ({len(FAILURES)}):")
    for f in FAILURES:
        print("  -", f)
    sys.exit(1)
print("OK — title/passage/hook phrase matching, FTS verify, COALESCE fallback, coverage_through")

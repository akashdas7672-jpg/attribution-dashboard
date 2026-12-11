"""A long pass must lose at most ONE item, never a chunk.

THE FAILURE THIS COMES FROM (2026-10-01). Three modules each grew their own
checkpoint and all three banked at the END OF A CHUNK. The backtest then ran 18
minutes without banking a single row — each ticket calls A.I.R., whose client
allows 120s with 3 retries, so one slow upstream holds a 40-item chunk for hours
— and "Sleep when idle" killed the container and took the unbanked chunk with
it. It was chunked AND all-or-nothing at the same time.

So the unit of durability is the ITEM.

    ./.venv/bin/python tests/ingest/test_progress_checkpoint.py
"""
from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

from ingest.progress import Checkpoint  # noqa: E402

TMP = Path(tempfile.mkdtemp(prefix="prog_"))
FAILED = 0


def check(name, got, want):
    global FAILED
    ok = got == want
    if not ok:
        FAILED += 1
    print(f"  {'ok' if ok else 'FAIL'}: {name}" + ("" if ok else f" — got {got!r}, want {want!r}"))


CFG = {"scope": "a", "chunk_size": 10}
P = str(TMP / "t_progress.json")

print("one item is banked immediately — a kill mid-chunk keeps the rest")
cp = Checkpoint("t", CFG, resume=False, path=P, flush_every_s=0.0)
for k in ("i1", "i2", "i3"):
    cp.mark(k)
check("three banked", len(cp.done), 3)
on_disk = set(json.loads(Path(P).read_text())["done"])
check("...and they are ON DISK before the chunk ended", on_disk, {"i1", "i2", "i3"})

print("a resume continues instead of restarting")
cp2 = Checkpoint("t", CFG, resume=True, path=P)
check("resumed the done set", cp2.done, {"i1", "i2", "i3"})
check("todo() skips finished work", cp2.todo(["i1", "i2", "i3", "i4"]), ["i4"])
check("no complaint", cp2.note, None)

print("a DIFFERENT config is not inherited — 'done' means done under THESE parameters")
cp3 = Checkpoint("t", {"scope": "b", "chunk_size": 10}, resume=True, path=P)
check("started clean", cp3.done, set())
check("and said why", "different config" in (cp3.note or ""), True)

print("resume=False is how a caller re-measures after the DATA moved")
# The fence keys on parameters and cannot see that the corpus changed under it:
# exactly what silently replayed a stale 877-pair backtest result today.
cp4 = Checkpoint("t", CFG, resume=False, path=P)
check("ignores a matching-config checkpoint on request", cp4.done, set())

print("a corrupt checkpoint is a fresh start, not a crash")
Path(P).write_text("{not json")
cp5 = Checkpoint("t", CFG, resume=True, path=P)
check("recovered", cp5.done, set())
check("and said why", "unreadable" in (cp5.note or ""), True)

print("counters survive a resume")
cp6 = Checkpoint("t", CFG, resume=False, path=P, flush_every_s=0.0)
cp6.add("written", 5)
cp6.merge({"written": 2, "errors": 1}, ("written", "errors"))
cp6.merge_dicts({"by_source": {"field": 3}}, ("by_source",))
cp6.mark("i9", force_flush=True)
cp7 = Checkpoint("t", CFG, resume=True, path=P)
check("summed counters persisted", cp7.totals["written"], 7)
check("dict counters persisted", cp7.totals["by_source"], {"field": 3})

print("an unwritable path is counted, never fatal")
cp8 = Checkpoint("t", CFG, resume=False, path="/proc/nope/x.json", flush_every_s=0.0)
cp8.mark("i1")            # must not raise
check("write failure counted", cp8.write_failures >= 1, True)
check("the run still tracked the item", cp8.done, {"i1"})

print("FAIL" if FAILED else "PASS")
sys.exit(1 if FAILED else 0)

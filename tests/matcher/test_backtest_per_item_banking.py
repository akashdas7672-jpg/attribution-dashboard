"""A backtest killed mid-chunk must keep every ticket it already measured.

THE INCIDENT (2026-10-01). run_chunked banked at the END of a 40-ticket chunk.
Each ticket calls A.I.R., whose client allows 120s with 3 retries, so one slow
upstream held a chunk for 18 minutes with nothing written — then "Sleep when
idle" scaled the container to zero and took the unbanked work with it. The job
was chunked AND all-or-nothing simultaneously, which is the worst of both: it
looked resumable and was not.

Two properties, and the second is the subtle one:
  * a ticket's id is banked as it lands, so a kill costs the item in flight;
  * its COUNTERS are banked WITH it — an id marked done whose numbers went
    missing is a quieter kind of wrong than losing the work outright, because
    the resume looks clean and the totals are silently short.

    ./.venv/bin/python tests/matcher/test_backtest_per_item_banking.py
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

TMP = Path(tempfile.mkdtemp(prefix="bt_bank_"))
os.environ["ATTRIBUTION_DB_PATH"] = str(TMP / "t.db")
os.environ["USAGE_DB_PATH"] = str(TMP / "usage.db")

from matcher import backtest as BT  # noqa: E402

FAILED = 0
CP = str(TMP / "bt.json")


def check(name, got, want):
    global FAILED
    ok = got == want
    if not ok:
        FAILED += 1
    print(f"  {'ok' if ok else 'FAIL'}: {name}" + ("" if ok else f" — got {got!r}, want {want!r}"))


IDS = [f"c_{i}" for i in range(8)]


class _Row(dict):
    """sqlite3.Row-like, so .keys() works for the validity gate."""

    def keys(self):
        return list(super().keys())


# The rows must look like the PRODUCTION projection, because run_chunked's
# validity gate now refuses to measure rows that lack eff_platform — the defect
# that invalidated an 883-pair run. A fixture that could not pass the gate would
# be testing banking against a shape the real pass never sees.
BT._confirmed_pairs = lambda conn, statuses, limit: [
    _Row({"content_id": i, "date_done": "2026-06-10", "title_month": None,
          "eff_platform": "instagram"}) for i in IDS]


class Boom(RuntimeError):
    pass


def fake_run(limit=None, statuses=None, only_ids=None, on_ticket=None, **kw):
    """Measures three tickets, then the upstream dies — the real failure shape."""
    for cid in sorted(only_ids):
        if cid == "c_3":
            raise Boom("A.I.R. went away mid-chunk")
        on_ticket(cid, {"scored": 1, "top1": 1},
                  {"rank_hist": {"1": 1}, "calibration": {"9": {"n": 1, "correct": 1}}}, 0.8)


BT.run = fake_run

print("a kill mid-chunk keeps what was already measured")
try:
    BT.run_chunked(chunk_size=8, resume=False, checkpoint=CP)
    check("it raised", False, True)
except Boom:
    check("it raised", True, True)

saved = json.loads(Path(CP).read_text())
check("the three finished tickets are ON DISK", set(saved["done"]), {"c_0", "c_1", "c_2"})
check("the one that died is NOT marked done", "c_3" in saved["done"], False)

print("their counters were banked WITH them, not left behind")
t = saved["totals"]
check("scored", t["scored"], 3)
check("top1", t["top1"], 3)
check("tickets", t["tickets"], 3)
check("dict counters too", t["rank_hist"], {"1": 3})
check("calibration accumulated per bucket", t["calibration"]["9"], {"n": 3, "correct": 3})
check("tau carried", t["tau"], 0.8)

print("a resume continues from there and does not re-measure")
seen = []


def fake_run2(limit=None, statuses=None, only_ids=None, on_ticket=None, **kw):
    for cid in sorted(only_ids):
        seen.append(cid)
        on_ticket(cid, {"scored": 1}, {}, 0.8)


BT.run = fake_run2
out = BT.run_chunked(chunk_size=8, resume=True, checkpoint=CP)
check("only the unmeasured five ran", sorted(seen), ["c_3", "c_4", "c_5", "c_6", "c_7"])
check("totals span both runs", out["scored"], 8)
check("measured_total is the whole set", out["measured_total"], 8)

print("FAIL" if FAILED else "PASS")
sys.exit(1 if FAILED else 0)

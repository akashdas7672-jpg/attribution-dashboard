"""ingest/clickup.py — a Live Link URL belongs to ITS platform only (operator, 2026-09-24).

The plan builder used to mint one posts row per platform LIST the task sits in, all
carrying the same URL — an FB row pointing at an IG post — inflating per-platform post
counts on cross-listed tickets. Now the url's platform (its post_key prefix) decides.

    ./.venv/bin/python tests/ingest/test_clickup_link_platform.py
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

from ingest import clickup  # noqa: E402

FAILED = 0


def check(name, got, want):
    global FAILED
    ok = got == want
    if not ok:
        FAILED += 1
    print(f"  {'ok' if ok else 'FAIL'}: {name}" + ("" if ok else f" — got {got!r}, want {want!r}"))


NOW = "2026-09-24T00:00:00+00:00"


def task(tid, link):
    return {"id": tid, "name": "[IG Reel] a hook | June - 2026", "url": f"https://app.clickup.com/t/{tid}",
            "status": {"status": "complete"}, "date_done": "1750000000000",
            "custom_fields": [{"id": clickup.FIELD_LIVE_LINK, "value": link}]}


IG = "https://www.instagram.com/p/DFakeFak044/"
p = clickup.build_plan(task("1", IG), ["instagram", "facebook"], NOW)
check("a ticket listed under IG AND FB with an IG Live Link mints ONE post row, on Instagram",
      [(x["platform"], x["permalink"]) for x in p["posts"]], [("instagram", IG)])
p2 = clickup.build_plan(task("2", IG), ["facebook"], NOW)
check("...even when the ticket is not listed under Instagram at all — the url is the truth",
      [x["platform"] for x in p2["posts"]], ["instagram"])
p3 = clickup.build_plan(task("3", "https://example.com/somewhere"), ["facebook", "tiktok"], NOW)
check("a url no key recognises keeps the per-list behaviour (nothing is guessed)",
      sorted(x["platform"] for x in p3["posts"]), ["facebook", "tiktok"])
p4 = clickup.build_plan(task("4", ""), ["instagram", "facebook"], NOW)
check("no Live Link -> no post rows (unchanged)", p4["posts"], [])

print()
print("FAILED" if FAILED else "PASS", f"({FAILED} failure(s))" if FAILED else "")
sys.exit(1 if FAILED else 0)

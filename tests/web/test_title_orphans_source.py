"""The orphan cascade as a SCHEDULED source (web/syncjob.py + web/scheduler.py).

No network, no pytest. Run directly:
    ./.venv/bin/python tests/web/test_title_orphans_source.py

WHY THIS EXISTS
---------------
Production's review queue was measured on 2026-08-21:

    generated_at 2026-06-10T17:20:49Z   (72 days stale)
    1,934 cases · 586 match / 1,348 abstain · 545 HUMAN ACCEPTS · 9 dismissed

The matcher works and reviewers use it. It went stale because
`scripts/run_title_orphans.py` was a manual script and `syncjob.SOURCES` never
contained it, so every ticket that reached `complete` after 2026-06-10 was never
offered to a human. This change is the wiring, not new matching logic.

Proves:
  1. `title_orphans` is a real sync source and reachable through RUNNERS.
  2. It runs LAST — it must see this run's fresh ClickUp tickets and Sprout
     posts, not the previous run's.
  3. It is on the DAILY scheduler, which is the entire point.
  4. OFF BY DEFAULT, and a no-op says so instead of reporting silent success.
  5. Enabled, it calls run(apply=True, no_backup=True) — apply because a dry run
     writes no proposals, no_backup because the script's own backup copies the
     database beside itself and the volume holds 5.4 GB.
  6. A non-zero rc RAISES, so a failed cascade is a reported failure rather than
     a quietly empty queue.
  7. THE SAFETY PIN: the visual cascade (`scripts/run_orphans.py`) DROP-rebuilds
     match_proposals and would destroy all 545 accept stamps. It must never be
     wired as a source. This test fails if anyone adds it.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))
os.environ.setdefault("SESSION_SECRET", "test-secret-never-real")
os.environ.setdefault("KLIPER_DISABLE_AUTH", "1")
os.environ.setdefault("ATTRIBUTION_DB_PATH", "/tmp/title_orphans_src_test.db")
os.environ.pop("TITLE_ORPHANS_ENABLED", None)

from web import scheduler, syncjob  # noqa: E402

FAILED = 0


def check(name, got, want):
    global FAILED
    ok = got == want
    if not ok:
        FAILED += 1
    print(f"  {'ok' if ok else 'FAIL'}: {name}" + ("" if ok else f" — got {got!r}, want {want!r}"))


print("it is a source, and it runs LAST:")
check("registered in SOURCES", "title_orphans" in syncjob.SOURCES, True)
check("reachable through RUNNERS", callable(syncjob.RUNNERS.get("title_orphans")), True)
check("every source has a runner",
      sorted(syncjob.SOURCES), sorted(syncjob.RUNNERS))
check("it is the LAST source — it re-matches against the posts this same run\n"
      "        just pulled, so ordering is correctness, not preference",
      syncjob.SOURCES[-2:], ("title_orphans", "suggest_links"))
check("it runs after clickup (fresh tickets)",
      syncjob.SOURCES.index("title_orphans") > syncjob.SOURCES.index("clickup"), True)
check("and after sprout (fresh posts)",
      syncjob.SOURCES.index("title_orphans") > syncjob.SOURCES.index("sprout"), True)

print()
print("it is on the DAILY tick — the whole point of the change:")
check("scheduler runs it", "title_orphans" in scheduler.SOURCES, True)
check("last of the ingest there too, after the post pull; suggest_links (its consumer) closes",
      scheduler.SOURCES[-2:], ("title_orphans", "suggest_links"))
check("every scheduled source is a known sync source",
      [s for s in scheduler.SOURCES if s not in syncjob.SOURCES], [])

print()
print("THE SAFETY PIN — the visual cascade must never be wired:")
check("run_orphans is NOT a source (it DROP-rebuilds match_proposals and would\n"
      "        destroy all 545 human accept stamps)",
      any("run_orphans" in s or s == "orphans" for s in syncjob.SOURCES), False)
src = (ROOT / "web" / "syncjob.py").read_text()
check("syncjob never imports the DROP-rebuilding cascade",
      "scripts.run_orphans" in src, False)
check("it imports the text tier explicitly",
      "from scripts.run_title_orphans import run" in src, True)

print()
print("off by default, and it SAYS so:")
calls = []
import scripts.run_title_orphans as rto  # noqa: E402

_real = rto.run
rto.run = lambda apply, no_backup=False: (calls.append({"apply": apply, "no_backup": no_backup}), 0)[1]
# The runner imports run() at call time, so patching the module is enough.
syncjob.RUNNERS["title_orphans"]()
check("disabled -> the cascade is NOT called", calls, [])

print()
print("enabled, it applies and does NOT copy the database beside itself:")
os.environ["TITLE_ORPHANS_ENABLED"] = "1"
syncjob.RUNNERS["title_orphans"]()
check("called exactly once", len(calls), 1)
check("apply=True — a dry run would write no proposals", calls[0]["apply"], True)
check("no_backup=True — the script's own backup copies a 5.4 GB database onto\n"
      "        the volume it lives on; off-site backup is backup_r2.py's job",
      calls[0]["no_backup"], True)

print()
print("a failed cascade is REPORTED, never a quietly empty queue:")
rto.run = lambda apply, no_backup=False: 2
raised = None
try:
    syncjob.RUNNERS["title_orphans"]()
except RuntimeError as exc:
    raised = str(exc)
check("non-zero rc raises", raised, "title_orphans exited 2")
rto.run = _real
os.environ.pop("TITLE_ORPHANS_ENABLED", None)

print()
print("FAILED" if FAILED else "PASS", f"({FAILED} failure(s))" if FAILED else "")
sys.exit(1 if FAILED else 0)

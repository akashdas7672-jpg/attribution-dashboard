"""Sync source ORDER — the property that makes A.I.R.-as-a-post-source safe.

`air_posts` is not merely present in the pipeline; its POSITION is load-bearing
in both directions, and nothing else in the codebase enforces that:

  * AFTER `sprout`. air_posts builds an in-memory index of every post_key we
    already hold and declines anything already present. Run it BEFORE sprout and
    that index is a run stale, so A.I.R. and Sprout both try to insert the same
    real post; uq_posts_post_key_metric_src rejects whichever loses the race —
    arbitrary, and different every run.

  * BEFORE `title_orphans`. The cascade matches unlinked tickets against the post
    corpus. A candidate landed this run must be visible to it THIS run.

Order in a tuple is invisible to every other test — reordering the literal breaks
nothing that fails loudly — so it is pinned here, with the reason attached.

No network, no pytest.

    python3 tests/web/test_sync_order.py
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

os.environ["ATTRIBUTION_DB_PATH"] = str(Path(tempfile.mkdtemp(prefix="syncorder_")) / "t.db")

from web import scheduler, syncjob  # noqa: E402

FAILED = 0


def check(name, got, want):
    global FAILED
    ok = got == want
    if not ok:
        FAILED += 1
    print(f"  {'ok' if ok else 'FAIL'}: {name}" + ("" if ok else f" — got {got!r}, want {want!r}"))


def idx(seq, name):
    return seq.index(name) if name in seq else -1


# tests/run_all.py runs every test file in its OWN process, so the tuple read here
# is the module's, not one another test reassigned (tests/web/test_sync.py pins
# syncjob.SOURCES to its own pair at import time — that mutation cannot reach us).
SYNC_SOURCES = tuple(syncjob.SOURCES)

print("the pipeline knows about air_posts at all:")
check("air_posts is a sync source", "air_posts" in SYNC_SOURCES, True)
check("...with a runner registered", "air_posts" in syncjob.RUNNERS, True)
check("every source has a runner and every runner has a source — a source with\n"
      "        no runner is a KeyError mid-sync, a runner with no source is dead code",
      sorted(SYNC_SOURCES), sorted(syncjob.RUNNERS))

print()
print("ORDER, in both directions:")
check("air_posts runs AFTER sprout — it dedups against THIS run's Sprout keys",
      idx(SYNC_SOURCES, "sprout") < idx(SYNC_SOURCES, "air_posts"), True)
check("air_posts runs BEFORE title_orphans — a candidate landed this run must be\n"
      "        matchable this run",
      idx(SYNC_SOURCES, "air_posts") < idx(SYNC_SOURCES, "title_orphans"), True)
check("title_orphans is still the last INGEST source — it must see every other source's\n"
      "        output; the only thing after it is suggest_links, which CONSUMES its leftovers\n"
      "        (the tickets the cascade could not claim) and ingests nothing",
      SYNC_SOURCES[-2:], ("title_orphans", "suggest_links"))

print()
print("the cron scheduler agrees with the full sync — one order, not two:")
check("scheduler runs air_posts too", "air_posts" in scheduler.SOURCES, True)
check("...after sprout",
      idx(scheduler.SOURCES, "sprout") < idx(scheduler.SOURCES, "air_posts"), True)
check("...and before title_orphans",
      idx(scheduler.SOURCES, "air_posts") < idx(scheduler.SOURCES, "title_orphans"), True)
check("every scheduler source is a real sync source — a typo here is a silent\n"
      "        no-op on the cron path only, which is the hardest kind to notice",
      [s for s in scheduler.SOURCES if s not in SYNC_SOURCES], [])
check("the scheduler's relative order matches the full sync's, so a nightly run\n"
      "        and a manual run cannot produce different corpora",
      [s for s in SYNC_SOURCES if s in scheduler.SOURCES], list(scheduler.SOURCES))

print()
print("the visual cascade is STILL not wired — it DROP-rebuilds match_proposals:")
check("scripts/run_orphans.py is not a sync source", "orphans" in SYNC_SOURCES, False)
check("...under any name", [s for s in SYNC_SOURCES if "orphan" in s], ["title_orphans"])

print()
print("wiring it does NOT enable it — the flag does:")
os.environ.pop("AIR_POSTS_ENABLED", None)
from ingest import air_posts  # noqa: E402
check("AIR_POSTS_ENABLED unset -> disabled", air_posts.enabled(), False)
syncjob.RUNNERS["air_posts"]()          # must be a clean no-op, not an exception
check("...and the runner is a clean no-op rather than a crash", True, True)
os.environ["AIR_POSTS_ENABLED"] = "1"
check("set -> enabled", air_posts.enabled(), True)
os.environ.pop("AIR_POSTS_ENABLED", None)

print()
print("FAILED" if FAILED else "PASS", f"({FAILED} failure(s))" if FAILED else "")
sys.exit(1 if FAILED else 0)

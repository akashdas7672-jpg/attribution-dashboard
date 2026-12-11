"""The drive_links phase must be wired, ordered, bounded and safely optional.

The backfill job existed and fixed 220 tickets by hand; this pins the part that
stops the backlog REBUILDING. _run_clickup() passes skip_drive_resolve=True, so
without a phase that resolves links, every new ticket lands with
content.source_drive_url NULL and the review queue goes blank again at the rate
tickets are created.

What is pinned, and why each one would be a silent regression:
  * the phase is registered — an unregistered name in SOURCES is a KeyError at
    3am, not at test time;
  * it runs BEFORE drive_durations, which READS source_drive_url, and before
    the matcher passes, so a link recovered this run is usable this run;
  * the nightly tick lists it too — syncjob.SOURCES alone would mean a full
    manual run fixes links and the scheduled run never does;
  * no CLICKUP_API_TOKEN is a clean no-op, never a failed source;
  * it is deliberately NOT on the dashboard button (see the comment below).

No network, no pytest.

    ./.venv/bin/python tests/web/test_drive_links_phase.py
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

TMP = Path(tempfile.mkdtemp(prefix="dlphase_"))
os.environ["ATTRIBUTION_DB_PATH"] = str(TMP / "t.db")
os.environ["USAGE_DB_PATH"] = str(TMP / "usage.db")
os.environ.pop("CLICKUP_API_TOKEN", None)

from web import scheduler, syncjob  # noqa: E402

FAILED = 0


def check(name, got, want):
    global FAILED
    ok = got == want
    if not ok:
        FAILED += 1
    print(f"  {'ok' if ok else 'FAIL'}: {name}" + ("" if ok else f" — got {got!r}, want {want!r}"))


print("the phase is wired")
check("registered in RUNNERS", "drive_links" in syncjob.RUNNERS, True)
check("listed in a full sync", "drive_links" in syncjob.SOURCES, True)
check("listed on the NIGHTLY tick", "drive_links" in scheduler.SOURCES, True)

print("ordering is load-bearing in both lists")
for label, srcs in (("full sync", syncjob.SOURCES), ("nightly", scheduler.SOURCES)):
    i = srcs.index("drive_links")
    check(f"{label}: before drive_durations (which READS source_drive_url)",
          i < srcs.index("drive_durations"), True)
    check(f"{label}: after clickup (the tickets must exist first)",
          i > srcs.index("clickup"), True)
    if "suggest_links" in srcs:
        check(f"{label}: before suggest_links (matcher sees the asset this run)",
              i < srcs.index("suggest_links"), True)

print("a missing ClickUp token is a clean no-op, not a failed source")
syncjob.RUNNERS["drive_links"]()   # must not raise
check("returned without raising", True, True)

# The dashboard button runs REFRESH_SOURCES. drive_links is capped at 200
# tickets and resolve_drive_link makes up to 2 EXTRA ClickUp calls each, so a
# click could cost hundreds of calls and block the user. Same reasoning that
# keeps drive_durations off the button; it rides the scheduled tick instead.
print("it stays off the human-clicked path")
check("not in REFRESH_SOURCES", "drive_links" in syncjob.REFRESH_SOURCES, False)

print("FAIL" if FAILED else "PASS")
sys.exit(1 if FAILED else 0)

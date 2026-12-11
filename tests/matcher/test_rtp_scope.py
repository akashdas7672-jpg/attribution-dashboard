"""`ready to post` is reachable, opt-in, and WARNS — it is not silently excluded.

WHY IT WAS HELD BACK (ingest/title_candidates.matchable_orphan_where): Pulse
writes ONLY the Live Link custom field — ingest/clickup_write.set_live_link posts
to /task/{id}/field/{FIELD_LIVE_LINK} and never touches status. But a ClickUp-side
automation advances a `ready to post` ticket when that field is set, which moves
an editor's throughput numbers. A false positive there corrupts the very figures
the pilot exists to make trustworthy.

So the risk is real and EXTERNAL to this codebase. The answer is not to hide the
population — it is 1,563 more tickets at 93.4% asset coverage — but to make
entering it deliberate and to tell the reviewer on those cards.

    ./.venv/bin/python tests/matcher/test_rtp_scope.py
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

TMP = Path(tempfile.mkdtemp(prefix="rtp_"))
os.environ["ATTRIBUTION_DB_PATH"] = str(TMP / "t.db")
os.environ["USAGE_DB_PATH"] = str(TMP / "usage.db")
os.environ.pop("SUGGEST_LINKS_SCOPE", None)

from matcher import suggest_links as SL  # noqa: E402
from web import vocab  # noqa: E402

FAILED = 0


def check(name, got, want):
    global FAILED
    ok = got == want
    if not ok:
        FAILED += 1
    print(f"  {'ok' if ok else 'FAIL'}: {name}" + ("" if ok else f" — got {got!r}, want {want!r}"))


print("the default is unchanged — `complete` only")
check("no argument, no env", SL.scope_from_name(), vocab.SCOPE_PILOT)
check("explicitly complete", SL.scope_from_name("complete"), vocab.SCOPE_PILOT)
check("an unknown name does NOT silently widen", SL.scope_from_name("bogus"), vocab.SCOPE_PILOT)

print("RTP is reachable, by name or by env")
check("--scope asset_expected", SL.scope_from_name("asset_expected"), vocab.SCOPE_ASSET_EXPECTED)
check("the friendly aliases work too", SL.scope_from_name("rtp"), vocab.SCOPE_ASSET_EXPECTED)
os.environ["SUGGEST_LINKS_SCOPE"] = "asset_expected"
check("SUGGEST_LINKS_SCOPE drives the nightly phase",
      SL.scope_from_name(), vocab.SCOPE_ASSET_EXPECTED)
os.environ.pop("SUGGEST_LINKS_SCOPE")

print("the wider scope really does include ready to post")
check("asset_expected contains RTP", vocab.STATUS_READY_TO_POST in vocab.SCOPE_ASSET_EXPECTED, True)
check("...and the pilot scope does NOT", vocab.STATUS_READY_TO_POST in vocab.SCOPE_PILOT, False)

print("the orphan predicate widens with it")
from ingest.title_candidates import matchable_orphan_where  # noqa: E402

w_pilot = matchable_orphan_where(vocab.SCOPE_PILOT)
w_wide = matchable_orphan_where(vocab.SCOPE_ASSET_EXPECTED)
check("the pilot SQL excludes RTP", "ready to post" in w_pilot, False)
check("the wide SQL includes it", "ready to post" in w_wide, True)

print("FAIL" if FAILED else "PASS")
sys.exit(1 if FAILED else 0)

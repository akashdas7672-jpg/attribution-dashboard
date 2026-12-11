"""A scoring pass refuses to start while a human is reviewing.

WHY A GATE AND NOT A NOTE. On 2026-10-05 I started a suggest_links pass during
the operator's review session, having committed earlier the same day not to run
heavy jobs during their sessions. It handed 14 already-affirmed tickets 32 fresh
`pending` rows and re-offered 11 affirmed posts through 41 more.

TWO LAYERS, and they do different work:
  * the pass RE-READS the linked set before writing, so an overlap cannot
    corrupt state (tests/matcher/test_pass_does_not_race_reviewer);
  * this gate stops the overlap HAPPENING, because corrupted state was not the
    only cost — a reviewer watching counts move under them cannot tell a bug
    from their own click.

Two deliberate exits: `--force` runs anyway (the operator asking IS the
authorisation), and a dry run never blocks, because measuring must never be
gated — the same rule that already exempts dry runs from the freshness fence.

    ./.venv/bin/python tests/matcher/test_reviewer_active_gate.py
"""
from __future__ import annotations

import os
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

TMP = Path(tempfile.mkdtemp(prefix="revgate_"))
os.environ["ATTRIBUTION_DB_PATH"] = str(TMP / "t.db")
os.environ["USAGE_DB_PATH"] = str(TMP / "usage.db")
os.environ["SUGGEST_LINKS_ENABLED"] = "1"

from db import db  # noqa: E402
import matcher.suggest_links as SL  # noqa: E402

FAILED = 0


def check(name, got, want):
    global FAILED
    ok = got == want
    if not ok:
        FAILED += 1
    print(f"  {'ok' if ok else 'FAIL'}: {name}" + ("" if ok else f" — got {got!r}, want {want!r}"))


db.init_db()


def set_decision(minutes_ago, who="joe@agency.com"):
    """Put one human decision `minutes_ago` into the past."""
    at = (datetime.now(timezone.utc) - timedelta(minutes=minutes_ago)).isoformat()
    with db.get_connection() as c:
        c.execute("DELETE FROM link_suggestions")
        c.execute(
            "INSERT INTO link_suggestions (suggestion_id, content_id, post_id, "
            "permalink, score, band, rank, status, proposed_at, generated_by, "
            "decided_by, decided_at) VALUES ('s1','c1','air:IG:p1','https://x/p1',"
            "0.9,'suggested',0,'affirmed','2026-05-01','t',?,?)", (who, at))
        c.commit()


print(f"the window is named: REVIEWER_ACTIVE_MINUTES = {SL.REVIEWER_ACTIVE_MINUTES}")
check("it is a real duration, not zero", SL.REVIEWER_ACTIVE_MINUTES > 0, True)

print("\n1. a decision JUST now blocks the pass")
set_decision(1)
st = SL.run()
check("the run is skipped", bool(st.get("skipped")), True)
check("...and SAYS why, naming the count", "1 suggestion(s)" in (st.get("skipped") or ""), True)
check("...and names the remedy", "--force" in (st.get("skipped") or ""), True)
check("🔴 it scored nothing", st.get("tickets"), 0)

print("\n2. an OLD decision does not block")
set_decision(SL.REVIEWER_ACTIVE_MINUTES + 10)
st = SL.run()
check("the run proceeds", bool(st.get("skipped")), False)

print("\n3. --force runs anyway — the operator asking IS the authorisation")
set_decision(1)
st = SL.run(force=True)
check("forced run is not skipped", bool(st.get("skipped")), False)

print("\n4. a DRY run never blocks — measuring must never be gated")
set_decision(1)
st = SL.run(dry_run=True)
check("dry run proceeds", bool(st.get("skipped")), False)
# positive control: the same state DID block the real run in section 1.
check("positive control: that same state blocks a real run",
      bool(SL.run().get("skipped")), True)

print("\n5. an AUTOMATED decider is not a human and must not block")
set_decision(1, who="autodrain")
st = SL.run()
check("a non-email decider does not block",
      bool(st.get("skipped")), False)

print("FAIL" if FAILED else "PASS")
sys.exit(1 if FAILED else 0)

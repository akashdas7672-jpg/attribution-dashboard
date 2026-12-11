"""A missing `eff_platform` is a CALLER BUG, not an absent value.

WHAT IT COST (2026-10-03). `eff_platform` is an ALIAS that matchable_orphans
computes — LOWER(COALESCE(platform, title_platform)) — not a column. The
backtest selected `content.*`, so the alias was absent, `_eff_platform()`
swallowed the KeyError and returned None, no platform scope was added, and an
883-pair backtest ran for an hour measuring the OLD behaviour while reporting it
as the new one.

The giveaway was that sibling_not_exact came back EXACTLY unchanged: 123 -> 123.
Not "barely moved" — identical, which is the signature of a change that never
executed rather than one that did not help. It read as "platform scoping does
nothing" when the truth was "platform scoping never ran".

So the degradation is now LOUD: counted, and announced once on stderr.

    ./.venv/bin/python tests/matcher/test_eff_platform_alias.py
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

TMP = Path(tempfile.mkdtemp(prefix="effplat_"))
os.environ["ATTRIBUTION_DB_PATH"] = str(TMP / "t.db")
os.environ["USAGE_DB_PATH"] = str(TMP / "usage.db")

from matcher import suggest_links as SL  # noqa: E402

FAILED = 0


def check(name, got, want):
    global FAILED
    ok = got == want
    if not ok:
        FAILED += 1
    print(f"  {'ok' if ok else 'FAIL'}: {name}" + ("" if ok else f" — got {got!r}, want {want!r}"))


print("a row WITH the alias scopes to that platform")
withal = {"content_id": "t", "date_done": "2026-06-10", "title_month": None,
          "eff_platform": "facebook"}
check("platforms present", SL.ticket_scope(withal, 3, 21).get("platforms"), ["FB"])

print("a row WITHOUT it does not silently scope to nothing — it COUNTS the gap")
before = SL._EFF_PLATFORM_MISSING
noal = {"content_id": "t", "date_done": "2026-06-10", "title_month": None}
sc = SL.ticket_scope(noal, 3, 21)
check("no platforms key (scoping cannot apply)", "platforms" in sc, False)
check("and the caller bug is COUNTED", SL._EFF_PLATFORM_MISSING > before, True)

print("the graded rows CARRY the alias — checked behaviourally, not by grep")
# This used to assert the SQL text inside backtest.py. That guarantee moved:
# the backtest no longer writes its own query, it reads the one shared
# projection (ingest/title_candidates.TICKET_PROJECTION). Asserting the row it
# actually receives is both stronger and immune to where the SQL lives.
import tempfile as _tf  # noqa: E402

os.environ["ATTRIBUTION_DB_PATH"] = str(Path(_tf.mkdtemp()) / "t2.db")
from db import db as _db  # noqa: E402
from matcher import backtest as _BT  # noqa: E402
from web import vocab as _vocab  # noqa: E402

_db.init_db()
_c = _db.get_connection()
_c.execute("INSERT INTO content(content_id,origin,pipeline,clickup_status,title,title_hook,"
           "platform,title_format,date_done) VALUES('tz','clickup','main','complete','T','h',"
           "'facebook','reel','2026-06-01')")
_c.execute("INSERT INTO posts(post_id,content_id,platform,permalink,source) "
           "VALUES('pz','tz','facebook','https://www.facebook.com/reel/1/','clickup')")
_c.commit()
_rows = _BT._confirmed_pairs(_c, _vocab.SCOPE_PILOT, None)
check("the backtest's graded rows include eff_platform",
      "eff_platform" in _rows[0].keys(), True)
check("...with the real value, so scoping can apply", _rows[0]["eff_platform"], "facebook")
# Behavioural, not textual: the expression moved into
# ingest.predicates.eff_platform_sql on 2026-10-03, and a grep for the old
# literal would fail for the right reason while telling you nothing.
from ingest import predicates as _P  # noqa: E402
from ingest import title_candidates as _TC2  # noqa: E402

check("the projection and the allowlist share ONE expression",
      (_P.eff_platform_sql() in _TC2.TICKET_PROJECTION,
       _P.matchable_platform_sql() in _TC2.matchable_orphan_where(_vocab.SCOPE_PILOT)),
      (True, True))
_c.close()

print("an EXPLICIT null platform is still a legitimate absence, not a bug")
nullal = {"content_id": "t", "date_done": "2026-06-10", "title_month": None,
          "eff_platform": None}
n_before = SL._EFF_PLATFORM_MISSING
check("no platforms key", "platforms" in SL.ticket_scope(nullal, 3, 21), False)
check("and it is NOT counted as a caller bug", SL._EFF_PLATFORM_MISSING, n_before)

print("FAIL" if FAILED else "PASS")
sys.exit(1 if FAILED else 0)

"""web/handles.py — the ONE flagship definition, and that api.py still serves it.

No network, no pytest. Run directly:
    ./.venv/bin/python tests/web/test_handles.py

WHY THIS EXISTS
---------------
`FOUNDER_MAIN_HANDLES` was defined in `web/api.py`, and four other modules kept a
hand-copied twin because importing `web.api` from them is a cycle. The copies
were held together by drift tests remembering to exist — and one of them,
`ingest/candidates.MAIN_HANDLES`, has held ONE string where the app holds four
for as long as it has existed. Nothing caught that, because nothing pinned it.

Extracting to a leaf module removes the REASON for the copies. These tests pin
the two things that extraction must not break:

  1. The VALUES are byte-identical to what api.py used to define. A "move" that
     quietly changes the flagship cohort would silently re-scope every deck,
     every leaderboard, and the A.I.R. tier stamp all at once.
  2. `web.api` still EXPORTS the same names, because ~8 modules and several
     tests import them from there and none of them should have to change.

Also pins the leaf property itself: `web/handles.py` must not import `web.api`
or `db`, or an ingest script that imports it drags the whole FastAPI app into a
cron job — which is the exact cost that produced the copies.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))
os.environ.setdefault("SESSION_SECRET", "test-secret-never-real")
os.environ.setdefault("KLIPER_DISABLE_AUTH", "1")

from web import handles  # noqa: E402

FAILED = 0


def check(name, got, want):
    global FAILED
    ok = got == want
    if not ok:
        FAILED += 1
    print(f"  {'ok' if ok else 'FAIL'}: {name}" + ("" if ok else f" — got {got!r}, want {want!r}"))


print("the values, pinned literally (a 'move' must not re-scope any cohort):")
check("the flagship set", handles.FOUNDER_MAIN_HANDLES,
      {"founder prime", "founder pr-i-me", "founderhq", "founderprime"})
check("the clips account", handles.VIDEO_EXPERIENCE_HANDLES, {"founderhq video experience"})
check("tier order", handles.TIER_ORDER,
      ("founder_main", "video_experience", "international", "alt"))
check("intl keyword count", len(handles.INTL_KEYWORDS), 13)

print()
print("tier resolution — international is checked FIRST, on purpose:")
check("the flagship, lowercase", handles.tier("founderhq"), "founder_main")
check("the flagship, display form", handles.tier("Founder Pr-I-Me"), "founder_main")
check("the clips account is its own tier",
      handles.tier("FounderHQ Video Experience"), "video_experience")
check("a localized variant CONTAINS 'founderhq' but is not the flagship",
      handles.tier("founderhqespanol"), "international")
check("a handle written entirely in Arabic script is caught with no Latin keyword",
      handles.tier("المؤسس الأول"), "international")
check("everything else is alt", handles.tier("someRandomClipsPage"), "alt")
check("None is alt, not a crash", handles.tier(None), "alt")
check("empty string is alt", handles.tier(""), "alt")

print()
print("is_flagship is STRICT — this is what stamps A.I.R. rows:")
check("the flagship", handles.is_flagship("founderhq"), True)
check("case-insensitive", handles.is_flagship("FOUNDERHQ"), True)
check("the clips account is NOT flagship", handles.is_flagship("FounderHQ Video Experience"), False)
check("a localized variant is NOT flagship", handles.is_flagship("founderhqbrazil"), False)
check("None is NOT flagship", handles.is_flagship(None), False)

print()
print("web.api still exports the same names, so no caller has to change:")
from web import api  # noqa: E402

check("FOUNDER_MAIN_HANDLES", api.FOUNDER_MAIN_HANDLES, handles.FOUNDER_MAIN_HANDLES)
check("VIDEO_EXPERIENCE_HANDLES", api.VIDEO_EXPERIENCE_HANDLES, handles.VIDEO_EXPERIENCE_HANDLES)
check("INTL_KEYWORDS", api.INTL_KEYWORDS, handles.INTL_KEYWORDS)
check("TIER_ORDER", api.TIER_ORDER, handles.TIER_ORDER)
check("TIER_FOUNDER_MAIN", api.TIER_FOUNDER_MAIN, "founder_main")
check("_tier is the same resolver", api._tier("founderhqespanol"), "international")
check("_is_international still reachable", api._is_international("founderhqlatam"), True)
check("_has_intl_script still reachable", api._has_intl_script("عربي"), True)

print()
print("the flagship SQL clause is unchanged (params are sorted, so order is stable):")
clause, params = api._flagship_handle_clause()
check("clause shape", clause, "LOWER(p.handle) IN (?, ?, ?, ?)")
check("params are the sorted flagship set", params, sorted(handles.FOUNDER_MAIN_HANDLES))

print()
print("handles.py is a LEAF — importing it must not pull in the app:")
src = (ROOT / "web" / "handles.py").read_text()
for forbidden in ("from web.api", "import web.api", "from db import", "import fastapi",
                  "from fastapi"):
    check(f"no {forbidden!r}", forbidden in src, False)
check("only stdlib typing is imported",
      [ln for ln in src.splitlines()
       if ln.startswith("import ") or (ln.startswith("from ") and "import" in ln)],
      ["from __future__ import annotations", "from typing import Optional"])

print()
print("the copies that motivated this still agree (they are now fixable, not fixed):")
from web import deck_facebook  # noqa: E402

check("deck_facebook.FB_MAIN_HANDLES still matches",
      set(deck_facebook.FB_MAIN_HANDLES), set(handles.FOUNDER_MAIN_HANDLES))
from web import second_chances  # noqa: E402

check("second_chances._MAIN_HANDLES still matches",
      set(second_chances._MAIN_HANDLES), set(handles.FOUNDER_MAIN_HANDLES))
from ingest import candidates  # noqa: E402

check("ingest/candidates.MAIN_HANDLES is STILL the narrow 1-string list — this is\n"
      "        the known drift, and widening it changes which posts the text cascade\n"
      "        considers, so it belongs to the PR that can dry-run that change",
      tuple(candidates.MAIN_HANDLES), ("founder pr-i-me",))

print()
print("FAILED" if FAILED else "PASS", f"({FAILED} failure(s))" if FAILED else "")
sys.exit(1 if FAILED else 0)

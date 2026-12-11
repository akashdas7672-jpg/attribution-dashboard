"""Static pins for the submit screen's SC status sourcing (house pattern:
parse the JSX — no JS runtime in the suite; see tests/web/test_sc_ui_pins.py).

The 2026-08-11 400 ("Status not found"): a second-chance draft files in a
PLATFORM list, but the Status select offered — and the server validated —
the Parent Events pipeline, whose "ready to post" no platform list has.
ClickUp refused the whole create over it. The select must therefore source
from ctx.sc_statuses while an SC draft is active, and the seed must follow
the same split, so the option that arms the 400 is never offerable.
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

JSX = (ROOT / "web" / "ui-next" / "screens-submit.jsx").read_text(encoding="utf-8")


def test_status_select_sources_from_the_platform_set_for_sc_drafts():
    # The derivation keys on scDraft and prefers ctx.sc_statuses…
    assert re.search(
        r"const statuses = \(scDraft && ctx && ctx\.sc_statuses && ctx\.sc_statuses\.length",
        JSX), "the Status options must come from ctx.sc_statuses while an SC draft is active"
    # …and falls back to the full pipeline set when unavailable (null), so a
    # failed folder fetch degrades to the server-validated path, never a dead form.
    assert re.search(r"\? ctx\.sc_statuses : \(ctx && ctx\.statuses\)", JSX)


def test_status_seed_follows_the_same_split():
    # The seed effect keys on ctx AND scDraft (a stale closure over scDraft is
    # exactly how the wrong pipeline's entry would get seeded)…
    m = re.search(
        r"useEffect\(\(\) => \{\s*if \(!ctx\) return;"
        r"[\s\S]{0,400}?\}, \[ctx, scDraft\]\);", JSX)
    assert m, "the status seed must be its own effect, keyed on [ctx, scDraft]"
    # …and picks the SC default under a draft, never overwriting a pick.
    assert "scDraft ? ctx.sc_default_status : ctx.default_status" in m.group(0)
    assert re.search(r"f\.status \? f :", m.group(0)), "an operator's pick is never overwritten"


def main() -> int:
    tests = [test_status_select_sources_from_the_platform_set_for_sc_drafts,
             test_status_seed_follows_the_same_split]
    failed = 0
    for fn in tests:
        try:
            fn()
            print(f"  PASS: {fn.__name__}")
        except AssertionError as exc:
            failed += 1
            print(f"  FAIL: {fn.__name__}: {exc}")
    print("ALL PASSED" if not failed else f"{failed} TEST(S) FAILED")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())

"""Home-list platform mapping — the no_platform drop that hid every
machine-drafted Second-Chance ticket from ingest.

No network, no pytest. Run directly:
    ./.venv/bin/python tests/ingest/test_clickup_homelist.py

Production diagnosis (2026-08-10): ClickUp populates a task's `locations`
array only for EXTRA-list associations. A ticket HOMED in a platform list
streams with locations=[] — task_platforms() returned [], run() dropped it at
no_platform, and sc_provenance/build_plan never ran. The census read
sc_origin field=0 while ticket 86e2kycpq carried a live, verified field.

Pins:
  1. THE FIX — platform home + empty locations resolves to that platform.
  2. PE-HOMED CONTROL — a Parent-Events-homed ticket with platform
     associations resolves EXACTLY as before (home contributes nothing;
     order preserved, locations first).
  3. NON-PLATFORM-HOME CONTROL — an unmapped home + no locations stays [].
  4. Home + same-platform association de-dupes (no double admission).
  5. platform_filter still filters the merged set.
  6. by_name fallback works for the home list too.
"""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

_TMP = tempfile.mkdtemp(prefix="clickup_homelist_test_")
os.environ["ATTRIBUTION_DB_PATH"] = str(Path(_TMP) / "test_attribution.db")
os.environ.setdefault("CLICKUP_API_TOKEN", "test-token")
os.environ.setdefault("CLICKUP_WORKSPACE_ID", "9999")
os.environ.setdefault("CLICKUP_PLATFORMS_FOLDER_ID", "8888")

from ingest.clickup import task_platforms  # noqa: E402

BY_ID = {"101": "instagram", "102": "facebook", "103": "tiktok"}
BY_NAME = {"instagram": "instagram", "facebook": "facebook", "tiktok": "tiktok"}
PE_LIST = {"id": "929999999012", "name": "Parent Events"}


def task(home, locations):
    return {"id": "t1", "list": home, "locations": locations}


def test_platform_home_with_empty_locations_is_admitted():
    t = task({"id": "101", "name": "Instagram"}, [])
    assert task_platforms(t, BY_ID, BY_NAME) == ["instagram"], (
        "a ticket HOMED in a platform list with locations=[] must resolve to "
        "that platform — this is the machine-drafted SC ticket shape the "
        "ingest dropped at no_platform (86e2kycpq, field=0 census)"
    )


def test_pe_homed_ticket_resolves_exactly_as_before():
    t = task(PE_LIST, [{"id": "102", "name": "Facebook"}, {"id": "103", "name": "TikTok"}])
    assert task_platforms(t, BY_ID, BY_NAME) == ["facebook", "tiktok"], (
        "a Parent-Events-homed ticket must keep its exact pre-fix resolution "
        "— the PE home maps to nothing and locations order is preserved"
    )


def test_non_platform_home_stays_empty():
    t = task({"id": "777", "name": "Random Ops List"}, [])
    assert task_platforms(t, BY_ID, BY_NAME) == [], (
        "an unmapped home list must not admit the ticket — only platform "
        "homes gained admission"
    )


def test_pe_homed_with_empty_locations_stays_out():
    # THE event-clip shape — the highest-volume platform-less shape in
    # production. PE is never in the folder-built maps today; this control
    # exists so that if PE ever leaks into by_id/by_name, the flip of
    # hundreds of event clips from pipeline='event' to admitted platform
    # tickets fails a test instead of shipping silently (review F4).
    t = task(PE_LIST, [])
    assert task_platforms(t, BY_ID, BY_NAME) == [], (
        "a Parent-Events-homed ticket with no platform associations must "
        "stay out of platform admission — event clips are not platform "
        "publishes"
    )


def test_home_deduped_against_same_platform_association():
    t = task({"id": "101", "name": "Instagram"}, [{"id": "101", "name": "Instagram"}])
    assert task_platforms(t, BY_ID, BY_NAME) == ["instagram"], (
        "home + association to the SAME platform list must not double-admit"
    )


def test_home_appends_after_locations_for_cross_listed_home():
    # A platform-homed ticket cross-associated to other platforms: locations
    # first (existing order), home platform appended — an ADDITION, surfaced
    # in the blast-radius diff, never a reorder of what was already there.
    t = task({"id": "101", "name": "Instagram"}, [{"id": "102", "name": "Facebook"}])
    assert task_platforms(t, BY_ID, BY_NAME) == ["facebook", "instagram"]


def test_platform_filter_applies_to_merged_set():
    t = task({"id": "101", "name": "Instagram"}, [{"id": "102", "name": "Facebook"}])
    assert task_platforms(t, BY_ID, BY_NAME, "instagram") == ["instagram"]
    assert task_platforms(t, BY_ID, BY_NAME, "facebook") == ["facebook"]


def test_home_by_name_fallback():
    t = task({"id": "999-new-id", "name": "TikTok"}, [])
    assert task_platforms(t, BY_ID, BY_NAME) == ["tiktok"], (
        "the home list must get the same by_name fallback locations get "
        "(list ids rotate; names are the operator-visible identity)"
    )


def main() -> int:
    tests = [test_platform_home_with_empty_locations_is_admitted,
             test_pe_homed_ticket_resolves_exactly_as_before,
             test_non_platform_home_stays_empty,
             test_pe_homed_with_empty_locations_stays_out,
             test_home_deduped_against_same_platform_association,
             test_home_appends_after_locations_for_cross_listed_home,
             test_platform_filter_applies_to_merged_set,
             test_home_by_name_fallback]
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

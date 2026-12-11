"""Stories, ads and replies are refused at INGEST, not filtered at read time.

Run: ./.venv/bin/python tests/ingest/test_sprout_refuses_non_corpus.py

THE STANDARD (operator, 2026-09-25): stories and replies are not relevant to
these views and must not sit in the database vestigially, "in a way that could
confuse yourself down the road or be at all unclear/dissonance producing."

That is not a style preference, it is the fix for a concrete failure. 2,395
story rows were ingested and then filtered back out at read time, inside a
`posts` table whose entire purpose is to mirror A.I.R.'s corpus. Every
reconciliation counted them as posts A.I.R. was missing, and one of those counts
(1,835 on the main Instagram handle) was reported as an A.I.R. coverage gap that
did not exist.

So the ingest refuses them, and this file pins the two things that would let the
problem back in:
  * the refusal actually happens, per format;
  * the ingest's list and the API's lists do not drift apart — if a format is
    hidden from every view but still stored, the gap arithmetic breaks again.
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

_TMP = tempfile.mkdtemp(prefix="sprout_refuse_")
os.environ["ATTRIBUTION_DB_PATH"] = str(Path(_TMP) / "t.db")

from ingest import sprout  # noqa: E402
from web import api  # noqa: E402

FAILS: list[str] = []


def check(name: str, got, want) -> None:
    if got != want:
        FAILS.append(f"{name}: got {got!r}, want {want!r}")


PROFILE = {"id": "123", "network": "instagram", "name": "Founder Pr-I-Me",
           "native_id": "9", "link": "https://instagram.com/founderhq"}


def record(post_type: str, guid: str = "g1") -> dict:
    return {
        "guid": guid,
        "post_type": post_type,
        "created_time": "2026-06-05T12:00:00Z",
        "perma_link": f"https://www.instagram.com/p/{guid}/",
        "text": "hello",
        "customer_profile_id": "123",
        "metrics": {"lifetime": {"impressions": 10, "video_views": 5}},
    }


def test_each_refused_format_produces_no_row():
    for fmt in sorted(sprout.NOT_INGESTED_FORMATS):
        plan = sprout.build_plan(record(fmt), PROFILE, "2026-06-08T00:00:00+00:00",
                                 "2026-06-08T00:00:00+00:00")
        check(f"{fmt} refused", plan["valid"], False)
    print(f"  ok: all {len(sprout.NOT_INGESTED_FORMATS)} non-corpus formats are refused at ingest")


def test_a_real_post_is_still_ingested():
    for fmt in ("INSTAGRAM_REEL", "INSTAGRAM_MEDIA", "FACEBOOK_POST", "TWEET", "TIKTOK_VIDEO"):
        plan = sprout.build_plan(record(fmt), PROFILE, "2026-06-08T00:00:00+00:00",
                                 "2026-06-08T00:00:00+00:00")
        check(f"{fmt} still ingested", plan["valid"], True)
    print("  ok: real post formats are unaffected")


def test_the_ingest_and_the_api_agree():
    """The failure mode of these drifting apart is SILENT: rows accumulate that
    no view shows and every reconciliation counts as a gap. So the ingest must
    refuse exactly what the API hides — no more, no less."""
    hidden = set(api.NON_CORPUS_FORMATS) | set(api.EXCLUDED_FORMATS)
    refused = set(sprout.NOT_INGESTED_FORMATS)
    check("nothing hidden is still stored", sorted(hidden - refused), [])
    check("nothing refused is still shown", sorted(refused - hidden), [])
    print("  ok: ingest refuses exactly what the API hides — the two lists cannot drift")


def test_a_refused_row_never_reaches_the_writer():
    """`write_plan` is the only writer, and it is gated on the same flag — so an
    invalid plan cannot be written even by a caller that forgets to check."""
    plan = sprout.build_plan(record("INSTAGRAM_STORY"), PROFILE,
                             "2026-06-08T00:00:00+00:00", "2026-06-08T00:00:00+00:00")

    class Boom:
        def execute(self, *a, **k):
            raise AssertionError("write_plan touched the database for a refused row")

    sprout.write_plan(Boom(), plan)   # must be a no-op, not a write
    print("  ok: write_plan is a no-op for a refused row — no writer bypass")


if __name__ == "__main__":
    for fn in (test_each_refused_format_produces_no_row,
               test_a_real_post_is_still_ingested,
               test_the_ingest_and_the_api_agree,
               test_a_refused_row_never_reaches_the_writer):
        fn()
    if FAILS:
        print("\nFAIL\n  " + "\n  ".join(FAILS))
        sys.exit(1)
    print("\nPASS")

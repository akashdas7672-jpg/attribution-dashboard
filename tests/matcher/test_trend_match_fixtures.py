"""Acceptance test — the 9 REAL fixture trends against the REAL frozen corpus (Slice 3).

Pins the outcome the build targets: World Cup = Tier A, Black Ops 2 = Tier B (alias-
dependent, via Call of Duty), the other seven = abstain — including the Big Brother
sense-guard abstain (the cautionary case). Also verifies no claim ever says "Founder said".

Runs against data/title_index/*.gz (committed). Builds a small FTS cache once into the
system temp dir and reuses it (version-checked). If the gz is absent, the test SKIPS
cleanly rather than failing.

Run: ./.venv/bin/python tests/matcher/test_trend_match_fixtures.py
"""
from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

GZ = ROOT / "data" / "title_index" / "passages.jsonl.gz"
if not GZ.is_file():
    print(f"SKIP — frozen transcript index not present ({GZ}); acceptance test needs the committed gz")
    sys.exit(0)

from matcher.trend_corpus.corpus_index import CorpusIndex  # noqa: E402
from matcher.trend_corpus.match import match_trend  # noqa: E402
from matcher.trend_corpus.anchors import load_alias_table  # noqa: E402

FAILURES = []


def check(name, got, want):
    if got != want:
        FAILURES.append(f"{name}: got {got!r}, want {want!r}")


def check_true(name, cond, note=""):
    if not cond:
        FAILURES.append(f"{name}: {note}")


CACHE = Path(tempfile.gettempdir()) / "trend_corpus_test_index.db"
idx = CorpusIndex(cache_path=CACHE).ensure()
TABLE = load_alias_table()
FX = json.load(open(ROOT / "tests" / "fixtures" / "trend_report_2026-07-10.json"))

EXPECT = {
    "world-cup-soccer-2026": ("A", None),
    "black-ops-2-gaming": ("B", None),
    "catinthehat-animation": ("abstain", "too_few_videos"),
    "animation-movie-edit-sounds": ("abstain", "no_anchor"),
    "evil-dead-burn-film": ("abstain", "no_evidence"),
    "nba-summer-league-rookies": ("abstain", "no_evidence"),
    "valko-was-framed-drama": ("abstain", "no_evidence"),
    "bb28-big-brother": ("abstain", "sense_guard_failed"),   # THE cautionary case
    "raising-kanan-premiere": ("abstain", "no_evidence"),
}

results = {}
for t in FX["unmatched_trends"]:
    r = match_trend(t["trend_name"], idx, None, TABLE)
    results[t["id"]] = r
    want_tier, want_reason = EXPECT[t["id"]]
    check(f"{t['id']}: tier", r.tier, want_tier)
    if want_reason is not None:
        check(f"{t['id']}: reason", r.abstain_reason, want_reason)
    # honesty invariant: never "Founder said"
    check_true(f"{t['id']}: no 'Founder said'", "founder said" not in (r.claim or "").lower())

# tally: exactly 1 Tier A, 1 Tier B, 7 abstain
tiers = [r.tier for r in results.values()]
check("count Tier A", tiers.count("A"), 1)
check("count Tier B", tiers.count("B"), 1)
check("count abstain", tiers.count("abstain"), 7)

# World Cup Tier A names a real video + surfaces coverage_through + honest framing
wc = results["world-cup-soccer-2026"]
check_true("wc: claim on Founder's channel", "on founder's channel" in (wc.claim or "").lower())
check_true("wc: claim names a real video title", 'World Cup' in (wc.claim or ""))
# Pin the BEHAVIOR (the receipt surfaces the index's coverage line), not a date
# literal — the literal broke the suite on the first real index refresh.
from matcher.trend_corpus import index_store as _ist
check("wc: coverage_through surfaced", wc.coverage_through, _ist.coverage_through())
check_true("wc: channel_material carries upload_date",
           all(i.get("upload_date") for i in wc.channel_material))

# Black Ops Tier B is alias-derived (Call of Duty) and >= 3 videos
bo = results["black-ops-2-gaming"]
check_true("bo: alias noted (call of duty via black ops)",
           "call of duty" in (bo.claim or "").lower() and "black ops" in (bo.claim or "").lower())
check_true("bo: alias-tagged evidence", any(i["alias_of"] == "black ops" for i in bo.channel_material))
check_true("bo: >=3 distinct videos", len({i["vid"] for i in bo.channel_material}) >= 3)

# Big Brother abstains with the guard explicitly recorded unsatisfied
bb = results["bb28-big-brother"]
check_true("bb: sense guard recorded", bb.sense_guard is not None)
check_true("bb: guard unsatisfied", bb.sense_guard and not bb.sense_guard["satisfied"])

idx.close()

if FAILURES:
    print(f"FAIL ({len(FAILURES)}):")
    for f in FAILURES:
        print("  -", f)
    sys.exit(1)
print("OK — 9 real fixtures: 1 Tier A (World Cup), 1 Tier B (Black Ops->CoD), 7 abstain, no 'Founder said'")

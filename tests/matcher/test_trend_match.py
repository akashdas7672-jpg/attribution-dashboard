"""Tests for matcher/trend_corpus/match.py — the tier logic (Slice 3).

Synthetic corpus, real alias table. Pins Tier A (title + corroboration + guard),
Tier B (>=3 guarded videos, incl. the Black Ops->Call of Duty alias), and the abstain
family (no_anchor / no_evidence / too_few_videos / sense_guard_failed = the Big Brother
case). Also pins the honesty rules: "on Founder's channel" never "Founder said", archival
labelling, distinct channel_material vs published_packaging.

No network. Run: ./.venv/bin/python tests/matcher/test_trend_match.py
"""
from __future__ import annotations

import gzip
import json
import sqlite3
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

from matcher.trend_corpus import index_store  # noqa: E402
from matcher.trend_corpus.corpus_index import CorpusIndex, load_content_hooks  # noqa: E402
from matcher.trend_corpus.match import match_trend  # noqa: E402
from matcher.trend_corpus.anchors import load_alias_table  # noqa: E402

FAILURES = []


def check(name, got, want):
    if got != want:
        FAILURES.append(f"{name}: got {got!r}, want {want!r}")


def check_true(name, cond, note=""):
    if not cond:
        FAILURES.append(f"{name}: {note}")


# --------------------------------------------------------------------------- #
# synthetic corpus exercising every tier + guard + alias + archival
# --------------------------------------------------------------------------- #
TMP = Path(tempfile.mkdtemp())
IDX = TMP / "idx"
IDX.mkdir()
VIDEOS = [
    # Tier A: World Cup — title match + soccer sense in title & passage (2022 = archival)
    ["vTA", "My World Cup Predictions, Soccer in the US", "20221216"],
    # Tier B via alias call-of-duty (2026 videos present -> NOT archival_only).
    # vB1 carries the LEGACY truncated-ISO date ('2026-03-', day destroyed by the old
    # build's [:8]) and is the most recent; vB3 is compact February. Raw string compare
    # ranks '20260201' above '2026-03-' ('-' < '0'), so an unfixed sort puts February
    # first and March can fall off the _K_EVIDENCE cut.
    ["vB1", "Business Talk in Sydney", "2026-03-"],
    ["vB2", "Q&A on the Future", "20210101"],
    ["vB3", "Keynote 2026", "20260201"],
    # Big Brother — sibling sense only (no reality-TV co-term) -> guard fails
    ["vG1", "My Family Story", "20180101"],
    ["vG2", "Growing Up", "20190101"],
    ["vG3", "Siblings and Hustle", "20200101"],
    # Evil Dead — single video -> too_few_videos
    ["vE1", "Horror Movie Takes", "20210101"],
]
PASSAGES = [
    ["vTA", 63, "what got me going in 94 world cup soccer in the US changed everything"],
    ["vB1", 12, "honestly i played call of duty last night and it reminded me of business"],
    ["vB2", 30, "call of duty is my game when i need to decompress"],
    ["vB3", 5, "i still love call of duty even now"],
    ["vG1", 8, "my big brother taught me everything about work ethic"],
    ["vG2", 3, "growing up my big brother was my hero"],
    ["vG3", 1, "big brother energy is real when you lead"],
    ["vE1", 2, "evil dead burn was the scariest thing i saw"],
]
with gzip.open(IDX / "videos.jsonl.gz", "wt", encoding="utf-8") as f:
    for v in VIDEOS:
        f.write(json.dumps(v) + "\n")
with gzip.open(IDX / "passages.jsonl.gz", "wt", encoding="utf-8") as f:
    for p in PASSAGES:
        f.write(json.dumps(p) + "\n")
# coverage_through drives the archival boundary (archival == before the coverage YEAR),
# so the fixture states it rather than leaning on a default.
(IDX / "index_meta.json").write_text(json.dumps(
    {"index_version": 1, "coverage_through": "2026-03-31"}))
idx = CorpusIndex(index_dir=IDX, cache_path=TMP / "cache.db").ensure()
TABLE = load_alias_table()

# synthetic published packaging
conn = sqlite3.connect(":memory:")
conn.row_factory = sqlite3.Row
conn.execute("""CREATE TABLE content (content_id TEXT, title TEXT, title_hook TEXT, platform TEXT,
                clickup_task_id TEXT, clickup_url TEXT, source_drive_url TEXT,
                went_live_at TEXT, date_done TEXT)""")
conn.execute("""INSERT INTO content VALUES ('c1','[IG] World Cup reel','World Cup reel','instagram',
                'T1','https://app.clickup.com/t/T1','https://drive/x','2026-06-20','2026-06-19')""")
conn.commit()
HOOKS = load_content_hooks(conn)


def m(name):
    return match_trend(name, idx, HOOKS, TABLE)


# -- Tier A ------------------------------------------------------------------ #
r = m("World Cup soccer (knockout stage)")
check("A: tier", r.tier, "A")
check_true("A: claim says on Founder's channel", "on founder's channel" in (r.claim or "").lower())
check_true("A: claim NOT 'Founder said'", "founder said" not in (r.claim or "").lower())
check_true("A: claim names the video title", "My World Cup Predictions" in (r.claim or ""))
check_true("A: channel_material present", len(r.channel_material) >= 1)
check("A: evidence kind is title", r.channel_material[0]["kind"], "title")
check_true("A: archival_only (2022)", r.archival_only)
check_true("A: claim tagged archival", "archival" in (r.claim or "").lower())
check_true("A: sense guard satisfied", r.sense_guard and r.sense_guard["satisfied"])
check_true("A: upload_date on receipt", r.channel_material[0]["upload_date"] == "20221216")
check("A: coverage_through", r.coverage_through, "2026-03-31")
# published packaging is present + DISTINCT from channel material
check("A: packaging c1", [p["content_id"] for p in r.published_packaging], ["c1"])
check_true("A: packaging has ticket lineage", r.published_packaging[0]["has_ticket"])

# -- Tier B via alias -------------------------------------------------------- #
r = m("Black Ops 2")
check("B: tier", r.tier, "B")
check_true("B: >=3 videos in claim", "3 videos" in (r.claim or ""))
check_true("B: alias noted in claim", "black ops" in (r.claim or "").lower()
           and "call of duty" in (r.claim or "").lower())
check_true("B: evidence tagged alias_of", any(i["alias_of"] == "black ops" for i in r.channel_material))
check_true("B: NOT archival_only (has 2026 video)", not r.archival_only)
check_true("B: claim not tagged archival", "archival" not in (r.claim or "").lower())
# March (the legacy truncated-ISO row, normalized to the day-unknown sentinel by the
# index build) must outrank compact February — the intra-year sort defect.
check("B: most-recent-first ordering (mixed date formats)",
      [i["upload_date"] for i in r.channel_material], ["20260300", "20260201", "20210101"])
check_true("B: no 'Founder said'", "founder said" not in (r.claim or "").lower())

# -- sense_guard reflects the WINNING anchor, not just the first guarded one -- #
# Two guarded anchors ("world cup", "summer league"); world cup wins Tier A. The bundle
# must report world cup (satisfied), NOT summer league (whose basketball co-terms were
# never verified). Regression: previously the first guarded anchor was reported.
r = m("World Cup / Summer League")
check("2guard: tier A", r.tier, "A")
check("2guard: sense_guard names the winner", r.sense_guard["anchor"], "world cup")
check_true("2guard: winner satisfied", r.sense_guard["satisfied"])

# -- abstain: sense_guard_failed (Big Brother) ------------------------------- #
r = m("#BB28 (Big Brother)")
check("guard-fail: tier", r.tier, "abstain")
check("guard-fail: reason", r.abstain_reason, "sense_guard_failed")
check_true("guard-fail: guard recorded unsatisfied", r.sense_guard and not r.sense_guard["satisfied"])
check("guard-fail: no claim", r.claim, None)

# -- abstain: too_few_videos ------------------------------------------------- #
r = m("Evil Dead Burn")
check("few: tier", r.tier, "abstain")
check("few: reason", r.abstain_reason, "too_few_videos")

# -- abstain: no_evidence ---------------------------------------------------- #
r = m("#RaisingKanan")
check("none: tier", r.tier, "abstain")
check("none: reason", r.abstain_reason, "no_evidence")

# -- abstain: no_anchor (single-token-only) ---------------------------------- #
r = m("#BB28")
check("noanchor: tier", r.tier, "abstain")
check("noanchor: reason", r.abstain_reason, "no_anchor")

# -- excerpt windows on the anchor (regression: head-truncation hid the phrase) #
from matcher.trend_corpus.match import _excerpt  # noqa: E402
LONG = ("intro filler " * 30) + "and then March Madness brackets came up " + ("outro filler " * 10)
ex = _excerpt(LONG, ("march", "madness"))
check_true("excerpt shows the anchor", "march madness" in ex.lower())
check_true("excerpt marks the leading cut", ex.startswith("…"))
check("excerpt short text unchanged", _excerpt("tiny", ("march", "madness")), "tiny")
check_true("excerpt falls back to head when anchor absent",
           _excerpt(LONG, ("zebra", "quilt")).endswith("…"))

# -- evidence bundle serializes -------------------------------------------- #
r = m("World Cup soccer (knockout stage)")
bundle = r.evidence_bundle()
check_true("bundle json-serializable", isinstance(json.dumps(bundle), str))
check_true("bundle has both evidence types",
           "channel_material" in bundle and "published_packaging" in bundle)

# -- the stamp follows the INDEX, and the archival label follows the stamp --- #
# A second index over the same videos, claiming a DIFFERENT coverage line. The receipt
# must describe the index it queried, not the module-level default: with the default,
# coverage_through came back 2026-03-31 here (the real data/title_index) while the index
# actually queried only reached 2024 — and this fixture's dates were close enough to the
# default that the discrepancy stayed invisible.
IDX2 = TMP / "idx2"
IDX2.mkdir()
for name in ("videos.jsonl.gz", "passages.jsonl.gz"):
    (IDX2 / name).write_bytes((IDX / name).read_bytes())
(IDX2 / "index_meta.json").write_text(json.dumps(
    {"index_version": 1, "coverage_through": "2024-01-01"}))
index_store.reset_cache()
idx2 = CorpusIndex(index_dir=IDX2, cache_path=TMP / "cache2.db").ensure()
r2 = match_trend("World Cup", idx2, HOOKS, TABLE)
check("stamp follows the queried index", r2.coverage_through, "2024-01-01")
# Rolling rule (decided 2026-07-17): the boundary is coverage_through minus 12
# months — for this index's 2024-01-01 coverage, the cutoff is 2023-01-01, and the
# 2022 World Cup video is archival. The label must carry the DERIVED cutoff date.
check_true("archival label uses the derived rolling cutoff",
           "pre-2023-01-01" in (r2.claim or ""), f"claim was: {r2.claim!r}")
check_true("archival label never hardcodes the live index's dates",
           "pre-2026" not in (r2.claim or "") and "pre-2025" not in (r2.claim or ""))
idx2.close()

# -- the rolling rule itself: inside-window prior-year material is CURRENT ---- #
# The discriminating case vs the old calendar-year step: a video from the PREVIOUS
# calendar year but INSIDE the 12-month window was archival under the old rule and
# must be current now; outside the window stays archival; sentinels/undated hold.
from matcher.trend_corpus.match import _is_archival  # noqa: E402
IDX3 = TMP / "idx3"
IDX3.mkdir()
(IDX3 / "index_meta.json").write_text(json.dumps(
    {"index_version": 1, "coverage_through": "2026-03-31"}))
index_store.reset_cache()
CUT = index_store.archival_cutoff(IDX3)
check("cutoff derivation: 2026-03-31 coverage -> 2025-03-31 boundary",
      CUT, "20250331")
check_true("prior-year but inside window -> CURRENT (the rule change)",
           not _is_archival("20250601", CUT),
           "2025-06-01 with cutoff 2025-03-31 must not be archival")
check_true("outside window -> archival", _is_archival("20250101", CUT))
check_true("boundary day itself -> current (strictly-older is archival)",
           not _is_archival("20250331", CUT))
check_true("day-00 sentinel compares at month grain",
           _is_archival("20250200", CUT) and not _is_archival("20250400", CUT))
check_true("undated stays not-archival (parity with the old rule)",
           not _is_archival("", CUT) and not _is_archival(None, CUT))

# -- segmentation fallback on the no_anchor path (fn-round2 2026-07-21) ------ #
# '#callofduty' camel-splits to nothing (all-lowercase) but the fixture corpus
# attests "call of duty" in 3 distinct videos -> segmented anchor -> Tier B via
# the same evidence gates. An unattested concatenation still abstains no_anchor.
r = m("#callofduty")
check("seg: tier", r.tier, "B")
check_true("seg: anchor is segmented origin",
           any(a["origin"] == "segmented" and a["phrase"] == "call of duty"
               for a in r.anchors))
check_true("seg: claim carries the source-token provenance",
           "callofduty" in (r.claim or "").lower())
r = m("#garglefropple")
check("seg-miss: tier", r.tier, "abstain")
check("seg-miss: reason stays no_anchor", r.abstain_reason, "no_anchor")

idx.close()
conn.close()

if FAILURES:
    print(f"FAIL ({len(FAILURES)}):")
    for f in FAILURES:
        print("  -", f)
    sys.exit(1)
print("OK — Tier A/B/abstain, alias, sense-guard-fail, archival, no-speaker-attribution, packaging")

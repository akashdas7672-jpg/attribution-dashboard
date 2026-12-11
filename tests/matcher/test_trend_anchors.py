"""Tests for matcher/trend_corpus/anchors.py + tokens.py (Slice 1).

Pins multi-word anchor extraction against the 9 real fixture trend_names, the
single-token disqualification, hashtag camelCase splitting, slash/paren segmenting,
the Black Ops -> Call of Duty alias expansion, the sense-guard load, and the
token-boundary phrase primitive (nba must never fire on unbanked).

No network, no DB. Run: ./.venv/bin/python tests/matcher/test_trend_anchors.py
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

from matcher.trend_corpus.anchors import (  # noqa: E402
    extract_anchors, guard_terms, load_alias_table,
)
from matcher.trend_corpus.tokens import contains_any, contains_phrase, tokenize  # noqa: E402

FAILURES = []


def check(name, got, want):
    if got != want:
        FAILURES.append(f"{name}: got {got!r}, want {want!r}")


def check_true(name, cond, note=""):
    if not cond:
        FAILURES.append(f"{name}: {note}")


TABLE = load_alias_table()


def phrases(name):
    return {a.phrase for a in extract_anchors(name, TABLE)}


def anchors(name):
    return extract_anchors(name, TABLE)


# --------------------------------------------------------------------------- #
# 1. token primitive — contiguous run, never a substring
# --------------------------------------------------------------------------- #
check_true("nba != unbanked", not contains_phrase(tokenize("unbanked youth loans"), ["nba"]))
check_true("nba in 'the nba finals'", contains_phrase(tokenize("the nba finals"), ["nba"]))
check_true("phrase order matters",
           not contains_phrase(tokenize("cup of the world"), ["world", "cup"]))
check_true("phrase contiguous", contains_phrase(tokenize("2022 world cup recap"), ["world", "cup"]))
check_true("require_any co-term", contains_any(tokenize("the houseguest was evicted"),
                                                [["houseguest"], ["reality", "tv"]]))

# --------------------------------------------------------------------------- #
# 2. the 9 fixture trend_names
# --------------------------------------------------------------------------- #
# 0 — World Cup soccer (knockout stage): "World Cup" is the proper-noun subject; "soccer"
#     and "knockout stage" are lowercase descriptors -> excluded.
p = phrases("World Cup soccer (knockout stage)")
check_true("wc: has 'world cup'", "world cup" in p)
check_true("wc: lowercase 'soccer' descriptor excluded -> no 'world cup soccer'",
           "world cup soccer" not in p)
check_true("wc: lowercase parenthetical 'knockout stage' excluded", "knockout stage" not in p)
check_true("wc: no bare 'soccer' single-token", "soccer" not in p)

# 4 — Black Ops 2  (alias-dependent)
a = anchors("Black Ops 2")
ap = {x.phrase for x in a}
check_true("bo: has 'black ops'", "black ops" in ap)
check_true("bo: has 'black ops 2'", "black ops 2" in ap)
alias = [x for x in a if x.origin == "alias"]
check("bo: exactly one alias anchor", len(alias), 1)
check("bo: alias canonical is call of duty", alias[0].phrase if alias else None, "call of duty")
check("bo: alias_of is black ops", alias[0].alias_of if alias else None, "black ops")

# 7 — #BB28 (Big Brother)  — single-token 'bb28' dropped, paren gives the anchor
p = phrases("#BB28 (Big Brother)")
check_true("bb: has 'big brother'", "big brother" in p)
check_true("bb: 'bb28' not an anchor (single token)", "bb28" not in p)

# 5 — NBA Summer League rookie cluster — head-anchored: "nba summer league" (prefix) yes,
#     "summer league" (drops the head "nba") NO, bare "nba" (single token) no.
p = phrases("NBA Summer League rookie cluster")
check_true("nba: has 'nba summer league'", "nba summer league" in p)
check_true("nba: head-dropping 'summer league' NOT generated", "summer league" not in p)
check_true("nba: no bare 'nba' single-token", "nba" not in p)

# 6 — #ValkoWasFramed — camelCase split
p = phrases("#ValkoWasFramed")
check_true("valko: camelCase -> 'valko was framed'", "valko was framed" in p)

# 8 — #RaisingKanan
p = phrases("#RaisingKanan")
check_true("kanan: camelCase -> 'raising kanan'", "raising kanan" in p)

# 1 — Cat in the Hat / animated-movie interest: "Cat in the Hat" (proper noun, interior
#     stopwords kept) is the ONLY anchor; the lowercase "animated-movie interest" descriptor
#     is excluded — this is the fix that keeps the trend an abstain instead of a generic Tier B.
p = phrases("Cat in the Hat / animated-movie interest")
check_true("cat: 'cat in the hat' (interior stopwords kept)", "cat in the hat" in p)
check_true("cat: lowercase descriptor 'animated movie' EXCLUDED", "animated movie" not in p)
check_true("cat: no leading-stop 'in the hat'", "in the hat" not in p)

# 3 — Evil Dead Burn (all proper-noun-cased)
p = phrases("Evil Dead Burn")
check_true("evil: 'evil dead' + 'evil dead burn'", {"evil dead", "evil dead burn"} <= p)

# 2 — Animation / movie-recap edit sound family: "Animation" is a single token; the rest is
#     lowercase descriptor -> NO multi-word proper-noun anchor at all -> abstains.
p = phrases("Animation / movie-recap edit sound family")
check("anim: no anchors (single-token subject + lowercase descriptor)", p, set())

# --------------------------------------------------------------------------- #
# 2b. camelCase / intra-word-capital brand tokens must NOT be dropped as breakers
#     (regression: iPhone/eBay were classified lowercase -> garbage/empty anchors)
# --------------------------------------------------------------------------- #
p = phrases("iPhone 16 Launch")
check_true("iphone: brand kept -> 'iphone 16'", "iphone 16" in p)
check_true("iphone: no head-dropped '16 launch'", "16 launch" not in p)
p = phrases("eBay Reselling")
check_true("ebay: 'ebay reselling' anchor", "ebay reselling" in p)
check_true("macos: intra-caps kept", "macos ventura" in phrases("macOS Ventura"))

# --------------------------------------------------------------------------- #
# 2c. possessive name-forms (production FN 2026-07-13: kai-cenat-streamer-university
#     abstained no_evidence — "Kai Cenat's" tokenized to the unmatched 'cenats')
# --------------------------------------------------------------------------- #
check("poss: tokenize straight", tokenize("Kai Cenat's"), ["kai", "cenat"])
check("poss: tokenize curly", tokenize("Kai Cenat’s"), ["kai", "cenat"])
check("poss: contraction untouched", tokenize("don't swipe"), ["dont", "swipe"])
check_true("poss: corpus-side symmetry — possessive passage matches clean anchor",
           contains_phrase(tokenize("watching Kai Cenat's stream last night"), ["kai", "cenat"]))
p = phrases("Kai Cenat's Streamer University 2026")
check_true("poss: person-name anchor produced", "kai cenat" in p)
check_true("poss: possessed thing head-anchored", "streamer university" in p)
check_true("poss: full possessed phrase", "streamer university 2026" in p)
check_true("poss: no collapsed 'cenats' junk", not any("cenats" in x for x in p))
check_true("poss: no cross-possessive phrase", not any("cenat streamer" in x for x in p))
check("poss: curly == straight", sorted(phrases("Kai Cenat’s Streamer University 2026")), sorted(p))

# --------------------------------------------------------------------------- #
# 3. invariants — every anchor is multi-word; determinism; longest-first
# --------------------------------------------------------------------------- #
for nm in ["World Cup soccer (knockout stage)", "Black Ops 2", "#BB28 (Big Brother)",
           "NBA Summer League rookie cluster", "Evil Dead Burn"]:
    for x in anchors(nm):
        check_true(f"multiword: {nm!r} -> {x.phrase!r}", len(x.tokens) >= 2,
                   "single-token anchor leaked")
    # longest-first ordering
    lens = [len(x.tokens) for x in anchors(nm)]
    check_true(f"longest-first: {nm!r}", lens == sorted(lens, reverse=True), str(lens))
    # deterministic
    check("determinism " + nm, [x.phrase for x in anchors(nm)],
          [x.phrase for x in anchors(nm)])

# empty / degenerate names
check("empty name -> no anchors", anchors(""), [])
check("bare single hashtag token -> no anchors", phrases("#BB28"), set())

# --------------------------------------------------------------------------- #
# 4. sense guards load from the TOML
# --------------------------------------------------------------------------- #
check_true("guard: big brother present", guard_terms("big brother", TABLE) is not None)
check_true("guard: world cup present", guard_terms("world cup", TABLE) is not None)
check_true("guard: summer league present", guard_terms("summer league", TABLE) is not None)
check_true("guard: day trading present (audit 2026-07-14: book-vs-meme-stocks FP)",
           guard_terms("day trading", TABLE) is not None)
check_true("guard: evil dead unguarded", guard_terms("evil dead", TABLE) is None)
# a guard's require_any is a tuple of token-phrases
bb = guard_terms("big brother", TABLE)
check_true("guard: bb require_any has houseguest", any(t == ("houseguest",) for t in bb))
check_true("guard: bb require_any has 'reality tv' phrase", ("reality", "tv") in bb)

# alias table shape
check_true("alias table has black ops -> call of duty",
           ("black ops", "call of duty") in TABLE.aliases)

# --------------------------------------------------------------------------- #
# 5. single-token alias surfaces (fn-round2 2026-07-21: '#mcgregor')
# --------------------------------------------------------------------------- #
check_true("alias table has mcgregor -> conor mcgregor",
           ("mcgregor", "conor mcgregor") in TABLE.aliases)
mc = anchors("#mcgregor")
check("single-token surname surface pulls its canonical",
      [(x.phrase, x.origin, x.alias_of) for x in mc],
      [("conor mcgregor", "alias", "mcgregor")])
# a single-token surface must not fire on partial words ('mcgregorfan' token != 'mcgregor')
check("single-token surface is token-exact", [x.phrase for x in anchors("#mcgregorfan")], [])
ww = anchors("#WWERaw")
check_true("wwe raw camel-splits to a name anchor",
           any(x.phrase == "wwe raw" and x.origin == "name" for x in ww))
check_true("wwe raw alias adds monday night raw",
           any(x.phrase == "monday night raw" and x.alias_of == "wwe raw" for x in ww))
check_true("wwe raw alias adds professional wrestling",
           any(x.phrase == "professional wrestling" for x in ww))

# --------------------------------------------------------------------------- #
# 6. corpus-validated segmentation (fn-round2 2026-07-21: '#jayz', '#conormcgregor')
# --------------------------------------------------------------------------- #
from matcher.trend_corpus.anchors import segment_unanchored  # noqa: E402

CORPUS = {("jay", "z"): 71, ("conor", "mcgregor"): 8, ("zero", "to", "hero"): 2,
          ("chat", "gpt"): 132}
fake_videos = lambda toks: CORPUS.get(tuple(toks), 0)

check("segmentation recovers jay z",
      [(a.phrase, a.origin, a.alias_of) for a in segment_unanchored("#jayz", fake_videos)],
      [("jay z", "segmented", "jayz")])
check("segmentation recovers conor mcgregor",
      [a.phrase for a in segment_unanchored("#conormcgregor", fake_videos)],
      ["conor mcgregor"])
check("segmentation respects the video bar (zero to hero at 2 < 3)",
      segment_unanchored("#zerotohero", fake_videos), [])
check("segmentation on an unattested name mints nothing",
      segment_unanchored("#rainbowborder", fake_videos), [])
check("segmentation is deterministic",
      [a.phrase for a in segment_unanchored("#jayz", fake_videos)],
      [a.phrase for a in segment_unanchored("#jayz", fake_videos)])
# best-attested split wins over a weaker competing split
AMBIG = {("chat", "gpt"): 132, ("cha", "tgpt"): 3}
check("most-attested split wins",
      [a.phrase for a in segment_unanchored("#chatgpt", lambda t: AMBIG.get(tuple(t), 0))],
      ["chat gpt"])
# stopword and short tokens never segment
check("stopword token skipped", segment_unanchored("the", fake_videos), [])
check("short token skipped (len<4)", segment_unanchored("#nba", lambda t: 99), [])

if FAILURES:
    print(f"FAIL ({len(FAILURES)}):")
    for f in FAILURES:
        print("  -", f)
    sys.exit(1)
print("OK — anchor extraction (9 fixtures), single-token disqual, alias, sense guards, token boundary")

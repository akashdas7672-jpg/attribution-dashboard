"""Anchor extraction from a trend_name + the human-maintained alias/sense-guard table.

An ANCHOR is a MULTI-WORD phrase (>=2 tokens) — single tokens are disqualified by the
recon's own probes ("soccer" alone pulled 353 passages of mush). From one trend_name we
derive HEAD-ANCHORED prefixes so a match can land on the shorter form the corpus actually
uses ("world cup" inside "World Cup soccer") WITHOUT drifting onto a generic trailing
fragment ("Dune Part Two" must never anchor on "part two", nor "Squid Game Season 2" on
"season 2"). The tier logic prefers the longest, most specific match.

Anchors are drawn ONLY from PROPER-NOUN-CASED spans — the subject a trend feed capitalizes
("Cat in the Hat", "Black Ops", "World Cup", "NBA Summer League"), never the lowercase
descriptor around it ("animated-movie interest", "rookie cluster", "soccer"). That casing
is what separates a real subject from generic vocabulary: without it the lowercase 2-gram
"animated movie" matched 6 unrelated videos and wrongly tiered a Cat-in-the-Hat trend as
"he's talked about this". A documented CONSEQUENCE (measured in the abstention spot-check):
an all-lowercase trend_name yields no anchors and abstains by design — a conservative bias
that is correct for a Title-Cased feed.

Messy real trend_names handled first:
  - hashtags:  "#ValkoWasFramed" -> "Valko Was Framed" (camelCase split BEFORE # is stripped)
  - slashes:   "Cat in the Hat / animated-movie interest" -> two segments
  - parens:    "#BB28 (Big Brother)" -> "BB28" (single token, dropped) + "Big Brother" (the anchor)
  - hyphens:   "animated-movie" -> "animated movie"

The alias table (matcher/trend_corpus/aliases.json) is small and HAND-MAINTAINED — never
auto-generated. It adds alias anchors (Black Ops -> Call of Duty) and carries the co-term
sense guards (Big Brother -> reality-TV terms) that the tier logic enforces.
"""
from __future__ import annotations

import json
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from matcher.trend_corpus.tokens import tokenize

# JSON (not TOML) — the project venv is Python 3.9, which has no tomllib. Human comments
# live in the file's "_readme" block and per-entry "note" fields.
_ALIAS_PATH = Path(__file__).resolve().parent / "aliases.json"

# Function words. They are "connectors": allowed INSIDE a proper-noun run ("Cat in the Hat")
# and trimmed off its boundaries, but never significant enough to start/anchor a run.
_STOP = frozenset("""
a an the and or but nor of to in on for with at by from as is are was were be been being am
this that these those it its you your our their my his her he she we they i me us them him
not no yes do does did done have has had will would should could can may might must
about into out up down over under off than too very just so if then else vs versus
""".split())

# camelCase / PascalCase boundary: lower|digit -> Upper, or Upper -> Upper+lower (acronym end).
_CAMEL = re.compile(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])")
_HASH = re.compile(r"#(\w+)")
# ’ included so a curly-apostrophe possessive ("Cenat’s") stays ONE word — previously it
# split into "Cenat" + stray "s" and only worked by accident of the breaker rule.
_WORD = re.compile(r"[A-Za-z0-9'’]+")
# a word ending in 's / ’s marks the END of the noun phrase that owns what follows
_POSS_TAIL = re.compile(r"['’][sS]$")
_MAX_ANCHORS = 12  # per trend; longest-first so specificity wins

# --- corpus-validated segmentation (fn-round2 2026-07-21) ---------------------
# A lowercase hashtag concatenation ("#jayz", "#conormcgregor") camel-splits to
# nothing and yields no anchors. Splits are GENERATED here but only ACCEPTED when
# the corpus itself attests the resulting contiguous phrase in >= _SEG_MIN_VIDEOS
# distinct videos — the Tier-B bar, so segmentation can never mint an anchor the
# evidence gates couldn't clear anyway. Measured on the round-2 verdicts: accepts
# "jay z" (71 videos) and "conor mcgregor" (8); rejects "zero to hero" (2),
# "rainbow border" (0), "live is easy" (0) — every clean-marked trend stays clean.
_SEG_MIN_VIDEOS = 3
_SEG_MIN_TOKEN_LEN = 4
# connector middles allowed in 3-part splits ("zerotohero" -> "zero to hero")
_SEG_CONNECTORS = frozenset({"to", "of", "and", "in", "the", "a", "for", "vs"})


@dataclass(frozen=True)
class Anchor:
    phrase: str                      # normalized, space-joined ("world cup")
    tokens: Tuple[str, ...]          # ("world", "cup")
    origin: str                      # 'name' | 'alias' | 'segmented'
    alias_of: Optional[str] = None   # surface anchor/token this was derived from


@dataclass(frozen=True)
class AliasTable:
    aliases: Tuple[Tuple[str, str], ...]           # (surface_anchor, canonical)
    guards: Dict[str, Tuple[Tuple[str, ...], ...]]  # anchor -> require_any token-phrases


def _split_camel(s: str) -> str:
    return _CAMEL.sub(" ", s)


def _expand_hashtags(name: str) -> str:
    # split the camelCase body of each #tag, then drop the # (normalize would nuke #tags whole)
    return _HASH.sub(lambda m: " " + _split_camel(m.group(1)) + " ", name)


def _segments(name: str) -> List[str]:
    """Break a trend_name into candidate segments (original case preserved): parenthetical
    contents become their own segments; '/', '|', ',' split alternatives."""
    expanded = _expand_hashtags(name or "")
    parens = re.findall(r"\(([^)]*)\)", expanded)
    main = re.sub(r"\([^)]*\)", " ", expanded)
    raw = re.split(r"[/|,]", main) + parens
    return [s.strip() for s in raw if s and s.strip()]


def _trim_stop(toks: List[str]) -> List[str]:
    lo, hi = 0, len(toks)
    while lo < hi and toks[lo] in _STOP:
        lo += 1
    while hi > lo and toks[hi - 1] in _STOP:
        hi -= 1
    return toks[lo:hi]


def _cap_runs(seg: str) -> List[List[str]]:
    """Maximal proper-noun-cased runs in a segment, as lists of normalized tokens. A run is
    bounded by SIGNIFICANT tokens (Capitalized / ALLCAPS / digit-bearing, and not a stopword);
    interior stopword connectors are kept; a lowercase non-stop token ("soccer", "interest")
    is a BREAKER that ends the run and is itself excluded.

    A POSSESSIVE significant word ("Kai Cenat's Streamer University") both contributes its
    base name and CLOSES its run: the possessive is an ownership boundary between two noun
    phrases, so we get the person-name anchor ("kai cenat") AND make the possessed thing
    head-anchored in its own run ("streamer university …") — instead of one cross-boundary
    phrase no corpus ever says (production FN 2026-07-13)."""
    runs: List[List[str]] = []
    cur: List[str] = []
    for orig in _WORD.findall(seg):
        ntoks = tokenize(orig)
        if not ntoks:
            continue
        norm = ntoks[0]
        is_stop = norm in _STOP
        # significant = any uppercase (first-cap "World", ALLCAPS "NBA", OR intra-word camel
        # "iPhone"/"eBay") or any digit ("2", "bb28"). A purely lowercase word ("soccer",
        # "interest") is a descriptor/breaker. Checking ANY uppercase (not just orig[0]) is
        # what keeps camelCase brand names from being dropped as lowercase breakers.
        is_sig = (not is_stop) and (
            any(c.isupper() for c in orig) or any(c.isdigit() for c in orig)
        )
        if is_sig:
            cur.extend(ntoks)
            if _POSS_TAIL.search(orig):   # possessive ends the noun phrase it owns
                runs.append(cur)
                cur = []
        elif is_stop:
            if cur:                       # connector inside an open run
                cur.append(norm)
        else:                             # lowercase non-stop breaker
            if cur:
                runs.append(cur)
                cur = []
    if cur:
        runs.append(cur)
    return [t for t in (_trim_stop(r) for r in runs) if len(t) >= 1]


def _prefixes(toks: List[str]) -> List[Tuple[str, ...]]:
    """HEAD-ANCHORED prefixes of a proper-noun run, length >= 2, ending on a non-stopword.
    Only prefixes — a proper noun's identity lives at its HEAD, so progressively shorter
    forms from the head ('squid game season 2' -> 'squid game') are kept, but a trailing
    sub-phrase that DROPS the head ('season 2', 'part two', 'playoff run', 'real estate')
    is generic and never generated. (Interior stopwords are fine: 'cat in the hat' stays.)
    Trade-off, measured in the abstention spot-check: a distinctive SUFFIX like a product
    name ('Vision Pro' in 'Apple Vision Pro') is not tried on its own and may abstain."""
    out: List[Tuple[str, ...]] = []
    for j in range(2, len(toks) + 1):      # every prefix, length >= 2
        if toks[j - 1] in _STOP:           # don't end a phrase on a connector
            continue
        out.append(tuple(toks[:j]))
    return out


def load_alias_table(path: Path = _ALIAS_PATH) -> AliasTable:
    """Parse aliases.json. A broken/missing file degrades to an EMPTY table with a loud
    warning — a human typo must never crash the matcher (it just loses that alias)."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return AliasTable(aliases=(), guards={})
    except Exception as exc:  # noqa: BLE001 — malformed JSON from a hand-edit
        print(f"[trend_corpus.anchors] cannot parse {path.name} ({exc}) — "
              "running with NO aliases/guards this run.", file=sys.stderr)
        return AliasTable(aliases=(), guards={})

    aliases: List[Tuple[str, str]] = []
    for a in data.get("aliases", []) or []:
        surf = " ".join(tokenize(a.get("anchor")))
        canon = " ".join(tokenize(a.get("canonical")))
        if surf and canon and len(canon.split()) >= 2:  # canonical must itself be multi-word
            aliases.append((surf, canon))

    guards: Dict[str, Tuple[Tuple[str, ...], ...]] = {}
    for g in data.get("sense_guards", []) or []:
        anchor = " ".join(tokenize(g.get("anchor")))
        terms = tuple(
            tuple(tokenize(t)) for t in (g.get("require_any") or [])
            if tokenize(t)
        )
        if anchor and terms:
            guards[anchor] = terms
    return AliasTable(aliases=tuple(aliases), guards=guards)


def extract_anchors(trend_name: str, table: Optional[AliasTable] = None) -> List[Anchor]:
    """Ordered (longest-first) list of multi-word anchors for a trend_name, including
    alias-derived canonicals. Deterministic; deduped by phrase. Empty when the name has no
    proper-noun-cased >=2-token phrase (e.g. a bare '#BB28', or an all-lowercase name)."""
    if table is None:
        table = load_alias_table()

    name_phrases: List[Tuple[str, ...]] = []
    seen = set()
    for seg in _segments(trend_name):
        for run in _cap_runs(seg):
            for ph in _prefixes(run):
                if ph not in seen:
                    seen.add(ph)
                    name_phrases.append(ph)

    anchors: List[Anchor] = [
        Anchor(phrase=" ".join(ph), tokens=ph, origin="name") for ph in name_phrases
    ]

    # alias expansion: a surface anchor present among the name phrases pulls in its
    # canonical. A SINGLE-TOKEN surface ("mcgregor") matches against the name's raw
    # token set instead — a lone hashtag token can never appear among the multi-word
    # name phrases, yet is exactly the form trend feeds emit for a person's surname
    # (fn-round2 2026-07-21: '#mcgregor'). Canonicals stay multi-word by contract.
    name_phrase_strs = {" ".join(ph) for ph in name_phrases}
    name_tokens = {t for seg in _segments(trend_name) for t in tokenize(seg)}
    for surf, canon in table.aliases:
        hit = (surf in name_tokens) if " " not in surf else (surf in name_phrase_strs)
        if hit:
            canon_tok = tuple(canon.split())
            if canon not in {a.phrase for a in anchors}:
                anchors.append(Anchor(phrase=canon, tokens=canon_tok,
                                      origin="alias", alias_of=surf))

    anchors.sort(key=lambda a: (-len(a.tokens), a.phrase))  # longest (most specific) first
    return anchors[:_MAX_ANCHORS]


def guard_terms(anchor_phrase: str, table: AliasTable) -> Optional[Tuple[Tuple[str, ...], ...]]:
    """The require_any co-term token-phrases for an anchor, or None if unguarded."""
    return table.guards.get(anchor_phrase)


def _splits(word: str) -> List[Tuple[str, ...]]:
    """Candidate segmentations of one concatenated token: every 2-part split with a
    substantive (>=3 chars) side, plus 3-part splits whose middle is a connector
    ("zerotohero" -> zero/to/hero). Purely generative — acceptance is the corpus's."""
    out: List[Tuple[str, ...]] = []
    n = len(word)
    for i in range(1, n):
        a, b = word[:i], word[i:]
        if max(len(a), len(b)) >= 3:
            out.append((a, b))
    for i in range(2, n - 2):
        for j in range(i + 1, n - 1):
            if word[i:j] in _SEG_CONNECTORS and len(word[:i]) >= 2 and len(word[j:]) >= 2:
                out.append((word[:i], word[i:j], word[j:]))
    return out


def segment_unanchored(trend_name: str, distinct_videos,
                       min_videos: int = _SEG_MIN_VIDEOS) -> List[Anchor]:
    """CORPUS-VALIDATED segmentation, tried only when extract_anchors yielded nothing.

    For each lone name token (len >= _SEG_MIN_TOKEN_LEN, non-stopword), generate
    splits and keep the best one the corpus attests: `distinct_videos(tokens)` must
    report >= min_videos distinct videos containing the contiguous phrase. This is
    anchor GENERATION, not an evidence-gate change — accepted anchors flow through
    the exact same passage/guard/tier logic as name anchors, and a phrase the corpus
    can't already support at Tier-B level is never minted (so an all-lowercase name
    with no real subject still abstains no_anchor, exactly as before)."""
    best: Dict[str, Tuple[int, Tuple[str, ...]]] = {}
    for seg in _segments(trend_name):
        for tok in tokenize(seg):
            if tok in _STOP or len(tok) < _SEG_MIN_TOKEN_LEN or tok in best:
                continue
            for parts in _splits(tok):
                count = distinct_videos(parts)
                if count >= min_videos:
                    prev = best.get(tok)
                    # most-attested split wins; ties break deterministically on
                    # fewer parts then lexicographic phrase
                    key = (count, -len(parts), " ".join(parts))
                    if prev is None or key > (prev[0], -len(prev[1]), " ".join(prev[1])):
                        best[tok] = (count, parts)
    anchors = [Anchor(phrase=" ".join(parts), tokens=parts,
                      origin="segmented", alias_of=tok)
               for tok, (_, parts) in sorted(best.items())]
    return anchors[:_MAX_ANCHORS]

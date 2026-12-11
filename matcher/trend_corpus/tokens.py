"""Token-aware phrase primitives shared across the trend->corpus matcher.

Everything downstream matches on CONTIGUOUS TOKEN RUNS, never substrings — that is
the recon's hard lesson ("unbanked" must never match the anchor "nba", LIKE '%nba%'
inflated NBA 573->27 at word boundaries). We reuse matcher.text_match.normalize so
the trend side, the transcript side, and the caption side all tokenize identically.

POSSESSIVES are stripped to the base name BEFORE normalize's apostrophe-collapse:
"Kai Cenat's" must tokenize to [kai, cenat] on BOTH the trend and corpus sides, or a
possessive trend_name can never meet its own subject in the corpus (production FN
2026-07-13: kai-cenat-streamer-university abstained no_evidence while 5 videos said
"kai cenat" — normalize alone collapses "Cenat's" into the unmatched token "cenats").
This is trend_corpus-local: matcher.text_match.normalize itself is untouched, so the
orphan matcher's audited thresholds are unaffected.
"""
from __future__ import annotations

import re
from typing import List, Sequence

from matcher.text_match import normalize

# trailing possessive on a word: Cenat's / Cenat’s / CENAT'S -> base. A bare plural
# apostrophe ("creators'") already loses its apostrophe in normalize and needs no rule.
_POSS_RE = re.compile(r"(\w)['’][sS]\b")


def tokenize(text: str | None) -> List[str]:
    """Lowercase word tokens (alnum, contractions collapsed, possessives stripped to
    the base name, tags/punctuation dropped) — the single tokenizer used on every
    side of a comparison."""
    if text:
        text = _POSS_RE.sub(r"\1", str(text))
    n = normalize(text)
    return n.split() if n else []


def contains_phrase(haystack: Sequence[str], needle: Sequence[str]) -> bool:
    """True iff `needle` appears as a contiguous run of tokens inside `haystack`."""
    n, h = len(needle), len(haystack)
    if n == 0 or n > h:
        return False
    needle = list(needle)
    first = needle[0]
    for i in range(h - n + 1):
        if haystack[i] == first and list(haystack[i:i + n]) == needle:
            return True
    return False


def contains_any(haystack: Sequence[str], phrases_tokens: Sequence[Sequence[str]]) -> bool:
    """True iff any of the token-phrases occurs as a contiguous run in haystack.
    Used by the co-term sense guard (require_any)."""
    return any(contains_phrase(haystack, p) for p in phrases_tokens)

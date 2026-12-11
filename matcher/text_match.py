"""Free-tier text matcher: orphan title hook vs candidate caption (lexical only).

The visual cascade (matcher/core.py) needs a Drive asset + thumbnails; ~57% of
matchable orphans have no Drive URL and abstain as `no_orphan_asset`. Titles are
the signal those orphans DO carry (91% have a parseable hook — ingest/title_parse),
and captions usually open with the hook verbatim. This layer scores that overlap
deterministically — no network, no model — so thresholds are pinnable in tests
and every decision carries a human-readable rationale.

Decision semantics mirror matcher/core.py exactly (decision match|abstain,
accepted_by = LAYER name, confidence high|medium). SUGGEST-NEVER-AUTO-WRITE:
a 'match' here — even the high-confidence `title_exact` tier — is only a
pre-approved suggestion for the Review Queue; nothing writes to ClickUp without
a human accept (web/review.py).

Known weakness, measured not forced: hashtag-only captions ("#founderhq #reels…")
normalize to ~nothing. Candidates below _MIN_SIGNAL_LEN are low-signal; an
orphan whose whole bucket is low-signal abstains as `caption_blocked`.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from typing import Optional

# ---- thresholds (pinned by tests/matcher/test_text_match.py) -----------------
TAU_EXACT = 0.93     # auto-confirm-eligible tier: near-verbatim hook<->caption
TAU_STRONG = 0.72    # medium-confidence proposal tier
TAU_SHORTLIST = 0.30 # below this a candidate is not even worth listing
MARGIN_EXACT = 0.10  # top must clear runner-up by this for title_exact
MARGIN_STRONG = 0.08
MIN_HOOK_LEN = 12    # normalized chars — shorter hooks are too generic to trust
_MIN_SIGNAL_LEN = 12 # normalized caption shorter than this = hashtag/emoji shell
TOP_K = 8            # shortlist size carried into the queue

DECISION_MATCH = "match"
DECISION_ABSTAIN = "abstain"

_URL_RE = re.compile(r"https?://\S+")
_TAG_RE = re.compile(r"[#@]\w+")
_NONWORD_RE = re.compile(r"[^a-z0-9\s]+")
_WS_RE = re.compile(r"\s+")


def normalize(text: Optional[str]) -> str:
    """Caption/hook -> comparable form: lowercase; URLs, #hashtags, @mentions,
    emoji and punctuation stripped; whitespace collapsed."""
    if not text:
        return ""
    t = text.lower()
    t = _URL_RE.sub(" ", t)
    t = _TAG_RE.sub(" ", t)
    # contractions collapse to ONE token ("don't"/"don’t" -> "dont") so quote
    # style can never split a word across the hook/caption pair
    t = t.replace("’", "").replace("‘", "").replace("'", "")
    t = _NONWORD_RE.sub(" ", t)
    return _WS_RE.sub(" ", t).strip()


def similarity(hook_norm: str, caption_norm: str) -> float:
    """Score in [0, 1]. Captions typically open with the hook then diverge into
    boilerplate, so the hook is compared against a caption PREFIX of comparable
    length (ratio) and against the full caption token set (containment-aware
    Jaccard); the max of the two wins. Verbatim equality/containment saturates."""
    if not hook_norm or not caption_norm:
        return 0.0
    if hook_norm == caption_norm:
        return 1.0
    # Containment saturates only for hooks with real specificity: a 2-token hook
    # ("words matter") embeds in unrelated sentences too easily — the precision
    # audit's one exact-tier uncertain was exactly this shape.
    if (len(hook_norm) >= MIN_HOOK_LEN and len(hook_norm.split()) >= 3
            and hook_norm in caption_norm):
        return 0.95
    prefix = caption_norm[: max(len(hook_norm) * 3 // 2, MIN_HOOK_LEN)]
    ratio = SequenceMatcher(None, hook_norm, prefix).ratio()
    h_tok, c_tok = set(hook_norm.split()), set(caption_norm.split())
    inter = len(h_tok & c_tok)
    # containment-aware: a short hook fully inside a long caption should not be
    # diluted by the caption's extra tokens.
    jac = inter / max(len(h_tok), 1) * (0.75 + 0.25 * inter / max(len(h_tok | c_tok), 1))
    return round(max(ratio, jac), 4)


@dataclass
class TextCandidate:
    post_id: str
    permalink: Optional[str]
    native_post_id: Optional[str]
    published_at: Optional[str]
    post_format: Optional[str]
    caption: Optional[str]
    # Which corpus this candidate came from ('sprout' | 'air'). Carried so a
    # reviewer and a calibration fit can both see WHERE a match came from —
    # A.I.R. supplies the pre-Sprout-floor history and the clip accounts, Sprout
    # the recent flagship, and their error profiles need not be identical.
    source: Optional[str] = None
    # Live-post runtime in seconds (posts.duration_secs). None = no evidence.
    # The other half of content.drive_duration_secs; the duration signal scores
    # 0.0 whenever either side is missing.
    duration_secs: Optional[float] = None
    # A.I.R.'s structured text signals, carried verbatim as its stored JSON
    # arrays. All default to None so every existing construction site — the
    # visual cascade, the text cascade, every fixture — keeps working untouched
    # and simply scores without them, exactly as it does today.
    hashtags: Optional[str] = None
    mentions: Optional[str] = None
    tags: Optional[str] = None
    # The post's own platform. Carried because A.I.R. gates the description
    # lift on it (link_posts.py:1454) and post_format alone would force a
    # second, parallel platform vocabulary to decode it.
    platform: Optional[str] = None
    # YouTube's substance. Appended to the caption before tokenisation, which
    # makes it the only one of these that moves a BASE score.
    caption_description: Optional[str] = None
    score: float = 0.0
    low_signal: bool = False


@dataclass
class TextMatchResult:
    orphan_content_id: str
    decision: str                       # match | abstain
    accepted_by: Optional[str] = None   # 'title_exact' | 'title_strong' | None
    confidence: Optional[str] = None    # 'high' | 'medium' | None
    abstain_reason: Optional[str] = None
    rationale: Optional[str] = None     # one line, human-readable, queue-visible
    matched: Optional[TextCandidate] = None
    shortlist: list = field(default_factory=list)  # ranked TextCandidate, TOP_K


def _rationale(tier: str, top: TextCandidate, runner: Optional[TextCandidate]) -> str:
    gap = f"; runner-up {runner.score:.2f}" if runner else "; no runner-up"
    return (f"{tier}: hook~caption {top.score:.2f}{gap} "
            f"({(top.caption or '')[:60].strip()!r})")


def match_orphan_text(orphan_content_id: str, hook: Optional[str],
                      candidates: list) -> TextMatchResult:
    """Rank a bucket of TextCandidates against one orphan hook and decide.

    Tiers: title_exact (>= TAU_EXACT, unique by MARGIN_EXACT) -> match/high;
    title_strong (>= TAU_STRONG, unique by MARGIN_STRONG) -> match/medium;
    everything else abstains with a ranked shortlist and a specific reason.
    Abstention is a CORRECT outcome, never force-ranked."""
    res = TextMatchResult(orphan_content_id=orphan_content_id, decision=DECISION_ABSTAIN)
    hook_norm = normalize(hook)
    if len(hook_norm) < MIN_HOOK_LEN:
        res.abstain_reason = "no_hook"
        res.rationale = "abstain: title has no usable hook text"
        return res
    if not candidates:
        res.abstain_reason = "no_candidates"
        res.rationale = "abstain: no main-handle posts in the platform/format/month bucket"
        return res

    for c in candidates:
        cap_norm = normalize(c.caption)
        c.low_signal = len(cap_norm) < _MIN_SIGNAL_LEN
        c.score = 0.0 if c.low_signal else similarity(hook_norm, cap_norm)

    ranked = sorted(candidates, key=lambda c: c.score, reverse=True)
    res.shortlist = [c for c in ranked if c.score >= TAU_SHORTLIST][:TOP_K]

    if all(c.low_signal for c in candidates):
        res.abstain_reason = "caption_blocked"
        res.rationale = (f"abstain: all {len(candidates)} bucket captions are "
                         f"hashtag/emoji-only — no text signal to match")
        return res

    top = ranked[0]
    runner = ranked[1] if len(ranked) > 1 else None
    margin = top.score - (runner.score if runner else 0.0)

    if top.score >= TAU_EXACT and margin >= MARGIN_EXACT:
        res.decision = DECISION_MATCH
        res.accepted_by = "title_exact"
        res.confidence = "high"
        res.matched = top
        res.rationale = _rationale("near-verbatim hook in caption", top, runner)
    elif top.score >= TAU_STRONG and margin >= MARGIN_STRONG:
        res.decision = DECISION_MATCH
        res.accepted_by = "title_strong"
        res.confidence = "medium"
        res.matched = top
        res.rationale = _rationale("strong hook~caption overlap", top, runner)
    elif top.score >= TAU_STRONG:
        res.abstain_reason = "ambiguous_top2"
        res.rationale = (f"abstain: two candidates score alike "
                         f"({top.score:.2f} vs {runner.score:.2f}) — human pick needed")
    else:
        res.abstain_reason = "below_threshold"
        res.rationale = f"abstain: best hook~caption score {top.score:.2f} < {TAU_STRONG}"
    return res


def resolve_conflicts(results: list) -> int:
    """Cross-orphan guard: if two+ orphans MATCH the same candidate post, none of
    them may keep it — demote all to abstain/ambiguous (a human must adjudicate;
    a repost pair is exactly where auto-confirm would silently mislink).
    Returns the number of demoted results. Mutates in place."""
    by_candidate: dict = {}
    for r in results:
        if r.decision == DECISION_MATCH and r.matched is not None:
            by_candidate.setdefault(r.matched.post_id, []).append(r)
    demoted = 0
    for post_id, group in by_candidate.items():
        if len(group) > 1:
            for r in group:
                r.decision = DECISION_ABSTAIN
                r.accepted_by = None
                r.confidence = None
                r.abstain_reason = "candidate_contested"
                r.rationale = (f"abstain: {len(group)} orphans match the same post "
                               f"{post_id} — human adjudication required")
                r.matched = None
                demoted += 1
    return demoted

"""Matcher core — orphan asset vs candidate thumbnails -> ranked proposals or abstain.

The cascade, exactly as validated by the recon pilot:

  L1 pHash    accept when the best Hamming distance <= PHASH_TAU (12).
              Pilot: true statics 0-6 vs false floor >= 18, precision 1.0.
              Reels never pass L1 (even multi-frame) — structural, by design.
  L2 cosine   multimodal-embedding similarity ranks every candidate (evidence,
              never an acceptance on its own; pilot top-1 accuracy 7/9).
  L3 hook     per-candidate creative/hook hit (Gemini adjudication / OCR layer).
  agreement   when L2's top-1 and L3's unique hit are the SAME candidate,
              accept it. Pilot gate: precision 1.0 at coverage 0.556.

Anything else is an explicit ABSTAIN with a reason and the full ranked proposal
list (per-candidate evidence: pHash distance, cosine, hook hit) so a human can
review. Abstaining is a designed outcome, not a failure: asset-less orphans,
empty candidate windows, and below-threshold fields all land here.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

from matcher.phash import PHASH_TAU, hamming, phash_file
from matcher.sources import EmbeddingProvider, HookSignalProvider, ThumbnailSource

DECISION_MATCH = "match"
DECISION_ABSTAIN = "abstain"

ACCEPTED_BY_PHASH = "phash"
ACCEPTED_BY_AGREEMENT = "agreement"

ABSTAIN_NO_ASSET = "no_orphan_asset"
ABSTAIN_NO_CANDIDATES = "no_candidates"
ABSTAIN_NO_THUMBNAILS = "no_candidate_thumbnails"
ABSTAIN_NO_CONFIDENT_LAYER = "no_confident_layer"


@dataclass(frozen=True)
class Evidence:
    """Per-candidate layer outputs. None = the layer had no signal here."""
    phash_distance: Optional[int]
    cosine: Optional[float]
    hook_hit: Optional[bool]


@dataclass(frozen=True)
class Proposal:
    candidate_id: str
    evidence: Evidence


@dataclass(frozen=True)
class MatchResult:
    orphan_id: str
    decision: str                          # DECISION_MATCH | DECISION_ABSTAIN
    matched_candidate_id: Optional[str]    # set only on match
    accepted_by: Optional[str]             # ACCEPTED_BY_PHASH | ACCEPTED_BY_AGREEMENT
    confidence: Optional[str]              # "high" (phash) | "medium" (agreement)
    abstain_reason: Optional[str]          # set only on abstain
    proposals: Tuple[Proposal, ...]        # always ranked best-first


def _cosine(a, b) -> float:
    na = math.sqrt(float(a @ a))
    nb = math.sqrt(float(b @ b))
    return float(a @ b) / ((na * nb) + 1e-9)


def _rank_key(p: Proposal):
    ev = p.evidence
    return (
        ev.phash_distance if ev.phash_distance is not None else math.inf,
        -ev.cosine if ev.cosine is not None else math.inf,
        p.candidate_id,
    )


def _abstain(orphan_id: str, reason: str, proposals: Sequence[Proposal] = ()) -> MatchResult:
    return MatchResult(orphan_id=orphan_id, decision=DECISION_ABSTAIN,
                       matched_candidate_id=None, accepted_by=None, confidence=None,
                       abstain_reason=reason, proposals=tuple(proposals))


def _unique_hook_pick(hits: Dict[str, bool]) -> Optional[str]:
    picked = [c for c, hit in hits.items() if hit]
    return picked[0] if len(picked) == 1 else None


def match_orphan(
    orphan_id: str,
    orphan_images: Sequence[Path],
    candidate_ids: Sequence[str],
    thumbnails: ThumbnailSource,
    embeddings: Optional[EmbeddingProvider] = None,
    hooks: Optional[HookSignalProvider] = None,
    tau: int = PHASH_TAU,
) -> MatchResult:
    """Run the cascade for one orphan against its candidate window.

    orphan_images may hold several frames/tiles; the pHash layer scores each
    candidate by the MIN distance and the cosine layer by the MAX similarity
    over all (orphan image x candidate thumbnail) pairs.
    """
    orphan_hashes = []
    orphan_vectors = []
    for path in orphan_images:
        try:
            orphan_hashes.append(phash_file(path))
        except (OSError, ValueError):
            continue  # unreadable frame: drop it, the remaining frames still count
        if embeddings is not None:
            vec = embeddings.embed(Path(path))
            if vec is not None:
                orphan_vectors.append(vec)
    if not orphan_hashes:
        return _abstain(orphan_id, ABSTAIN_NO_ASSET)
    if not candidate_ids:
        return _abstain(orphan_id, ABSTAIN_NO_CANDIDATES)

    hook_hits: Dict[str, bool] = hooks.hits(orphan_id, candidate_ids) if hooks else {}

    proposals: List[Proposal] = []
    for cid in candidate_ids:
        thumb_paths = thumbnails.thumbnails_for(cid)
        distance: Optional[int] = None
        cosine: Optional[float] = None
        for tp in thumb_paths:
            try:
                th = phash_file(tp)
            except (OSError, ValueError):
                continue
            d = min(hamming(oh, th) for oh in orphan_hashes)
            distance = d if distance is None else min(distance, d)
            if embeddings is not None and orphan_vectors:
                tv = embeddings.embed(Path(tp))
                if tv is not None:
                    c = max(_cosine(ov, tv) for ov in orphan_vectors)
                    cosine = c if cosine is None else max(cosine, c)
        if distance is None:
            continue  # no usable thumbnail: candidate can't be scored
        proposals.append(Proposal(
            candidate_id=cid,
            evidence=Evidence(phash_distance=distance, cosine=cosine,
                              hook_hit=hook_hits.get(cid)),
        ))

    if not proposals:
        return _abstain(orphan_id, ABSTAIN_NO_THUMBNAILS)
    proposals.sort(key=_rank_key)

    # L1: pHash acceptance.
    best = proposals[0]
    if best.evidence.phash_distance is not None and best.evidence.phash_distance <= tau:
        return MatchResult(orphan_id=orphan_id, decision=DECISION_MATCH,
                           matched_candidate_id=best.candidate_id,
                           accepted_by=ACCEPTED_BY_PHASH, confidence="high",
                           abstain_reason=None, proposals=tuple(proposals))

    # L2 + L3 agreement gate.
    scored = [p for p in proposals if p.evidence.cosine is not None]
    emb_top1 = max(scored, key=lambda p: p.evidence.cosine).candidate_id if scored else None
    hook_pick = _unique_hook_pick(hook_hits)
    if emb_top1 is not None and hook_pick is not None and emb_top1 == hook_pick:
        return MatchResult(orphan_id=orphan_id, decision=DECISION_MATCH,
                           matched_candidate_id=emb_top1,
                           accepted_by=ACCEPTED_BY_AGREEMENT, confidence="medium",
                           abstain_reason=None, proposals=tuple(proposals))

    return _abstain(orphan_id, ABSTAIN_NO_CONFIDENT_LAYER, proposals)

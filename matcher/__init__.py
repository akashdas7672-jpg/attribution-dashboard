"""Matcher — orphan media vs candidate post thumbnails (pHash / embedding / hook cascade).

Validated against the recon-pilot fixtures (tests/fixtures/pilot/); see
matcher/sources.py for the provider seams that wire it to live data later.
"""
from matcher.core import (
    ABSTAIN_NO_ASSET,
    ABSTAIN_NO_CANDIDATES,
    ABSTAIN_NO_CONFIDENT_LAYER,
    ABSTAIN_NO_THUMBNAILS,
    ACCEPTED_BY_AGREEMENT,
    ACCEPTED_BY_PHASH,
    DECISION_ABSTAIN,
    DECISION_MATCH,
    Evidence,
    MatchResult,
    Proposal,
    match_orphan,
)
from matcher.phash import PHASH_TAU, hamming, phash, phash_file
from matcher.thumbs import GraphThumbnailSource
from matcher.sources import (
    EmbeddingProvider,
    FixtureThumbnailSource,
    HookSignalProvider,
    NpzEmbeddingProvider,
    RecordedHookSignals,
    ThumbnailSource,
    VertexRestEmbeddingProvider,
)
from matcher.vision import GeminiVisionAdjudicator

__all__ = [
    "ABSTAIN_NO_ASSET", "ABSTAIN_NO_CANDIDATES", "ABSTAIN_NO_CONFIDENT_LAYER",
    "ABSTAIN_NO_THUMBNAILS", "ACCEPTED_BY_AGREEMENT", "ACCEPTED_BY_PHASH",
    "DECISION_ABSTAIN", "DECISION_MATCH", "Evidence", "MatchResult", "Proposal",
    "match_orphan", "PHASH_TAU", "hamming", "phash", "phash_file",
    "EmbeddingProvider", "FixtureThumbnailSource", "GeminiVisionAdjudicator",
    "GraphThumbnailSource", "HookSignalProvider", "NpzEmbeddingProvider",
    "RecordedHookSignals", "ThumbnailSource", "VertexRestEmbeddingProvider",
]

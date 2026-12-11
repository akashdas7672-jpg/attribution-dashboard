"""Perceptual hash (pHash) — the matcher's cheap, local, deterministic first layer.

Ported verbatim from the validated recon pilot (2026-06-09): 32x32 grayscale
LANCZOS resize -> 2D DCT -> top-left 8x8 block -> median-threshold to a 64-bit
sign vector. Hamming distance between two hashes is the layer's score.

Pilot separation on real FounderHQ pairs (tests/fixtures/pilot/ground_truth.json):
true static/crop pairs landed at distance 0-6 while the best false candidate
(40 real Publer distractors) never came closer than 18. Reel keyframes vs
designed covers stay above tau even with multi-frame sampling (structural, not
a sampling artifact), so video matching falls through to the embedding layer by
design.

PHASH_TAU = 10, tightened from the recon's 12 by the 2026-06-10 LIVE pilot
(docs/PILOT-LIVE.md): across 73 labeled pairs with ~124-candidate windows, true
accepts clustered at 0-10 while the one false accept in the whole run sat at
exactly 12 — a boundary collision the fixture's 47-candidate field never
produced. At 10 the labeled run is 64/64 (precision 1.0); the two distance-12
pairs (one true, one false) fall to the review queue with embedding evidence.

Any change to the resize filter, DCT size, block, or threshold WILL shift the
recorded fixture distances — tests/matcher/test_phash.py locks them.
"""
from __future__ import annotations

from pathlib import Path
from typing import Union

import numpy as np
from PIL import Image

# Accept a candidate when the best Hamming distance is at or below this; abstain above.
PHASH_TAU = 10

_HASH_SIDE = 8     # output block: 8x8 = 64 bits
_DCT_SIDE = 32     # input grid for the DCT


def _gray(img: Image.Image, w: int, h: int) -> np.ndarray:
    return np.asarray(img.convert("L").resize((w, h), Image.Resampling.LANCZOS), dtype=np.float64)


def _dct_matrix(n: int) -> np.ndarray:
    i = np.arange(n)
    k = i.reshape(-1, 1)
    d = np.sqrt(2.0 / n) * np.cos(np.pi * (2 * i + 1) * k / (2 * n))
    d[0, :] = 1 / np.sqrt(n)
    return d


_D = _dct_matrix(_DCT_SIDE)


def phash(img: Image.Image) -> np.ndarray:
    """64-bit perceptual hash of a PIL image as a flat bool array."""
    a = _gray(img, _DCT_SIDE, _DCT_SIDE)
    d = _D @ a @ _D.T
    block = d[:_HASH_SIDE, :_HASH_SIDE].flatten()
    return block > np.median(block)


def phash_file(path: Union[str, Path]) -> np.ndarray:
    """phash of an image file (opened as RGB, matching the pilot's handling)."""
    with Image.open(path) as img:
        return phash(img.convert("RGB"))


def hamming(a: np.ndarray, b: np.ndarray) -> int:
    """Hamming distance between two hashes (0 = identical, 64 = inverse)."""
    return int(np.count_nonzero(a != b))

"""A.I.R.'s matcher, over the wire. Pulse carries NO scorer of its own.

WHY (2026-09-23)
----------------
Until today `matcher/air_scoring.py` was a hand-written transcription of A.I.R.'s
composite scorer, pinned to A.I.R. line numbers in a parity ledger. On the day it
was checked, every pin was stale: A.I.R.'s review floor was 0.0 behind an
`is_candidate` net (the ledger said 0.55); its caption-token line was 3 and
handle-specific (the ledger said 5); the YouTube description lift the ledger
transcribed had been moved out of the caption base; and the composite itself had
stopped being A.I.R.'s decision metric on 2026-09-19 in favour of a calibrated
`p_approve` this repo had never heard of. A transcription is a second scorer, and
a second scorer drifts — there is no discipline that keeps two copies of a moving
algorithm equal.

So the copy is gone. A.I.R. serves its matcher at `/api/internal/matcher/score`
(A.I.R. repo: `matcher_score_api.py`), and every score Pulse shows or stores
comes from that call: the same tokenizer, the same handle-boilerplate removal,
the same unified fusion, the same candidate net and the same calibrated model
that rank A.I.R.'s own review queue, on whatever A.I.R. deployed today. Pulse
sits downstream by construction: `tests/matcher/test_air_client.py` refuses any
scoring function defined in this repo.

WHAT THIS MODULE DOES NOT DO
----------------------------
No thresholds, no bands, no retries that could hide an outage. A run that cannot
reach the scorer STOPS (`AirScorerError`) — it must never quietly propose
nothing, because "nothing matched" and "nothing was scored" are different facts.
Read-only against A.I.R.: the endpoint writes nothing, and neither does this.

CONFIG (Railway variables on the pulse service)
-------------------------------------------------
    AIR_BASE_URL                 default https://air.agency.app
    AIR_INTERNAL_TOKEN           = A.I.R.'s INTERNAL_SYNC_TOKEN (X-Internal-Token)
    AIR_CF_ACCESS_CLIENT_ID      Cloudflare Access service token — A.I.R. sits behind
    AIR_CF_ACCESS_CLIENT_SECRET  Access, same shape A.I.R.'s own GitHub workflows use
"""
from __future__ import annotations

import os

import time

import requests

DEFAULT_BASE_URL = "https://air.agency.app"
SCORE_PATH = "/api/internal/matcher/score"
MATCH_PATH = "/api/internal/matcher/match"

# Bounded retry for transient transport failures. Three attempts total, ~1s then
# ~3s apart: long enough to ride out an edge hiccup, short enough that a genuine
# outage still fails the run promptly rather than stalling it for minutes.
_RETRY_ATTEMPTS = 3
_RETRY_BACKOFF_S = (1.0, 3.0)
# 429 plus every 5xx. Cloudflare's 520-527 live in that range and specifically
# mean the EDGE could not reach the origin, which is the case that prompted this.
_TRANSIENT_STATUS = frozenset({429}) | frozenset(range(500, 600))


def _is_transient(status: int) -> bool:
    return status in _TRANSIENT_STATUS
TIMEOUT_SECS = 120
# A.I.R.'s matcher_score_api.MAX_PAIRS. Mirrored here only to fail BEFORE the request.
MAX_PAIRS = 500

# Pulse's platform names -> A.I.R.'s two-letter codes. The inverse of
# ingest/air_posts._PLAT_MAP; one place, so a `ref` can never name a platform
# A.I.R. does not spell that way.
PLATFORM_CODE = {
    "facebook": "FB", "instagram": "IG", "youtube": "YT", "tiktok": "TT",
    "threads": "TH", "x": "X", "linkedin": "LI",
}


class AirScorerError(RuntimeError):
    """The scorer could not be reached, refused the request, or answered off-contract."""


def config() -> dict:
    """Read the wire config from the environment. Raises AirScorerError naming
    every missing variable, so a misconfigured deploy fails on the first call
    with the fix in the message — not with an empty suggestion table."""
    token = (os.environ.get("AIR_INTERNAL_TOKEN") or "").strip()
    cf_id = (os.environ.get("AIR_CF_ACCESS_CLIENT_ID") or "").strip()
    cf_secret = (os.environ.get("AIR_CF_ACCESS_CLIENT_SECRET") or "").strip()
    missing = [n for n, v in (("AIR_INTERNAL_TOKEN", token),
                              ("AIR_CF_ACCESS_CLIENT_ID", cf_id),
                              ("AIR_CF_ACCESS_CLIENT_SECRET", cf_secret)) if not v]
    if missing:
        raise AirScorerError("A.I.R. scorer is not configured: set " + ", ".join(missing))
    base = (os.environ.get("AIR_BASE_URL") or DEFAULT_BASE_URL).rstrip("/")
    return {"url": base + SCORE_PATH, "match_url": base + MATCH_PATH,
            "token": token, "cf_id": cf_id, "cf_secret": cf_secret}


def score_pairs(pairs: list[dict]) -> dict:
    """POST `pairs` to A.I.R. and return its response verbatim.

    `pairs` is A.I.R.'s contract: [{"a": SIDE, "b": SIDE | None}, ...] where a SIDE
    is {"ref": {"platform", "post_id"}} or {"fields": {...}} — see ticket_adapter for
    how a ticket and a candidate become sides. The response carries one result per
    pair IN ORDER plus `tau`, `review_min`, `min_caption_tokens`, `model_version`
    and `build`; anything short of that shape is an error, never a partial answer.
    """
    if not pairs:
        raise AirScorerError("score_pairs called with no pairs")
    if len(pairs) > MAX_PAIRS:
        raise AirScorerError(f"{len(pairs)} pairs exceeds A.I.R.'s limit of {MAX_PAIRS}")
    cfg = config()
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json",
        "User-Agent": "pulse-matcher/1.0 (read-only)",
        "X-Internal-Token": cfg["token"],
        "CF-Access-Client-Id": cfg["cf_id"],
        "CF-Access-Client-Secret": cfg["cf_secret"],
    }
    try:
        resp = requests.post(cfg["url"], json={"pairs": pairs}, headers=headers,
                             timeout=TIMEOUT_SECS)
    except requests.RequestException as exc:
        raise AirScorerError(f"A.I.R. unreachable: {type(exc).__name__}: {exc}") from exc
    if resp.status_code != 200:
        raise AirScorerError(f"A.I.R. answered {resp.status_code}: {resp.text[:300]}")
    try:
        body = resp.json()
    except ValueError as exc:
        raise AirScorerError("A.I.R. answered non-JSON") from exc
    results = body.get("results") if isinstance(body, dict) else None
    if not body.get("ok") or not isinstance(results, list) or len(results) != len(pairs):
        raise AirScorerError("A.I.R. answered off-contract: "
                             f"ok={body.get('ok') if isinstance(body, dict) else None} "
                             f"results={len(results) if isinstance(results, list) else None} "
                             f"for {len(pairs)} pairs")
    for key in ("tau", "min_caption_tokens"):
        if body.get(key) is None:
            raise AirScorerError(f"A.I.R. answered without `{key}`")
    return body


def score_one_to_many(a: dict, bs: list[dict]) -> dict:
    """ONE ticket against many posts: POST {"a": SIDE, "bs": [SIDE...]}. A.I.R. expands it
    to the probe {a, b: null} plus one pair per b, so the ticket -- and its image -- travel
    once. Results come back as 1 + len(bs) entries, probe first, in order."""
    if len(bs) + 1 > MAX_PAIRS:
        raise AirScorerError(f"1 + {len(bs)} pairs exceeds A.I.R.'s limit of {MAX_PAIRS}")
    return _post_body({"a": a, "bs": bs}, expected=len(bs) + 1)


def match_corpus(a: dict, scope: dict, top_k: int = 25) -> dict:
    """ONE composed draft against A.I.R.'s OWN post dataset. A.I.R. selects the candidates
    (every handle in the portfolio, every platform, inside the window), scores all of
    them, and returns the ranked top_k with each post's identity. Pulse keeps no copy
    of the corpus. Response: {a: FACTS, scope, candidates_total, admitted, results:
    [{post{...}, score, breakdown, is_candidate, p_approve}], tau, model_version, ...}."""
    body = _post_body({"a": a, "scope": scope, "top_k": top_k}, expected=None, url_key="match_url")
    for key in ("candidates_total", "admitted", "a"):
        if body.get(key) is None:
            raise AirScorerError(f"A.I.R. answered without `{key}`")
    return body


def _post_body(payload: dict, expected, url_key: str = "url") -> dict:
    cfg = config()
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json",
        "User-Agent": "pulse-matcher/1.0 (read-only)",
        "X-Internal-Token": cfg["token"],
        "CF-Access-Client-Id": cfg["cf_id"],
        "CF-Access-Client-Secret": cfg["cf_secret"],
    }
    # TRANSIENT failures get a bounded retry; everything else fails immediately.
    #
    # Without this, one blip ends the whole pass. suggest_links makes roughly a
    # thousand of these calls over an hour, so a single momentary Cloudflare
    # hiccup between the edge and A.I.R.'s origin aborts the run and the nightly
    # sync marks the source failed — which is exactly what happened on
    # 2026-09-30 (525 SSL handshake failed, while A.I.R. itself was healthy and
    # answering 200 on three probes seconds later).
    #
    # Only retried: connection/timeout errors, 429, and 5xx — including
    # Cloudflare's 520-527 origin-error range, which say "the edge could not
    # talk to the origin", not "the origin refused you". A 4xx is deterministic
    # (auth, contract, bad request); retrying it just repeats the same answer
    # more slowly. An off-contract 200 is NOT retried either — that is a real
    # disagreement and must surface.
    #
    # Safe to retry because this endpoint is READ-ONLY: A.I.R.'s matcher scores
    # and returns, it writes nothing, so a duplicate request cannot double-apply
    # anything.
    resp = None
    last_err = None
    for attempt in range(_RETRY_ATTEMPTS):
        try:
            resp = requests.post(cfg[url_key], json=payload, headers=headers,
                                 timeout=TIMEOUT_SECS)
        except requests.RequestException as exc:
            last_err = f"A.I.R. unreachable: {type(exc).__name__}: {exc}"
            resp = None
        else:
            if resp.status_code == 200:
                break
            last_err = f"A.I.R. answered {resp.status_code}: {resp.text[:300]}"
            if not _is_transient(resp.status_code):
                raise AirScorerError(last_err)
        if attempt < _RETRY_ATTEMPTS - 1:
            time.sleep(_RETRY_BACKOFF_S[attempt])
    if resp is None or resp.status_code != 200:
        raise AirScorerError(f"{last_err} (after {_RETRY_ATTEMPTS} attempts)")
    try:
        body = resp.json()
    except ValueError as exc:
        raise AirScorerError("A.I.R. answered non-JSON") from exc
    results = body.get("results") if isinstance(body, dict) else None
    if (not body.get("ok") or not isinstance(results, list)
            or (expected is not None and len(results) != expected)):
        raise AirScorerError("A.I.R. answered off-contract: "
                             f"ok={body.get('ok') if isinstance(body, dict) else None} "
                             f"results={len(results) if isinstance(results, list) else None} "
                             f"for {expected} expected")
    for key in ("tau", "min_caption_tokens"):
        if body.get(key) is None:
            raise AirScorerError(f"A.I.R. answered without `{key}`")
    return body

"""Ticket <-> live post, in the shape A.I.R.'s served matcher understands.

A.I.R. scores POSTS. A ClickUp ticket is not a post: it has a hand-authored
title instead of a caption, a workflow close-time instead of a publish
timestamp, a label instead of a network post_type, and its runtime lives in
Google Drive. This module is the translation into the two side shapes
`matcher/air_client.score_pairs` sends — and it is the ONLY place that
translation happens, so the assumptions are stated once and testable.

THE JUDGEMENTS THIS FILE MAKES
------------------------------

1. THE TICKET HAS NO PUBLISH TIMESTAMP, SO NONE IS SENT.
   `content.went_live_at` is when an EDITOR MARKED THE TICKET DONE, not when the
   platform published. Measured on 738 already-linked pairs (2026-08-24,
   /api/diag/ticket-post-lag): median lag 21.6 HOURS, 95.7% of posts published
   AFTER the close, only 3.8% inside A.I.R.'s 30-minute proximity window. Sending
   it would reward one editor's closing habits, not correct matches. The old
   transcription switched the bonus off with a weight override; the honest form
   is not to claim a timestamp we do not have. The DATE still bounds the candidate
   WINDOW (title_candidates.candidate_window) — dates window, timestamps corroborate.

2. HOOK FIRST, TITLE AS A FALLBACK, AND THE FALLBACK IS MARKED.
   `ingest/title_parse` extracts a hook from ~91% of titles; the full title is the
   fallback for the rest and carries the boilerplate the parser exists to strip.
   That is the safe direction (a diluted ticket scores lower, never higher), but a
   reviewer must see which text was compared, so `text_source` rides on the result.

3. USABILITY IS A.I.R.'S LINE, NOT OURS.
   A ticket with too little text to rank is an ABSTAIN, not a low score. Where
   that line sits — how many handle-specific tokens count as a signal
   (`MIN_CAPTION_TOKENS`, 3 as of 2026-09-20) — is A.I.R.'s decision and it moves.
   So the ticket is sent as a PROBE (`b: null`) in the same request as its
   candidates, and A.I.R. answers `has_signal` for it. This repo counts nothing.

4. EVERY CANDIDATE WITH A NATIVE ID IS SENT AS A REFERENCE, WITH FIELDS AS THE FALLBACK.
   Measured 2026-09-24: Sprout's native ids resolve to A.I.R. rows for 75% of recent
   main-handle Instagram posts and 48% of Facebook ones. Sent as `{"ref": {platform,
   post_id}, "fields": {...}}`, A.I.R. scores its OWN row when it holds the post —
   pHash, handle boilerplate, transcript, every column it has and we do not — and
   falls back to our fields when it does not. Nothing is dropped either way.

5. THE TICKET'S DRIVE ASSET TRAVELS AS AN IMAGE, AND A.I.R. HASHES IT.
   The first production read (2026-09-24) admitted 0 of 40 scorable tickets on
   caption alone: hooks and captions rarely share four tokens. A.I.R. carries a
   visual fingerprint for essentially every recent main-handle post, so the
   ticket's poster frame (`source_drive_url`) is sent as `image_b64` and A.I.R.
   computes the hash with its own algorithm. This repo never hashes: two sides
   hashed by two implementations would silently never match.

6. THE CANDIDATES ARE A.I.R.'S, NOT OURS (2026-09-24, operator).
   Pulse's own `posts` mirror is an out-of-date partial copy of A.I.R.'s post
   dataset (it resolved to A.I.R. rows for 75% of recent IG and 48% of FB
   candidates and never held YouTube or Threads). So the draft is sent with a
   SCOPE — portfolio, the ticket's platform when it names one, the publish
   window around the ticket's date — and A.I.R. selects and scores every post of
   every handle in that scope from its own dataset. `match_ticket` returns those
   posts as `AirPost` identities (permalink, native id, platform, handle,
   published_at, caption); nothing here reads a local posts table.

WHAT THIS MODULE DOES NOT DO
----------------------------
No thresholds (suggest_links), no scoring maths of any kind (A.I.R.), no writes.
Dict in, dict out.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Optional

from matcher import air_client as AC
from web import duration as duration_rule

# A.I.R.'s platform codes -> Pulse's names (the inverse of air_client.PLATFORM_CODE).
PLATFORM_NAME = {v: k for k, v in AC.PLATFORM_CODE.items()}


@dataclass(frozen=True)
class AirPost:
    """A post as A.I.R. identifies it, the only candidate shape the suggestion pass
    stores. `post_id` is 'air:<CODE>:<native id>' — stable, and never a row in our
    own posts table."""
    post_id: str
    permalink: Optional[str]
    native_post_id: Optional[str]
    platform: Optional[str]          # Pulse's name ('instagram'), from A.I.R.'s code
    platform_code: Optional[str]     # A.I.R.'s code ('IG')
    handle: Optional[str]
    published_at: Optional[str]
    caption: Optional[str]
    post_type: Optional[str]
    duration_secs: Optional[float]
    air_id: Optional[int]            # post_performance.id
    # A.I.R.'s own thumbnail URL, carried verbatim — NEVER derived. The host
    # varies by platform (air-thumbs.agency.app for FB/IG/TT/TH, i.ytimg.com
    # for YouTube, pbs.twimg.com for some X), so the tempting
    # `air-thumbs/<PLAT>/<native_id>.jpg` shortcut is 100% right for FB/IG/TT/TH
    # and 0% right for YouTube. Measured 2026-09-29: 80% derivable overall,
    # which is exactly the kind of mostly-works rule that silently blanks one
    # platform.
    thumbnail_url: Optional[str] = None
    source: str = "air"


def air_post(p: dict) -> AirPost:
    code = (p.get("platform") or "").upper() or None
    return AirPost(post_id=f"air:{code}:{p.get('post_id')}", permalink=p.get("post_url"),
                   native_post_id=(str(p["post_id"]) if p.get("post_id") is not None else None),
                   platform=PLATFORM_NAME.get(code), platform_code=code, handle=p.get("handle"),
                   published_at=p.get("published_at"), caption=p.get("caption"),
                   post_type=p.get("post_type"), duration_secs=duration_rule.secs(p.get("duration_seconds")),
                   air_id=p.get("id"), thumbnail_url=p.get("thumbnail_url"))

# Ticket format vocabulary -> the post_type LABELS A.I.R.'s post_format.derive()
# reads (VIDEO: reel/short/video; STATIC: image/carousel; TEXT: text). Ticket
# formats come from `content.title_format` / `content.asset_type`, which
# ingest/title_parse derives from the editor's own title text.
_TICKET_POST_TYPE = {
    "reel": "reel",
    "reels": "reel",
    "short": "short",
    "shorts": "short",
    "video": "video",
    "carousel": "carousel",
    "bsu": "image",
    "image": "image",
    "photo": "image",
    "static": "image",
    "text": "text",
    "text post": "text",
}

# Sprout/our post_format -> the same label vocabulary, for a `fields` live side.
_FORMAT_POST_TYPE = {
    "INSTAGRAM_REEL": "reel",
    "FACEBOOK_REEL": "reel",
    "YOUTUBE_SHORT": "short",
    "TIKTOK_VIDEO": "video",
    "YOUTUBE_VIDEO": "video",
    "INSTAGRAM_MEDIA": "image",
    "FACEBOOK_POST": "text",
    "THREADS_POST": "text",
    "TWEET": "text",
    "LINKEDIN_PERSONAL_POST": "text",
}


def _get(row: Any):
    """A .get for dicts, sqlite3.Row and TextCandidate alike."""
    if hasattr(row, "get"):
        return row.get

    def g(key, default=None):
        try:
            return row[key]
        except (IndexError, KeyError, TypeError):
            return getattr(row, key, default)
    return g


def _first_text(*values) -> tuple[Optional[str], Optional[str]]:
    """First non-blank value and the NAME of the field it came from."""
    for name, v in values:
        if v and str(v).strip():
            return str(v).strip(), name
    return None, None


def ticket_post_type(title_format: Optional[str], asset_type: Optional[str]) -> Optional[str]:
    """The ticket's format as a post_type label A.I.R. derives a format from, or None."""
    for raw in (title_format, asset_type):
        key = (raw or "").strip().lower()
        if key in _TICKET_POST_TYPE:
            return _TICKET_POST_TYPE[key]
    return None


def post_type_of_format(post_format: Optional[str]) -> Optional[str]:
    """A live post's post_format in the same label vocabulary, or None."""
    return _FORMAT_POST_TYPE.get((post_format or "").strip().upper())


def from_ticket(row: Any, image_b64: Optional[str] = None) -> dict:
    """A ticket row -> {"side": SIDE | None, "text", "text_source"}.

    `row` is anything the candidates query selects (title_hook, title,
    title_format, asset_type, clickup_tags, drive_duration_secs). `image_b64` is
    the Drive poster frame when the caller fetched one (judgement 5). `side` is
    None when there is neither text nor image — nothing to send.
    """
    get = _get(row)
    text, source = _first_text(("title_hook", get("title_hook")), ("title", get("title")))
    if not text and not image_b64:
        return {"side": None, "text": None, "text_source": None}
    fields = {
        "caption": text or "",
        "image_b64": image_b64,
        # ClickUp's task tags, as A.I.R.'s curated `tags` column (structured_tags
        # unions it into the hashtag namespace exactly like a YT creator tag).
        "tags": get("clickup_tags"),
        "duration_seconds": duration_rule.secs(get("drive_duration_secs")),
        "post_type": ticket_post_type(get("title_format"), get("asset_type")),
        # Judgement 1: no `published_at`, no `platform` (a ticket is not on a
        # platform; A.I.R.'s is_cross reads the pair as same-surface, the
        # reference level of its model). Absent keys are absent evidence.
    }
    return {"side": {"fields": {k: v for k, v in fields.items() if v is not None}},
            "text": text, "text_source": source}


def from_post(row: Any) -> dict:
    """A live post (TextCandidate or row) -> a SIDE.

    Any post with a native id on a platform A.I.R. spells -> `ref` (judgement 4),
    ALWAYS with `fields` beside it as the fallback: caption, description, platform
    code, publish timestamp, duration, post_type label, hashtags / mentions / tags.
    """
    get = _get(row)
    platform = AC.PLATFORM_CODE.get((get("platform") or "").strip().lower())
    native = get("native_post_id")
    side: dict = {}
    if native and platform:
        side["ref"] = {"platform": platform, "post_id": str(native)}
    fields = {
        "caption": get("caption") or "",
        "caption_description": get("caption_description"),
        "platform": platform,
        "published_at": get("published_at"),
        "duration_seconds": duration_rule.secs(get("duration_secs")),
        "post_type": post_type_of_format(get("post_format")),
        "hashtags": get("hashtags"),
        "mentions": get("mentions"),
        "tags": get("tags"),
    }
    side["fields"] = {k: v for k, v in fields.items() if v is not None}
    return side


def usability(probe: dict, min_caption_tokens: int) -> tuple[bool, Optional[str]]:
    """A.I.R.'s answer for the ticket side -> (usable, reason). Judgement 3."""
    facts = probe.get("a") or {}
    if facts.get("has_signal"):
        return True, None
    return False, f"no_signal:{facts.get('caption_tokens', 0)}<{min_caption_tokens}"


def signals_available(fa: dict, fb: dict) -> dict:
    """Which signals had EVIDENCE on both sides, as opposed to scoring zero
    because the pair disagreed. A reviewer (and any later calibration) needs
    to tell a weak match from a thinly-observed one."""
    return {
        "caption": bool(fa.get("caption_tokens")) and bool(fb.get("caption_tokens")),
        "time": bool(fa.get("has_timestamp")) and bool(fb.get("has_timestamp")),
        "duration": bool(fa.get("has_duration")) and bool(fb.get("has_duration")),
        "visual": bool(fa.get("has_phash")) and bool(fb.get("has_phash")),
    }


def score_ticket(ticket_row: Any, candidates: list,
                 image_b64: Optional[str] = None) -> tuple[dict, list, dict]:
    """One ticket against its candidates, as one-to-many requests.

    Returns (probe, results, meta):
      probe    A.I.R.'s facts for the ticket side ({"a": FACTS, ...})
      results  one per candidate, in order — either {"error": ...} (a ref A.I.R.
               does not hold AND no fields to fall back on) or {"score",
               "breakdown", "is_candidate", "p_approve", "signals_available",
               "resolved" (A.I.R. scored its own row)}
      meta     {"tau", "review_min", "min_caption_tokens", "model_version", "build"}

    The ticket (and its image) travel once per request. A wide window can hold
    more candidates than A.I.R. takes per request (the first production ticket
    had 907): candidates are chunked at A.I.R.'s limit and every chunk must answer
    with the same model, or the ticket's numbers are not comparable and the run
    stops. Raises AirScorerError if the ticket has nothing to send, if A.I.R. is
    unreachable, or if A.I.R. serves no calibrated model — a p_approve-less answer
    cannot be banded and must not be banded on something else instead.
    """
    t = from_ticket(ticket_row, image_b64=image_b64)
    if t["side"] is None:
        raise AC.AirScorerError("score_ticket called for a ticket with nothing to send")
    sides = [from_post(c) for c in candidates]
    per = AC.MAX_PAIRS - 1
    raw_all, meta = [], None
    for i in range(0, max(len(sides), 1), per):
        body = AC.score_one_to_many(t["side"], sides[i:i + per])
        if body.get("model_version") is None:
            raise AC.AirScorerError("A.I.R. served no calibrated model; refusing to band "
                                    "on an uncalibrated score")
        m = {k: body.get(k) for k in ("tau", "review_min", "min_caption_tokens",
                                      "model_version", "build")}
        if meta is None:
            meta = m
            raw_all.append(body["results"][0])          # the probe, once
        elif m["model_version"] != meta["model_version"] or m["tau"] != meta["tau"]:
            raise AC.AirScorerError(f"A.I.R. changed model or tau mid-ticket ({meta} -> {m})")
        raw_all.extend(body["results"][1:])
    probe, raw = raw_all[0], raw_all[1:]
    results = []
    for r in raw:
        if "error" in r or r.get("p_approve") is None:
            results.append({"error": r.get("error") or "unscored"})
            continue
        results.append({
            "score": r["score"],
            "breakdown": r["breakdown"],
            "is_candidate": bool(r["is_candidate"]),
            "p_approve": float(r["p_approve"]),
            "signals_available": signals_available(r.get("a") or {}, r.get("b") or {}),
            "resolved": (r.get("b") or {}).get("source") == "ref",
        })
    return probe, results, meta


def match_ticket(ticket_row: Any, scope: dict, image_b64: Optional[str] = None,
                 top_k: int = 25) -> tuple[dict, list, dict]:
    """One composed draft against A.I.R.'s corpus (judgement 6).

    Returns (probe, results, meta):
      probe    {"a": FACTS} — A.I.R.'s facts for the draft (has_signal decides usability)
      results  ranked by A.I.R.: [(AirPost, {"score", "breakdown", "is_candidate",
               "p_approve", "signals_available"})]
      meta     {"tau", "review_min", "min_caption_tokens", "model_version", "build",
                "candidates_total", "admitted", "scope"}
    """
    t = from_ticket(ticket_row, image_b64=image_b64)
    if t["side"] is None:
        raise AC.AirScorerError("match_ticket called for a ticket with nothing to send")
    body = AC.match_corpus(t["side"], scope, top_k=top_k)
    if body.get("model_version") is None:
        raise AC.AirScorerError("A.I.R. served no calibrated model; refusing to band "
                                "on an uncalibrated score")
    meta = {k: body.get(k) for k in ("tau", "review_min", "min_caption_tokens", "model_version",
                                     "build", "candidates_total", "admitted", "truncated", "scope")}
    probe = {"a": body.get("a") or {}}
    results = []
    for r in body["results"]:
        if r.get("p_approve") is None:
            continue
        results.append((air_post(r.get("post") or {}), {
            "score": r["score"],
            "breakdown": r["breakdown"],
            "is_candidate": bool(r["is_candidate"]),
            "p_approve": float(r["p_approve"]),
            "signals_available": signals_available(probe["a"], r.get("b") or {}),
            "resolved": True,
        }))
    return probe, results, meta


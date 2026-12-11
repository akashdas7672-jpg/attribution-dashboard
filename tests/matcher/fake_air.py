"""A WIRE STUB for A.I.R.'s served matcher — tests only, never imported by the app.

This is NOT a transcription of A.I.R.'s scorer and must never become one: that
is the second-scorer trap this repo just deleted (matcher/air_scoring.py). The
numbers here are placeholders with the right SHAPE and the right monotonic
behaviour — shared content is admitted, none is not, a corroborator adds — so
Pulse's PLUMBING (the probe, the bands, refs vs fields, contested, ambiguous,
human-decision preservation) can be exercised without a network. What A.I.R.
would actually say about any pair is A.I.R.'s business.

    from tests.matcher import fake_air; fake_air.install()
"""
from __future__ import annotations

import json
import re

from matcher import air_client as AC

CALLS: list = []       # every `pairs` list sent, in order — for wire assertions
MATCHES: list = []     # every (a, scope, top_k) corpus match asked for
POSTS: dict = {}       # (platform_code, post_id) -> fields, resolves `ref` sides
# The stub's CORPUS for match_corpus: one entry per post, in A.I.R.'s identity shape
# plus the scoring fields. Tests register posts here instead of inserting local rows.
CORPUS: list = []      # [{"platform": "IG", "post_id": ..., "post_url", "handle", "published_at",
                       #   "caption", "post_type", "duration_seconds", "id", "hashtags"...}]
TAU = 0.80
MIN_CAPTION_TOKENS = 3
MODEL_VERSION = "fake-logit#0"
BUILD = "fake"

_STOP = {"the", "and", "you", "for", "with", "that", "this", "about", "your", "are",
         "was", "not", "but", "how", "why", "what", "from", "have", "has", "all",
         "can", "will", "just", "into", "out", "our", "its", "they", "them", "their"}


def _tokens(text) -> set:
    return {w for w in re.findall(r"[a-z0-9']+", (text or "").lower())
            if len(w) >= 3 and w not in _STOP}


def _tags(*raws) -> set:
    out: set = set()
    for raw in raws:
        if not raw:
            continue
        try:
            val = json.loads(raw) if isinstance(raw, str) else raw
        except (ValueError, TypeError):
            continue
        if isinstance(val, (list, tuple, set)):
            out |= {str(x).strip().lower().lstrip("#") for x in val if str(x).strip()}
    return out


def _fields(side):
    """ref first (POSTS registry), fields as the fallback — A.I.R.'s rule."""
    if side is None:
        return None
    if "ref" in side:
        r = side["ref"]
        hit = POSTS.get((r.get("platform"), str(r.get("post_id"))))
        if hit is not None:
            return dict(hit, _source="ref")
    f = side.get("fields")
    return dict(f, _source="fields") if f is not None else None


def _phash(f: dict):
    """The stub's stand-in for A.I.R.'s server-side dHash: the image bytes' identity."""
    return f.get("image_phash") if f.get("image_phash") is not None else (
        hash(f["image_b64"]) if f.get("image_b64") else None)


def _facts(f: dict) -> dict:
    n = len(_tokens(f.get("caption")))
    ph = _phash(f)
    return {"caption_tokens": n, "has_signal": n >= MIN_CAPTION_TOKENS or ph is not None,
            "has_phash": ph is not None,
            "has_duration": f.get("duration_seconds") is not None,
            "has_timestamp": f.get("published_at") is not None,
            "platform": f.get("platform"), "source": f.get("_source", "fields")}


def _score(a: dict, b: dict):
    ta, tb = _tokens(a.get("caption")), _tokens(b.get("caption"))
    shared = len(ta & tb)
    base = (shared / min(len(ta), len(tb))) if (shared >= 4 and ta and tb) else 0.0
    da, db_ = a.get("duration_seconds"), b.get("duration_seconds")
    dur = 0.10 if (da is not None and db_ is not None and abs(float(da) - float(db_)) <= 5) else 0.0
    tag = 0.10 if (_tags(a.get("tags"), a.get("hashtags")) & _tags(b.get("tags"), b.get("hashtags"))) else 0.0
    tm = 0.10 if (a.get("published_at") and a.get("published_at") == b.get("published_at")) else 0.0
    pa, pb = _phash(a), _phash(b)
    vis = 1.0 if (pa is not None and pb is not None and pa == pb) else 0.0
    base_from = "visual" if vis * 0.92 > base else "caption"
    base = max(base, 0.92 * vis)
    final = min(1.0, base + dur + tag + tm)
    bd = {"base_containment": round(base, 3), "caption_base": round(base if base_from == "caption" else 0.0, 3),
          "visual_sim": vis, "hamming": (0 if vis else None), "base_from": base_from,
          "time_bonus": tm, "duration_bonus": dur, "length_bonus": 0.0, "hashtag_bonus": tag,
          "jaccard_specific": round(shared / len(ta | tb), 4) if (ta | tb) else 0.0,
          "shared_specific": min(shared, 10) / 10.0, "scorer": "fake", "final": round(final, 3)}
    is_cand = base > 0
    p = round(min(0.99, 0.15 + 0.8 * final), 4) if is_cand else 0.02
    return round(final, 4), bd, is_cand, p


def score_pairs(pairs: list) -> dict:
    CALLS.append(pairs)
    results = []
    for pair in pairs:
        fa = _fields(pair.get("a"))
        if fa is None:
            results.append({"error": "unknown_post_a"})
            continue
        out = {"a": _facts(fa), "b": None, "score": None, "breakdown": None,
               "is_candidate": False, "p_approve": None}
        if pair.get("b") is not None:
            fb = _fields(pair["b"])
            if fb is None:
                results.append({"error": "unknown_post_b"})
                continue
            s, bd, cand, p = _score(fa, fb)
            out.update(b=_facts(fb), score=s, breakdown=bd, is_candidate=cand, p_approve=p)
        results.append(out)
    return {"ok": True, "results": results, "model_version": MODEL_VERSION, "tau": TAU,
            "review_min": 0.0, "min_caption_tokens": MIN_CAPTION_TOKENS, "build": BUILD}


def score_one_to_many(a: dict, bs: list) -> dict:
    """The one-to-many shape, expanded exactly as A.I.R. expands it."""
    return score_pairs([{"a": a, "b": None}] + [{"a": a, "b": b} for b in bs])


def register_post(platform: str, post_id: str, *, post_url: str, caption: str,
                  published_at: str, handle: str = "founderhq", post_type: str = "reel",
                  duration_seconds=None, hashtags=None, tags=None, image_b64=None, air_id=None) -> dict:
    """Put one post into the stub's corpus (and the ref registry)."""
    code = AC.PLATFORM_CODE.get(platform.lower(), platform.upper())
    p = {"platform": code, "post_id": str(post_id), "post_url": post_url, "caption": caption,
         "published_at": published_at, "handle": handle, "post_type": post_type,
         "duration_seconds": duration_seconds, "hashtags": hashtags, "tags": tags,
         "image_b64": image_b64, "id": air_id or (len(CORPUS) + 1)}
    CORPUS.append(p)
    POSTS[(code, str(post_id))] = p
    return p


def match_corpus(a: dict, scope: dict, top_k: int = 25) -> dict:
    """A.I.R.'s corpus match, over the stub corpus: scope by platform + window, score all."""
    MATCHES.append((a, scope, top_k))
    fa = _fields(a)
    lo, hi = scope["published_from"][:10], scope["published_to"][:10]
    plats = scope.get("platforms")
    rows = [p for p in CORPUS if lo <= (p.get("published_at") or "")[:10] <= hi
            and (not plats or p["platform"] in plats)]
    scored = []
    for p in rows:
        s, bd, cand, pa = _score(fa, p)
        ident = {k: p.get(k) for k in ("id", "platform", "post_id", "post_url", "handle",
                                       "published_at", "caption", "duration_seconds", "post_type")}
        scored.append({"post": ident, "b": _facts(dict(p, _source="ref")), "score": s,
                       "breakdown": bd, "is_candidate": cand, "p_approve": pa})
    scored.sort(key=lambda x: (-x["p_approve"], -x["score"], x["post"]["id"]))
    return {"ok": True, "a": _facts(fa), "scope": dict(scope), "candidates_total": len(rows),
            "admitted": sum(1 for x in scored if x["is_candidate"]), "results": scored[:top_k],
            "model_version": MODEL_VERSION, "tau": TAU, "review_min": 0.0,
            "min_caption_tokens": MIN_CAPTION_TOKENS, "build": BUILD}


def install() -> None:
    """Route matcher.air_client's wire calls to the stub for this process."""
    CALLS.clear()
    MATCHES.clear()
    AC.score_pairs = score_pairs
    AC.score_one_to_many = score_one_to_many
    AC.match_corpus = match_corpus

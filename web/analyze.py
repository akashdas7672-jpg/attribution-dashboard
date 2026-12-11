"""Track B v1 — "Analyze this winner": why a top post works + how to reformat it.

ONE structured gemini-2.5-flash multimodal call per post (the 2026-06-12 pilot
measured: OCR verbatim-perfect, timestamped EDLs, $0.003–0.02/item), behind the
sync-job async pattern and a per-post cache on the volume.

Retrieval (per-platform truth, measured):
  * instagram — Graph API route A with META_SYSTEM_USER_TOKEN:
      /{native_post_id}?fields=media_type,media_url,thumbnail_url,children{…}.
      Falls back to thumbnail_url + caption when media_url is withheld
      (copyrighted-audio reels).
  * youtube — no download: Gemini ingests the public watch URL (fileData).
  * facebook — Graph API via a PER-PAGE token minted from META_SYSTEM_USER_TOKEN
      (GET /{page_id}?fields=access_token — FB Page reads need a Page token, not
      the system-user token itself). native_post_id is {page_id}_{post_id};
      reels/videos → MP4+duration, photo posts → image, multi-photo → per-tile,
      withheld video → cover-only, text/link-only → honest no_media. A page the
      token can't access yields a named page_token_unavailable error, never a crash.
  * linkedin / tiktok — no direct media path; when the post's ClickUp lineage
      bridges to an instagram/youtube sibling, analyze THAT and label it
      ("Analyzed via the Instagram version"). Bridge reality: the key is post_key
      over the post's own permalink, so TIKTOK can bridge (tiktok.com/video/<id>
      keys) while LINKEDIN honestly never does today (post_key abstains on its
      URLs — a known miss beats a false credit); those fail with the no-path story.

The call (the recon's three weak spots, fixed):
  * responseSchema-enforced JSON (Vertex side), validated again at parse time.
  * every why_it_works item must carry observable evidence (verbatim quote or
    timestamp); the prompt instructs omitting anything ungroundable.
  * duration routing: media under ~20s skips the EDL and returns honest
    repost-with-tweaks notes (mp4 duration parsed from the moov/mvhd box —
    no ffmpeg on the box or in the image).

Guardrails: suggest-never-auto-write stands. This module writes NOTHING to
ClickUp or attribution.db — its only writes are cache JSON files. The "Draft
reformat ticket" button in the panel routes through the existing Create Ticket
confirm-before-write path; a human clicks create, always.

Cache: hosted-born derived state → volume files (NOT attribution.db, the same
doctrine as dismissals/usage.db). One JSON per post id; re-analyze only on
demand (force). Restart honesty: running jobs live in process memory only — a
container death mid-analysis drops the post back to "none" and the button
returns; nothing ever fakes completion.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import sys
import threading
import time
import unicodedata
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from fastapi import FastAPI, HTTPException, Query, Request
from pydantic import BaseModel

MODEL = "gemini-2.5-flash"
MODEL_URL = ("https://us-central1-aiplatform.googleapis.com/v1/projects/"
             "founderhq-attribution/locations/us-central1/publishers/google/"
             f"models/{MODEL}:generateContent")
GRAPH = "https://graph.facebook.com/v21.0"
# gemini-2.5-flash Vertex list price ($/token); cost reported per analysis.
IN_RATE, OUT_RATE = 0.30 / 1e6, 2.50 / 1e6
SHORT_VIDEO_S = 20          # under this, an EDL is theater — route to repost mode
VERTEX_TIMEOUT_S = 300
GRAPH_TIMEOUT_S = 60
# A Vertex 429 is a rate-limit collision (two panel clicks landing in the same
# quota bucket), not a broken request — retry it ONCE after a short pause, then
# fail honestly. Long enough to clear a burst, short enough that a real quota
# outage still reports quickly instead of hanging the job.
VERTEX_RETRY_BACKOFF_S = 10.0
ANALYZABLE = ("instagram", "youtube", "facebook")   # direct media paths; everything else bridges
# A quoted span shorter than this is not a citation — it's a word ("Founder",
# "understand") that matches the corpus by accident and would ground anything.
MIN_QUOTE_CHARS = 8

_lock = threading.Lock()
_jobs: Dict[str, dict] = {}        # post_id -> {"state": "running", ...}
_failures: Dict[str, dict] = {}    # post_id -> last failure (in-memory only)


class AnalyzeError(RuntimeError):
    """A named, user-renderable failure. `reason` is a stable machine code."""

    def __init__(self, message: str, *, reason: str = "error"):
        super().__init__(message)
        self.reason = reason


def _now() -> float:
    return time.time()


def _iso(ts: Optional[float] = None) -> str:
    return datetime.fromtimestamp(ts if ts is not None else _now(),
                                  tz=timezone.utc).isoformat(timespec="seconds")


# --------------------------------------------------------------------------- #
# The evidence gate — RULE 1's own definition, enforced in code
# --------------------------------------------------------------------------- #
# RULE 1 ("EVIDENCE OR SILENCE", build_prompt) is an INSTRUCTION to the model,
# not a check: nothing in this module ever verified that a claim was grounded.
# It was also scoped by its own wording to why_it_works, leaving
# reformats[].rationale — the field the panel actually renders, and the only
# field carrying guidance at all in repost/static mode — with no rule and no
# check. Measured on the 10 real cached analyses (4 static, 5 edl, 1 repost):
# 18 of 20 rationales cited nothing from the creative they described.
#
# This gate applies RULE 1's OWN definition of evidence — "a verbatim on-screen
# text quote, a quoted spoken line, or a timestamp" — to rationale, in code, on
# the way out. An ungrounded reformat is DROPPED, never softened: the panel
# abstains rather than showing playbook prose as if it were an observation.
#
# why_it_works is gated too, but NOT with this same quote-or-silence rule.
# That field's legitimate evidence is often visual ("the heart shape around
# the text", "shot at night on a wet road") — true observations of the pixels
# that carry no quotable span. A text matcher cannot see pixels, so applying
# is_grounded here would delete 18 of 56 measured items, most of them sound.
# Instead it gets a false-quote-only rule (why_item_is_honest, below): an item
# survives unless it makes a quoted claim that is false. See _gate_why_it_works.
#
# That rule was FIRST reused verbatim from note_is_honest (edl[].note's own
# gate) by analogy, then measured directly against why_it_works on the real
# cache corpus (var/analysis/*.json, 5 posts, 32 items) rather than assumed
# safe by that analogy — an adversarial review of this change caught the gap
# between "reused the same design" and "validated it against this field's own
# data". The strict rule withheld 7 of 32 (22%), and every one of the 7 was a
# real quote of the creative, not an invention — a materially worse
# precision profile than note_is_honest's own precedent (2 real fabrications
# caught out of 31 notes). why_item_is_honest adds loose matching
# (_cites(loose=True), why_it_works-only — is_grounded and note_is_honest are
# unaffected) to fold away the two differences that were pure restyling, not
# a different claim: "$15" vs "15", and a "," where the transcript has a "."
# at the same clause. Post-fix, measured on the same corpus: 4 of 32 (12%)
# remain withheld — a self-censored word the model dropped between its own
# transcript and its own why_it_works, and on-screen captions that paraphrase
# the spoken-audio transcript at the same timestamp closely enough to look
# like a citation without being a word-for-word one. Both are genuine claims
# this evidence corpus (hook + transcript, never a full on-screen-caption OCR
# — see evidence_corpus) cannot verify either way, not inventions, and the
# gate is right to withhold rather than guess. The withheld-item UI/ticket
# copy (web/ui-next/analyze.jsx) says exactly that — "didn't match... closely
# enough to verify" — not that it was invented, because that stronger claim
# is not what this check proves.
#
# What this gate can and cannot do: it verifies CITATION, not TRUTH. The corpus
# it checks against (hook + transcript) is itself model output, so a claim that
# quotes a mis-transcribed line still passes. It catches invention that cites
# nothing — the measured failure — not a faithful citation of a bad transcript.
# Quoted spans, bounded so a pathological string can't walk the whole corpus.
# Single quotes need boundary guards: an apostrophe inside a word is not a
# quote mark, and treating it as one turns ordinary prose into a "citation" —
# "This leans on Founder's directness and TikTok's algorithm" would otherwise
# offer up `s directness and TikTok` as a quoted span and could ground on it.
_QUOTE_RES = (
    re.compile(r'"([^"]{1,400})"'),
    re.compile(r"“([^”]{1,400})”"),
    re.compile(r"(?<![0-9A-Za-z])'([^']{1,400})'(?![0-9A-Za-z])"),
    re.compile(r"(?<![0-9A-Za-z])‘([^’]{1,400})’(?![0-9A-Za-z])"),
)
# Closed-class English. Only ever makes the gate stricter, and only for English
# filler — a Spanish or Portuguese caption has no tokens here, so nothing in it
# is wrongly treated as connective tissue.
_STOPWORDS = frozenset("""
a an the and or but so than then that this these those there here if because as
of in on at to for with from into onto out up down off over under again once
is are was were be been being am do does did doing done have has had having
i you he she it we they me him her us them my your his its our their mine yours
not no nor never very just only also too any some all both each few more most
other own same such can will would should could may might must shall let
what which who whom whose when where why how about after before between during
don't didn't doesn't isn't aren't wasn't weren't won't wouldn't can't couldn't
""".split())


def _norm(text: Any) -> str:
    """Fold the differences that are not differences: unicode form, curly vs
    straight quotes, runs of whitespace, case."""
    s = unicodedata.normalize("NFKC", str(text or ""))
    s = s.replace("’", "'").replace("‘", "'")
    s = s.replace("“", '"').replace("”", '"')
    return re.sub(r"\s+", " ", s).strip().lower()


def _quoted_spans(text: str) -> List[str]:
    """Every quoted span — straight or curly, single or double."""
    raw = str(text or "")
    out: List[str] = []
    for pattern in _QUOTE_RES:
        out += pattern.findall(raw)
    return [s for s in (x.strip() for x in out) if s]


def evidence_corpus(analysis: dict) -> str:
    """What the model recorded as observable in THIS creative: every transcript
    line, plus the hook — which in static mode is where the OCR'd on-screen text
    lands (the transcript is empty there by RULE 2, so without the hook a static
    post could never ground at all).

    Tolerant of shapes validate_analysis would have rejected: this runs on
    whatever JSON is on the volume, which may predate the current schema or have
    been truncated, and a malformed cache file must not take the endpoint down."""
    parts = [analysis.get("hook")]
    transcript = analysis.get("transcript")
    if isinstance(transcript, list):
        parts += [seg.get("line") for seg in transcript if isinstance(seg, dict)]
    return _norm(" ‖ ".join(p for p in parts if isinstance(p, str)))


def _word_char(ch: str) -> bool:
    """An apostrophe is part of the word, not a boundary. Without this a
    contraction splits into two "words" and a fragment certifies as a quote —
    worst of all one that shears off the negation, so the "verbatim quote"
    asserts the OPPOSITE of the line: `"t work for"` out of "they DON'T work
    for you". Ten such shears exist in the real cached corpora."""
    return ch.isalnum() or ch == "'"


def _has_content_word(span: str) -> bool:
    """Does the span cite anything of substance, or is it pure connective
    tissue? Every real corpus measured offers function-word runs long enough to
    clear MIN_QUOTE_CHARS ("and i don't", "they don't work for"), so length
    alone cannot tell a citation from a shrug. Verified against every real
    grounding on record — 'make money', "And I don't give a...", 'FOLDING AFTER
    A BAD DAY…' — all carry a content word and all still pass."""
    return any(tok and tok not in _STOPWORDS and len(tok) >= 3
               for tok in re.findall(r"[0-9a-z']+", span))


_TRAILING_PUNCT_RE = re.compile(r"[.,;:!?…]")


def _strip_non_decimal_punct(match: "re.Match[str]", text: str) -> str:
    before = text[match.start() - 1] if match.start() else ""
    after = text[match.end()] if match.end() < len(text) else ""
    if before.isdigit() and after.isdigit():
        return match.group(0)     # "12.5" / "3,900" — a decimal point or
                                   # thousands separator IS the claim, not
                                   # styling around it; stripping it would
                                   # merge "12.5" into "125", a DIFFERENT
                                   # number the creative never said.
    return ""


def _loosen(text: str) -> str:
    """Strip the two differences measured to be pure restyling, not a
    different claim: a "$15" the model writes as plain "15" (or the
    reverse), and a comma/period that differs only because the SAME quote
    sits at a clause boundary in one field's prose and a sentence boundary in
    the other's. Never used for rationale or edl[].note — see _cites(loose=).

    Punctuation between two digits is left alone (see
    _strip_non_decimal_punct): an adversarial review caught that stripping it
    unconditionally merges "12.5%" into "125%", grounding a fabricated
    quote of a number 10x the real one. Only a mid-sentence/end-of-quote
    comma or period — one with a non-digit on at least one side — is
    restyling; one sandwiched between two digits is the number itself."""
    s = re.sub(r"\$(\d)", r"\1", text)
    return _TRAILING_PUNCT_RE.sub(lambda m: _strip_non_decimal_punct(m, s), s)


def _cites(span: str, corpus: str, *, loose: bool = False) -> bool:
    """Is `span` a quotation of `corpus` — present, word-aligned, and carrying
    something to cite? A bare substring test also accepts a mid-word fragment
    ("ou need to qui" inside "you need to quit"), which quotes nothing.

    loose=True additionally folds away punctuation/currency-notation noise
    (see _loosen) before searching. Applying the SAME transform to both span
    and corpus can only ever make a real match easier to find — it cannot
    manufacture a match that wasn't already a real, word-aligned substring,
    so it never lets an invented quotation ground. Default False: is_grounded
    (rationale) and note_is_honest (edl note) do not pass this and are
    byte-for-byte unaffected by its existence."""
    if not _has_content_word(span):
        return False
    if loose:
        span, corpus = _loosen(span), _loosen(corpus)
    for match in re.finditer(re.escape(span), corpus):
        before = corpus[match.start() - 1] if match.start() else " "
        after = corpus[match.end()] if match.end() < len(corpus) else " "
        if not (_word_char(before) or _word_char(after)):
            return True
    return False


def is_grounded(text: str, analysis: dict) -> Tuple[bool, str]:
    """RULE 1's evidence test, in code: a rationale must QUOTE this creative.
    Returns (grounded, why) — `why` names the anchor that passed, or says what
    was missing, so an abstain is explainable.

    RULE 1 also names a timestamp as evidence, and this deliberately does not
    accept one. Two rounds of attack killed that branch:
      * "inside the media duration" lets any plausible timecode stapled onto
        unchanged playbook prose pass ("add trending audio and cut at 0:44");
      * "matches a transcribed moment" is barely better, because the SAME model
        call writes both the transcript and the rationale — the model marks its
        own homework — and ordinary reformat prose is full of incidental
        timecodes that collide with it ("crop to a 9:16 aspect ratio", "trim to
        a 0:15 cut") and would ground by accident.
    A quotation has neither weakness, and it costs nothing: across every real
    payload measured (10 cached + 3 re-analysed), all 7 groundings were
    quotations and ZERO relied on a timestamp."""
    corpus = evidence_corpus(analysis)
    for span in _quoted_spans(text):
        norm = _norm(span)
        if len(norm) >= MIN_QUOTE_CHARS and _cites(norm, corpus):
            return True, f"quotes this creative verbatim: {span[:80]!r}"
    return False, "quotes nothing from this creative"


_CLOCK_RE = re.compile(r"\s*(?:(\d+):)?(\d{1,2}):(\d{2})(?:\.\d+)?\s*")
_BARE_S_RE = re.compile(r"\s*(\d+(?:\.\d+)?)\s*s?\s*")


def note_is_honest(note: Any, analysis: dict) -> Tuple[bool, str]:
    """The same evidence test as `is_grounded`, quantified for a DIFFERENT field.

    An EDL note is not a rationale, and gating it identically would be wrong.
    A rationale is free-floating prose: it asserts "reformat this because X" with
    no anchor of its own, so absence of a quotation is exactly the signal that it
    is playbook filler — hence quote-or-silence. A note is a LABEL on a window
    whose in/out has already passed `edl_grounding` and therefore already points
    into the real media. "Start with Founder asking age and the response" on a
    verified 0:02–0:05 cut invents nothing; it describes the segment it is
    attached to.

    Measured on the 31 notes in the real cached corpus: 24 quote nothing (and are
    accurate labels — spot-checked against the timestamped transcript), 5 quote
    and cite, 2 quote something that is not in the creative. Requiring an
    affirmative quotation would withhold 26 of 31 (84%) to catch those 2, and
    would strip every cut list back to bare timestamps in both the panel and the
    ticket — undoing the "the prose goes, the cut stays" split the gate was
    built to preserve.

    So a note's dangerous move is the one a note can actually make: asserting
    verbatim content that does not exist. EVERY checkable quoted span must cite
    the creative — `all`, not `is_grounded`'s `any`, because a note that pairs
    one true quote with one invented one is still carrying an invention into a
    ticket. Spans below MIN_QUOTE_CHARS or with no content word are not
    citations at all (the same judgement `is_grounded` makes) and are neither
    grounds nor evidence of fabrication.

    The two real fabrications this catches, both of which reached the ticket
    builder unchecked: 'Start hunting for garage/yard sales, thrift stores, junk
    in your house' (nowhere in the creative) and 'do nothing right for 10 years
    and still be young.' (the line is "...for 10 years and THEN still be young")."""
    corpus = evidence_corpus(analysis)
    for span in _quoted_spans(str(note or "")):
        norm = _norm(span)
        if len(norm) < MIN_QUOTE_CHARS or not _has_content_word(norm):
            continue          # not a citation claim — unverifiable either way
        if not _cites(norm, corpus):
            return False, f"quotes something this creative never says: {span[:80]!r}"
    return True, ""


def why_item_is_honest(item: Any, analysis: dict) -> Tuple[bool, str]:
    """note_is_honest's rule (false-quote-only, not quote-or-silence — see
    _gate_why_it_works for why that fits this field's shape), plus loose
    matching (_cites(loose=True)) for THIS FIELD ONLY.

    why_it_works and transcript are written in the SAME model call but are
    two SEPARATE pieces of prose about the same creative — unlike an edl
    note, which labels a span of the transcript it was generated alongside.
    Measured directly against this field on the real cache corpus (5 posts,
    32 items): strict note_is_honest withholds 7 (22%), and every one of the
    7 is a real quote of the creative restyled, not invented — three cases
    are exactly what loose exists to fix (a trailing "," where the transcript
    has ".", "$15" where the transcript has "15"); the rest (a self-censored
    word, an on-screen caption paraphrasing the spoken-audio transcript at
    the same timestamp) are genuine claims this evidence corpus cannot
    verify either way, not inventions, and loosening correctly leaves them
    withheld rather than guessing. Every fabricated-quote case in
    test_why_it_works_gate_holds_under_attack still fails under loose
    matching, because loosening only folds away punctuation/currency
    notation — it cannot manufacture a match for words that are not there."""
    corpus = evidence_corpus(analysis)
    for span in _quoted_spans(str(item or "")):
        norm = _norm(span)
        if len(norm) < MIN_QUOTE_CHARS or not _has_content_word(norm):
            continue          # not a citation claim — unverifiable either way
        if not _cites(norm, corpus, loose=True):
            return False, f"quotes something this creative never says: {span[:80]!r}"
    return True, ""


def _seconds(value: Any) -> Optional[float]:
    """'0:06' / '1:02:33' / '12' / '12s' -> seconds. None if it isn't a time."""
    text = str(value or "")
    match = _CLOCK_RE.fullmatch(text)
    if match:
        hours, minutes, secs = match.groups()
        return int(hours or 0) * 3600 + int(minutes) * 60 + int(secs)
    match = _BARE_S_RE.fullmatch(text)
    return float(match.group(1)) if match else None


def media_has_no_timeline(retrieval: Any) -> Optional[str]:
    """Does the analyzed media have NO time axis at all? Returns a noun phrase
    naming the defect (it lands in the withheld marker), or None.

    This is the distinction `duration_s is None` cannot make, and the whole
    reason a cut list needs a second precondition. An unknown duration has two
    very different causes:

      * MOTION THE MODEL WATCHED, which we merely failed to measure — YouTube is
        handed to Gemini as a fileUri and never downloaded, so there is no local
        file to parse; and an ordinary mp4 can defeat `mp4_duration_s`
        (fragmented / non-mvhd containers). The timestamps may be exactly right.
        Nothing here is checkable, and `edl_grounding` says so — but nothing
        here is fabricated either, so the cut survives.
      * NO MOTION AT ALL in what the model was shown: a single photo (`image`),
        one cover frame standing in for a video Instagram/Facebook withheld
        (`cover_only`), or a carousel of photos (`carousel` with
        `carousel_has_video` False). Every row is invented by construction —
        there is no axis for a row to point into, and no per-row test can tell
        a good row from a bad one, because none of them can be good.

    Note what the second bullet claims and what it does not. For `cover_only`
    the ORIGINAL video has a timeline; what is missing is any sight of it — the
    model was handed one JPEG, so its timestamps cannot be observations. The
    test throughout is "was there motion in the analyzed media", not "does a
    timeline exist somewhere in the world".

    The carousel case keys on `carousel_has_video`, recorded by `retrieve` when
    it inlines a child, and NOT on `duration_s is None`. Those differ on a real
    input: an Instagram carousel whose video child is a fragmented mp4 gets the
    video bytes sent to Gemini but leaves `duration_s` None, and withholding
    that cut would contradict the first bullet — the same parse failure on a
    single-video post keeps its cut. A carousel with the field ABSENT (any
    payload cached before this existed) returns None: we cannot establish that
    a timeline is impossible, so we do not claim it. Measured cost of that
    conservatism: zero, the one carousel on the hosted volume carries a
    duration and is range-checked normally.

    Measured on the real corpus before this was written (docs/w2-edl-no-duration-
    gate-2026-07-27/recon.md): 10 of 16 hosted analyses are no-duration, and all
    25 no-duration cut rows on record are the FIRST kind (YouTube). All 6 hosted
    still-image analyses emitted no cut at all — the static prompt holds today,
    so this costs zero real rows while closing the hole prompt compliance is
    currently the only thing guarding.

    `retrieval` is built by `retrieve` from the media fetch, never from the
    model's response — `_parse_vertex` fills `analysis` and nothing else — so
    unlike `note_withheld` or `grounded_by` there is no forged value to strip
    here. A mode we do not recognise, or a payload with no retrieval at all,
    returns None for the same reason the absent-field carousel does."""
    if not isinstance(retrieval, dict):
        return None
    mode = retrieval.get("mode")
    if mode == "image":
        return "timestamps for a still image, which has no timeline"
    if mode == "cover_only":
        return "timestamps for a cover frame, not the video itself"
    if mode == "carousel" and retrieval.get("carousel_has_video") is False:
        return "timestamps for a carousel of photos, with no video in it"
    return None


def edl_grounding(edl: Any, duration_s: Optional[float],
                  no_timeline: Optional[str] = None) -> Tuple[bool, str]:
    """Is this cut list a cut of the ACTUAL media? A rationale is prose and has
    to quote something; an EDL is timestamps, and it grounds itself by pointing
    into the media — so the two are checked separately and one may survive
    without the other.

    Every segment must parse, run forwards, and (when we know the media's
    length) land inside it. One bad segment fails the whole list: a cut list
    with an invented row is not a list you can hand an editor.

    `no_timeline` (from `media_has_no_timeline`) is the precondition to all of
    that: on media with no time axis, the list is rejected whole without any
    per-row test, because no row can point into an axis that isn't there. It is
    checked before the per-segment loop deliberately — "this is a still image"
    is more use to an editor than "row 3 doesn't parse", and both are true.

    When duration is unknown but a timeline DOES exist — YouTube, which is never
    downloaded, so there is no duration to parse — the timestamps cannot be
    checked at all. They are still shown, because the cut is the deliverable and
    the model did watch the video, but `why` says plainly that nothing was
    verified rather than implying it was.

    On failure `why` names the defect, so a withheld cut can say what was wrong
    with it instead of vanishing. The one case that returns an EMPTY reason is
    an absent cut list: nothing was rejected there, because nothing was offered
    — that is repost/static mode working as instructed, not a fabrication.
    (What actually keeps a correct `edl: []` from acquiring a withheld marker
    is `cut_withheld`'s `bool(ref.get("edl"))` term in `gate_payload`, not this
    early return — an adversarial review swapped the checks here and the served
    payloads were byte-identical. This return still matters for the reason
    STRING: an empty one is what tells the marker apart from a rejection.)"""
    if not isinstance(edl, list) or not edl:
        return False, ""
    if no_timeline:
        return False, no_timeline
    for seg in edl:
        if not isinstance(seg, dict):
            return False, "a segment of the cut list isn't a cut"
        start, end = _seconds(seg.get("in")), _seconds(seg.get("out"))
        if start is None or end is None:
            return False, "timestamps that don't parse as times"
        if end <= start:
            return False, "a segment that doesn't run forwards"
        if duration_s is not None and end > duration_s + 1:
            return False, (f"timestamps past the end of the {duration_s:.0f}s media")
    if duration_s is None:
        return True, "cut points not verified — this media's length is unknown"
    return True, f"cut points land inside the {duration_s:.0f}s media"


def _gate_notes(edl: Any, analysis: dict) -> Tuple[List[dict], int]:
    """Blank every note that quotes what this creative never said; keep the cut.

    Per-segment, not per-reformat: a fabricated note costs a label, and taking
    the whole cut down for it would throw away timestamps that `edl_grounding`
    just verified against the media.

    BLANKED, not merely flagged — the same treatment a withheld rationale gets,
    and for the same reason. `anzDraftPrefill` reads `seg.note` straight into a
    real ClickUp ticket description (analyze.jsx:67), so text left in place for
    a well-behaved client to skip is one careless consumer away from a ticket.
    The reason is deliberately NOT carried on the payload either: it would quote
    the fabrication back, and the served payload is what the ticket builder
    reads. The raw model output stays on the volume, so it remains auditable."""
    out: List[dict] = []
    withheld = 0
    for seg in edl or []:
        if not isinstance(seg, dict):
            continue
        # Our verdict is the only one that counts. A model-supplied
        # "note_withheld" is stripped first, exactly as a model-supplied
        # "grounded_by" cannot forge an anchor: left in place, a forged True
        # would make the panel report an honest note as withheld, and a forged
        # False is a claim about a check only this function performs.
        seg = {k: v for k, v in seg.items() if k != "note_withheld"}
        if note_is_honest(seg.get("note"), analysis)[0]:
            out.append(seg)
            continue
        out.append({**seg, "note": "", "note_withheld": True})
        withheld += 1
    return out, withheld


def _gate_why_it_works(items: Any, analysis: dict) -> Tuple[List[str], int]:
    """Drop every why_it_works item that quotes what this creative never said;
    keep the rest. Same false-quote-only rule as _gate_notes/note_is_honest,
    applied to a different list — why_it_works is model prose about the SAME
    creative, not part of its own evidence corpus (evidence_corpus reads hook
    + transcript only), so quoting it back at itself would not be a citation
    either — via why_item_is_honest, not note_is_honest itself: see that
    function for the measured reason this field also needs loose matching.

    Non-string items are dropped silently, matching _gate_notes' treatment of
    a non-dict segment — an unusable shape, not a claim to adjudicate."""
    out: List[str] = []
    withheld = 0
    for item in items if isinstance(items, list) else []:
        if not isinstance(item, str):
            continue
        if why_item_is_honest(item, analysis)[0]:
            out.append(item)
        else:
            withheld += 1
    return out, withheld


def gate_payload(payload: Optional[dict]) -> Optional[dict]:
    """Gate a reformat's two carriers INDEPENDENTLY, and drop it only when both
    fail. Ungrounded prose is withheld; a cut list that points into the actual
    media survives without it, because the timestamped cut is the deliverable an
    editor executes and it grounds itself. A reformat with neither goes.

    (The first cut of this dropped the whole card whenever the rationale failed,
    on the reasoning that the card's existence asserts "reformat this to X". It
    also threw away 9 of the 12 real, structurally-valid cut lists on record.)

    "Points into the actual media" has a precondition the duration check alone
    could not express: the media must HAVE a timeline. `media_has_no_timeline`
    reads that off `retrieval` and, when there is none, the cut is rejected
    whole — a still image cannot be cut at 0:04, however well-formed the row.
    That is deliberately narrower than "we could not verify it": YouTube and an
    unparseable mp4 keep their cuts, because a timeline exists there and the
    model watched it. See that function for the corpus measurement.

    hook and transcript are returned untouched — archive_moments reads them out
    of this same cache as its retrieval corpus (archive_moments.py:685-689) and
    a stripped hook would silently change which archive moments surface on a
    different screen entirely. why_it_works IS gated (see _gate_why_it_works),
    just not by is_grounded — a false-quote-only rule, same as edl[].note.

    Applied on the way OUT, not on the way in: the cache file on disk keeps the
    raw model output, so what the model actually said stays auditable.

    Returns a new payload; the input is never mutated. read_cache re-parses from
    disk on every call today, so mutation would be safe — but the poll interval
    makes memoizing that read tempting, and a gate that edits its input would
    then eat the cached copy on the first pass."""
    if not isinstance(payload, dict):
        return payload
    analysis = payload.get("analysis")
    if not isinstance(analysis, dict):
        return payload            # nothing shaped like an analysis to show
    raw_why = analysis.get("why_it_works")
    try:
        why_kept, why_withheld = _gate_why_it_works(raw_why, analysis)
    except Exception:  # noqa: BLE001 — an honesty gate fails CLOSED
        why_kept = []
        why_withheld = len(raw_why) if isinstance(raw_why, list) else 0
    reformats = analysis.get("reformats")
    if not isinstance(reformats, list):
        # Unusable shape. Fail CLOSED — returning it untouched would hand the
        # client reformats this function never checked, which is the one thing
        # the gate exists to prevent.
        return {**payload, "analysis": {**analysis, "why_it_works": why_kept, "reformats": []},
                "evidence_gate": {"kept": 0, "withheld": 0, "why_withheld": why_withheld}}
    retrieval = payload.get("retrieval")
    if not isinstance(retrieval, dict):
        retrieval = {}
    duration = retrieval.get("duration_s")
    # Computed once per payload, not per reformat: it describes the media, not
    # the proposal. Every reformat on a still image is cut from the same still.
    no_timeline = media_has_no_timeline(retrieval)
    kept, withheld, prose_withheld, notes_withheld = [], 0, 0, 0
    cuts_withheld = 0
    cuts_no_timeline = 0
    cuts_unshown = 0
    for ref in reformats:
        try:
            if not isinstance(ref, dict):
                raise TypeError("reformat is not an object")
            grounded, why = is_grounded(ref.get("rationale", ""), analysis)
            edl_ok, edl_why = edl_grounding(ref.get("edl"), duration,
                                            no_timeline=no_timeline)
            # Only a surviving cut has notes to gate; a rejected one is emptied
            # below and its notes go with it.
            segments, note_cut = (_gate_notes(ref.get("edl"), analysis)
                                  if edl_ok else ([], 0))
            cut_withheld = not edl_ok and bool(ref.get("edl"))
        except Exception:  # noqa: BLE001 — an honesty gate fails CLOSED
            # Whatever went wrong, we could not establish grounding, so we do
            # not show it. Never let a malformed cache file either crash the
            # endpoint or slip an unverified rationale through.
            withheld += 1
            continue
        # Counted before the drop check: a fabricated cut list is a fabricated
        # cut list whether or not its reformat also had grounded prose to
        # survive on. The per-reformat marker below can only ride on a card that
        # survived; this counter records every rejection either way.
        cuts_withheld += cut_withheld
        # A strict subset of cuts_withheld, counted separately because it is the
        # only rejection reason that is a fact about the MEDIA rather than about
        # the cut list — useful to tell "the model invented a cut for a photo"
        # apart from "the model got a timestamp wrong" without parsing prose.
        # Keyed on the reason ACTUALLY returned, not merely on the medium: a
        # malformed `edl` ("0:04-1:12" as a bare string) is rejected by the
        # shape guard before the no-timeline rule is ever consulted, and
        # counting it here would contradict the marker the card carries.
        cuts_no_timeline += bool(cut_withheld and no_timeline
                                 and edl_why == no_timeline)
        if not grounded and not edl_ok:
            withheld += 1          # nothing here is anchored to the creative
            # The card that would have carried the `edl_withheld` marker is
            # about to disappear, so the rejection has nowhere to be stated.
            # Counted so the panel's abstain block can say it out loud instead
            # of rendering exactly like a post that never proposed a cut —
            # which is the silent vanish this whole gate family exists to end.
            cuts_unshown += cut_withheld
            continue
        # Strip any model-supplied verdict before writing our own, as _gate_notes
        # does for note_withheld: these fields report what THIS function
        # concluded, and a forged one would have the panel narrate a check that
        # never ran.
        out = {k: v for k, v in ref.items()
               if k not in ("edl_withheld", "edl_checked", "grounded_by",
                            "rationale_withheld")}
        out["edl"] = segments
        notes_withheld += note_cut
        # A cut the gate REJECTED and a post that never had one both served
        # `edl: []` and rendered identically — so the panel and the ticket said
        # "no cut here" when the truth was "the model invented a cut and we
        # caught it". Only a non-empty cut list can be rejected; an absent one
        # is repost/static mode doing as instructed and is not a withholding.
        if cut_withheld:
            out["edl_withheld"] = edl_why or "the cut didn't check out against this media"
        if grounded:
            out["grounded_by"] = why
        else:
            # The prose goes; the cut stays. Blanked rather than left in place,
            # so no consumer downstream can render or ticket it by accident.
            out["rationale"] = ""
            out["rationale_withheld"] = True
            prose_withheld += 1
        if edl_ok:
            out["edl_checked"] = edl_why
        kept.append(out)
    return {**payload,
            "analysis": {**analysis, "why_it_works": why_kept, "reformats": kept},
            "evidence_gate": {"kept": len(kept), "withheld": withheld,
                              "rationale_withheld": prose_withheld,
                              "note_withheld": notes_withheld,
                              "edl_withheld": cuts_withheld,
                              "edl_no_timeline": cuts_no_timeline,
                              "edl_withheld_unshown": cuts_unshown,
                              "why_withheld": why_withheld}}


# --------------------------------------------------------------------------- #
# Cache — one JSON per post on the volume (same placement logic as syncjob)
# --------------------------------------------------------------------------- #
def _cache_dir() -> Path:
    override = os.environ.get("ANALYSIS_CACHE_DIR")
    if override:
        p = Path(override)
    else:
        from db import db  # noqa: PLC0415

        db_dir = db.get_db_path().parent
        p = (db_dir / "analysis" if str(db_dir) == "/data"
             else Path(__file__).resolve().parent.parent / "var" / "analysis")
    p.mkdir(parents=True, exist_ok=True)
    return p


def _cache_path(post_id: str) -> Path:
    return _cache_dir() / (hashlib.sha1(post_id.encode()).hexdigest() + ".json")


def read_cache(post_id: str) -> Optional[dict]:
    """Every served analysis passes through here — it is the single choke point.
    Proof by exhaustion of the two client paths: a cache hit reaches the browser
    via request_analysis → already_answered → here; a fresh analysis reaches it
    only via GET /api/analysis → job_status → here, because _run_thread discards
    run_analysis's return value. So gating here gates both, plus every analysis
    already sitting on the volume, with no migration and no re-analysis."""
    path = _cache_path(post_id)
    if not path.is_file():
        return None
    try:
        return gate_payload(json.loads(path.read_text()))
    except (OSError, json.JSONDecodeError):
        return None


def _write_cache(post_id: str, payload: dict) -> None:
    path = _cache_path(post_id)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, indent=1, ensure_ascii=False))
    tmp.replace(path)  # atomic on POSIX — a poll never reads a half-written file


# --------------------------------------------------------------------------- #
# mp4 duration — moov/mvhd box walk (no ffmpeg anywhere in this stack)
# --------------------------------------------------------------------------- #
def mp4_duration_s(data: bytes) -> Optional[float]:
    """Duration in seconds from the mvhd box, or None when unparseable."""

    def boxes(start: int, end: int):
        off = start
        while off + 8 <= end:
            size = int.from_bytes(data[off:off + 4], "big")
            btype = data[off + 4:off + 8]
            header = 8
            if size == 1:  # 64-bit largesize
                if off + 16 > end:
                    return
                size = int.from_bytes(data[off + 8:off + 16], "big")
                header = 16
            if size < header or off + size > end:
                return
            yield btype, off + header, off + size
            off += size

    try:
        for btype, s, e in boxes(0, len(data)):
            if btype != b"moov":
                continue
            for bt2, s2, _e2 in boxes(s, e):
                if bt2 != b"mvhd":
                    continue
                version = data[s2]
                if version == 1:
                    timescale = int.from_bytes(data[s2 + 20:s2 + 24], "big")
                    duration = int.from_bytes(data[s2 + 24:s2 + 32], "big")
                else:
                    timescale = int.from_bytes(data[s2 + 12:s2 + 16], "big")
                    duration = int.from_bytes(data[s2 + 16:s2 + 20], "big")
                return duration / timescale if timescale > 0 else None
    except Exception:  # noqa: BLE001 — a weird container yields None, never a crash
        return None
    return None


# --------------------------------------------------------------------------- #
# Retrieval — patchable seams (tests monkeypatch these module functions)
# --------------------------------------------------------------------------- #
def _graph_media(native_id: str, token: str) -> dict:
    import requests  # noqa: PLC0415

    fields = ("media_type,media_product_type,media_url,thumbnail_url,"
              "children{media_type,media_url,thumbnail_url}")
    resp = requests.get(f"{GRAPH}/{native_id}",
                        params={"fields": fields, "access_token": token},
                        timeout=GRAPH_TIMEOUT_S)
    body = resp.json()
    if "error" in body:
        msg = body["error"].get("message", "unknown Graph error")
        raise AnalyzeError(f"Instagram media lookup failed: {msg}", reason="graph_error")
    return body


def _download(url: str) -> bytes:
    import requests  # noqa: PLC0415

    resp = requests.get(url, timeout=120)
    resp.raise_for_status()
    return resp.content


def _inline(data: bytes, mime: str) -> dict:
    return {"inlineData": {"mimeType": mime,
                           "data": base64.b64encode(data).decode()}}


# --------------------------------------------------------------------------- #
# Facebook retrieval — per-page token + FB feed-post media (mirrors IG route A)
# --------------------------------------------------------------------------- #
_page_tokens: Dict[str, str] = {}   # page_id -> Page access token (in-process cache)


def _page_token(page_id: str, su_token: str) -> str:
    """Mint (and cache) a Page access token for `page_id` from the system-user
    token. FB Page reads require a PAGE token, not the system-user token; the
    minted token is long-lived (expires_at=0). Raises a NAMED error when the
    token can't be minted (the system user holds no role on that page) — never a
    crash, so a hosted deployment whose token lacks the page role degrades to an
    honest message, not a 500."""
    cached = _page_tokens.get(page_id)
    if cached:
        return cached
    import requests  # noqa: PLC0415

    try:
        resp = requests.get(f"{GRAPH}/{page_id}",
                            params={"fields": "access_token", "access_token": su_token},
                            timeout=GRAPH_TIMEOUT_S)
        token = resp.json().get("access_token")
    except Exception as exc:  # noqa: BLE001 — any transport/JSON failure -> named error
        raise AnalyzeError("Couldn't reach Facebook to authorize this Page.",
                           reason="page_token_unavailable") from exc
    if not token:
        raise AnalyzeError(
            "This deployment's Meta token can't access the Facebook Page for this "
            "post (no Page role).", reason="page_token_unavailable")
    _page_tokens[page_id] = token
    return token


def _graph_fb_media(native_id: str, page_token: str) -> dict:
    """FB Page post media via a Page token — the FB analogue of _graph_media.
    Returns the attachments envelope; raises a named error on a Graph error."""
    import requests  # noqa: PLC0415

    fields = "attachments{media_type,media,subattachments{media,media_type},target,title}"
    resp = requests.get(f"{GRAPH}/{native_id}",
                        params={"fields": fields, "access_token": page_token},
                        timeout=GRAPH_TIMEOUT_S)
    body = resp.json()
    if "error" in body:
        msg = body["error"].get("message", "unknown Graph error")
        raise AnalyzeError(f"Facebook media lookup failed: {msg}", reason="graph_error")
    return body


def _facebook_media_parts(
        target: dict) -> Tuple[List[dict], str, Optional[float], List[str]]:
    """(gemini parts, mode, duration_s, notes) for an FB Page post — mirrors IG
    route A, but FB reads need a per-page token minted from the {page_id} prefix
    of native_post_id ({page_id}_{post_id}):

      video (reel / video post) -> inline MP4 (+ mvhd duration)
      withheld video            -> cover-only (defensive; recon never hit it)
      multi-photo album         -> per-tile inline JPEGs
      single photo              -> inline JPEG
      text / link-only          -> named no_media error
    """
    su_token = os.environ.get("META_SYSTEM_USER_TOKEN")
    if not su_token:
        raise AnalyzeError(
            "Facebook media retrieval isn't configured on this deployment "
            "(META_SYSTEM_USER_TOKEN is not set).", reason="no_token")
    native_id = target.get("native_post_id")
    if not native_id or "_" not in native_id:
        raise AnalyzeError("Post has no native Facebook media id.", reason="no_media")

    page_token = _page_token(native_id.split("_")[0], su_token)
    meta = _graph_fb_media(native_id, page_token)
    atts = (meta.get("attachments") or {}).get("data") or []
    if not atts:
        raise AnalyzeError(
            "Facebook post has no media attachment (text or link-only post).",
            reason="no_media")
    a = atts[0]
    media = a.get("media") or {}
    subs = (a.get("subattachments") or {}).get("data") or []
    media_type = (a.get("media_type") or "").lower()
    notes: List[str] = []

    # video (reel or native video): the MP4 lives on media.source.
    if media_type == "video" or media.get("source"):
        if media.get("source"):
            blob = _download(media["source"])
            return [_inline(blob, "video/mp4")], "video", mp4_duration_s(blob), notes
        cover = (media.get("image") or {}).get("src")
        if cover:
            notes.append("Facebook withheld the video file — analyzed the cover "
                         "image and caption only.")
            return ([{"text": "COVER FRAME (the video itself was not retrievable — "
                              "analyze what's visible):"},
                     _inline(_download(cover), "image/jpeg")], "cover_only", None, notes)
        raise AnalyzeError("Facebook returned neither the video file nor a cover "
                           "for this post.", reason="no_media")

    # multi-photo album -> one inline JPEG per tile (checked before single photo:
    # the top attachment can also carry a cover image).
    if len(subs) > 1:
        parts: List[dict] = []
        for i, s in enumerate(subs, 1):
            src = ((s.get("media") or {}).get("image") or {}).get("src")
            if src:
                parts.append({"text": f"SLIDE {i}:"})
                parts.append(_inline(_download(src), "image/jpeg"))
        if not parts:
            raise AnalyzeError("Facebook album has no retrievable slides.",
                               reason="no_media")
        return parts, "carousel", None, notes

    # single photo
    src = (media.get("image") or {}).get("src")
    if src:
        return [_inline(_download(src), "image/jpeg")], "image", None, notes

    raise AnalyzeError(
        "Facebook returned no retrievable media for this post (text or link-only).",
        reason="no_media")


def _post_row(conn, post_id: str) -> Optional[dict]:
    row = conn.execute(
        """SELECT p.post_id, p.platform, p.post_format, p.published_at,
                  p.permalink, p.native_post_id, ct.title AS caption
           FROM posts p LEFT JOIN content ct ON ct.content_id = p.content_id
           WHERE p.post_id = ?""", (post_id,)).fetchone()
    return dict(row) if row else None


def _bridge(conn, post_key_fn: Callable, permalink: Optional[str],
            own_platform: str) -> Tuple[Optional[dict], List[str]]:
    """(instagram/youtube sibling post row | None, sibling platform names).

    The same ClickUp bridge lineage uses: permalink → post_key → clickup Live
    Link mirror → parent_event → sibling tickets' Live Links → sprout posts.
    Platform names exclude the post's own platform (the "already ran on" list)."""
    key0 = post_key_fn(permalink) if permalink else None
    if not key0:
        return None, []
    conn.create_function("post_key", 1, post_key_fn, deterministic=True)
    row = conn.execute(
        """SELECT ct.parent_event FROM posts p
           JOIN content ct ON ct.content_id = p.content_id
           WHERE p.source = 'clickup' AND p.permalink IS NOT NULL
             AND ct.parent_event IS NOT NULL AND post_key(p.permalink) = ?
           LIMIT 1""", (key0,)).fetchone()
    if not row:
        return None, []
    parent_event = row["parent_event"]
    platforms = [r[0] for r in conn.execute(
        """SELECT DISTINCT platform FROM content
           WHERE parent_event = ? AND platform IS NOT NULL ORDER BY platform""",
        (parent_event,)) if (r[0] or "").lower() != own_platform]
    sibling = conn.execute(
        """SELECT sp.post_id, sp.platform, sp.post_format, sp.published_at,
                  sp.permalink, sp.native_post_id, ct2.title AS caption
           FROM content ct2
           JOIN posts cp ON cp.content_id = ct2.content_id
                AND cp.source = 'clickup' AND cp.permalink IS NOT NULL
           JOIN posts sp ON sp.source = 'sprout' AND sp.permalink IS NOT NULL
                AND post_key(sp.permalink) = post_key(cp.permalink)
           WHERE ct2.parent_event = ? AND LOWER(ct2.platform) IN ('instagram', 'youtube')
           ORDER BY CASE LOWER(ct2.platform) WHEN 'instagram' THEN 0 ELSE 1 END
           LIMIT 1""", (parent_event,)).fetchone()
    return (dict(sibling) if sibling else None), platforms


def retrieve(post: dict, conn, post_key_fn: Callable) -> Tuple[List[dict], dict]:
    """(gemini media parts, retrieval record). Raises AnalyzeError with a named
    reason when there is honestly no path."""
    own_platform = (post.get("platform") or "").lower()
    sibling, already = _bridge(conn, post_key_fn, post.get("permalink"), own_platform)

    target, via = post, None
    if own_platform not in ANALYZABLE:
        if not sibling:
            raise AnalyzeError(
                f"No media path for {own_platform or 'this platform'} — and no "
                "Instagram/YouTube version of this creative is linked yet "
                "(lineage unlocks via ticket Live Links and Review Queue accepts).",
                reason="no_path")
        target, via = sibling, (sibling.get("platform") or "").lower()

    notes: List[str] = []
    duration: Optional[float] = None
    # None = "not a carousel, or we never asked". Only ever set to a bool on a
    # carousel, so an older cached payload's ABSENCE of it is distinguishable
    # from a measured False.
    carousel_has_video: Optional[bool] = None
    platform = (target.get("platform") or "").lower()

    if platform == "youtube":
        if not target.get("permalink"):
            raise AnalyzeError("YouTube post has no permalink to ingest.", reason="no_media")
        # Vertex rejects fileData with an empty mimeType ("Unable to submit request
        # because it has an empty mimeType parameter in fileData") — a YouTube URL
        # still needs the type declared. video/* is the documented value for the
        # YouTube fileUri path (no download; Gemini fetches the video itself).
        parts = [{"fileData": {"mimeType": "video/*", "fileUri": target["permalink"]}}]
        mode = "youtube"
    elif platform == "instagram":
        token = os.environ.get("META_SYSTEM_USER_TOKEN")
        if not token:
            raise AnalyzeError(
                "Instagram media retrieval isn't configured on this deployment "
                "(META_SYSTEM_USER_TOKEN is not set).", reason="no_token")
        if not target.get("native_post_id"):
            raise AnalyzeError("Post has no native Instagram media id.", reason="no_media")
        meta = _graph_media(target["native_post_id"], token)
        media_type = meta.get("media_type")
        parts = []
        if media_type == "CAROUSEL_ALBUM":
            mode = "carousel"
            carousel_has_video = False
            children = (meta.get("children") or {}).get("data", [])
            for i, child in enumerate(children, 1):
                parts.append({"text": f"SLIDE {i}:"})
                if child.get("media_type") == "VIDEO" and child.get("media_url"):
                    blob = _download(child["media_url"])
                    duration = max(duration or 0, mp4_duration_s(blob) or 0) or duration
                    # Recorded separately from `duration`, which conflates "no
                    # video here" with "a video whose container we couldn't
                    # measure" — mp4_duration_s returns None on a fragmented or
                    # non-mvhd mp4, and BOTH leave duration None. The gate needs
                    # the difference: motion the model watched is a timeline,
                    # measurable or not. See media_has_no_timeline.
                    carousel_has_video = True
                    parts.append(_inline(blob, "video/mp4"))
                elif child.get("media_url") or child.get("thumbnail_url"):
                    parts.append(_inline(
                        _download(child.get("media_url") or child["thumbnail_url"]),
                        "image/jpeg"))
            if not parts:
                raise AnalyzeError("Carousel has no retrievable slides.", reason="no_media")
        elif media_type == "VIDEO":
            if meta.get("media_url"):
                mode = "video"
                blob = _download(meta["media_url"])
                duration = mp4_duration_s(blob)
                parts = [_inline(blob, "video/mp4")]
            elif meta.get("thumbnail_url"):
                mode = "cover_only"
                notes.append("Instagram withheld the video file (typical for "
                             "copyrighted audio) — analyzed the cover image and "
                             "caption only.")
                parts = [{"text": "COVER FRAME (the video itself was not "
                                  "retrievable — analyze what's visible):"},
                         _inline(_download(meta["thumbnail_url"]), "image/jpeg")]
            else:
                raise AnalyzeError("Instagram returned neither media nor a cover "
                                   "for this video.", reason="no_media")
        else:  # IMAGE (single static)
            if not meta.get("media_url"):
                raise AnalyzeError("Instagram returned no image URL.", reason="no_media")
            mode = "image"
            parts = [_inline(_download(meta["media_url"]), "image/jpeg")]
    elif platform == "facebook":
        parts, mode, fb_duration, fb_notes = _facebook_media_parts(target)
        duration = fb_duration
        # Facebook returns "carousel" from ONE branch only — the multi-photo
        # album, which inlines image/jpeg tiles and nothing else — so an FB
        # carousel is photos by construction.
        if mode == "carousel":
            carousel_has_video = False
        notes.extend(fb_notes)
    else:
        raise AnalyzeError(
            f"No direct media path for {platform or 'this platform'}.",
            reason="no_path")

    retrieval = {
        "mode": mode, "via": via, "duration_s": duration,
        "carousel_has_video": carousel_has_video,
        "analyzed_post_id": target["post_id"], "analyzed_permalink": target.get("permalink"),
        "already_on": already, "notes": notes,
    }
    return parts, retrieval


# --------------------------------------------------------------------------- #
# The call — schema-enforced, evidence-gated, duration-routed
# --------------------------------------------------------------------------- #
RESPONSE_SCHEMA = {
    "type": "OBJECT",
    "required": ["hook", "why_it_works", "transcript", "reformats"],
    "properties": {
        "hook": {"type": "STRING"},
        "why_it_works": {"type": "ARRAY", "items": {"type": "STRING"}},
        "transcript": {"type": "ARRAY", "items": {
            "type": "OBJECT", "required": ["speaker", "line", "t"],
            "properties": {"speaker": {"type": "STRING"},
                           "line": {"type": "STRING"},
                           "t": {"type": "STRING"}}}},
        "reformats": {"type": "ARRAY", "items": {
            "type": "OBJECT", "required": ["platform", "rationale", "edl"],
            "properties": {
                "platform": {"type": "STRING"},
                "rationale": {"type": "STRING"},
                "edl": {"type": "ARRAY", "items": {
                    "type": "OBJECT", "required": ["in", "out", "note"],
                    "properties": {"in": {"type": "STRING"},
                                   "out": {"type": "STRING"},
                                   "note": {"type": "STRING"}}}}}}},
    },
}


def mode_for(retrieval: dict) -> str:
    """Duration routing: 'edl' (recuttable video), 'repost' (too short to
    recut), 'static' (no motion at all). YouTube durations are unknown
    pre-call, so they stay 'edl' — the prompt carries the under-20s honesty
    clause for that case."""
    mode = retrieval.get("mode")
    if mode in ("image", "cover_only"):
        return "static"
    duration = retrieval.get("duration_s")
    if duration is not None and duration < SHORT_VIDEO_S:
        return "repost"
    return "edl"


_REFORMAT_RULES = {
    "edl": ("Each reformat MUST include an edl: concrete in/out timestamps from "
            "THIS video with an editing note per segment, executable without "
            "watching the original. If the video turns out to be under ~20 "
            "seconds, set \"edl\": [] and put honest repost-with-tweaks advice "
            "(overlay text, cover choice, caption angle) in rationale instead."),
    "repost": ("This media is too short to recut (under ~20 seconds) — set "
               "\"edl\": [] on every reformat and make rationale honest "
               "repost-with-tweaks guidance (overlay text, cover choice, caption "
               "angle). Do NOT invent an edit that doesn't exist. Rule 1 still "
               "binds: quote the spoken line or on-screen text you are working "
               "from, verbatim, inside the rationale."),
    "static": ("This is a static creative — set \"edl\": [] on every reformat "
               "and describe the translation concretely in rationale (layout, "
               "text treatment, target format). Rule 1 still binds: quote the "
               "creative's on-screen text verbatim inside the rationale — it is "
               "the only evidence a still image gives you."),
}


def build_prompt(post: dict, retrieval: dict, context_line: Optional[str]) -> str:
    already = retrieval.get("already_on") or []
    via = retrieval.get("via")
    lines = [
        "You are a short-form content strategist analyzing a top-performing "
        "post for FounderHQ's team.",
        "",
        "CONTEXT (from our attribution system):",
        f"- Platform/format: {post.get('platform')} {post.get('post_format') or ''}".rstrip(),
        f"- Published: {(post.get('published_at') or '')[:10]}",
    ]
    if context_line:
        lines.append(f"- Performance: {context_line}")
    caption = (post.get("caption") or "").strip()
    if caption:
        lines.append(f"- Caption (typed, not on-screen): {caption!r}")
    lines.append("- Already republished on: " + (", ".join(already) or "nothing recorded"))
    if via:
        lines.append(f"- NOTE: the analyzed post ran on {post.get('platform')}; you are "
                     f"watching its {via} version of the same creative.")
    for note in retrieval.get("notes") or []:
        lines.append(f"- NOTE: {note}")
    lines += [
        "",
        "The attached media is the ACTUAL published creative.",
        "",
        "RULES:",
        "1. EVIDENCE OR SILENCE: every why_it_works item AND every reformat's "
        "rationale must cite something observable in THIS creative — a verbatim "
        "on-screen text quote, a quoted spoken line, or a timestamp. Each "
        "reformat's rationale specifically MUST contain a verbatim quotation, "
        "in quotation marks, copied EXACTLY as it appears in this creative's "
        "on-screen text or speech — a timestamp alone will NOT do, because a "
        "quotation is the only anchor that can be checked. If a claim cannot be "
        "grounded in the pixels or audio, OMIT it entirely. Generic creator advice "
        "(\"strong hook\", \"relatable content\", \"add trending audio\", "
        "\"will resonate with a younger audience\", \"ideal for a professional "
        "audience\") is forbidden. A rationale you cannot anchor to this "
        "specific creative must be left out rather than padded with playbook "
        "advice: an ungrounded rationale is DISCARDED before anyone sees it, so "
        "returning one loses the reformat entirely.",
        "2. transcript: speaker-attributed lines with timestamps (t like "
        "\"0:42\"). Name the main speaker \"Founder\" when he is recognizably "
        "speaking; label others by role (\"Caller\", \"Interviewer\"). Empty "
        "array for image-only media.",
        "3. reformats: exactly 2, for platforms NOT in the already-republished "
        "list (choose from: YouTube Shorts, LinkedIn, Facebook, TikTok, "
        "Instagram). " + _REFORMAT_RULES[mode_for(retrieval)],
        "4. hook: what grabs attention in the first moments — quote the text "
        "or speech exactly as rendered.",
    ]
    return "\n".join(lines)


def _sa_credentials_path() -> Optional[Path]:
    """The service-account JSON: GOOGLE_APPLICATION_CREDENTIALS, then the
    repo's own GOOGLE_DRIVE_CREDENTIALS_PATH (the SAME file authenticates
    Drive and Vertex), then the conventional repo-root filename. Relative
    values resolve against the repo root, not the process CWD."""
    root = Path(__file__).resolve().parent.parent
    for raw in (os.environ.get("GOOGLE_APPLICATION_CREDENTIALS"),
                os.environ.get("GOOGLE_DRIVE_CREDENTIALS_PATH"),
                "drive-credentials.json"):
        if not raw:
            continue
        p = Path(raw)
        if p.is_file():
            return p
        if not p.is_absolute() and (root / p).is_file():
            return root / p
    return None


def _sa_token() -> Optional[str]:
    """Vertex auth via the same service-account file the matcher uses — inline
    (no matcher import; web stays light). None when unconfigured."""
    path = _sa_credentials_path()
    if path is None:
        return None
    try:
        from google.oauth2 import service_account  # noqa: PLC0415
        from google.auth.transport.requests import Request  # noqa: PLC0415

        creds = service_account.Credentials.from_service_account_file(
            str(path), scopes=["https://www.googleapis.com/auth/cloud-platform"])
        creds.refresh(Request())
        return creds.token
    except Exception:  # noqa: BLE001 — unconfigured host => named error upstream
        return None


def _sleep(seconds: float) -> None:
    """Patchable seam — the retry test asserts the backoff without waiting it."""
    time.sleep(seconds)


def _vertex_post(payload: dict, token: str):
    """One POST to :generateContent. Returns the raw response object so the
    caller owns status handling (and the retry decision)."""
    import requests  # noqa: PLC0415

    return requests.post(MODEL_URL, json=payload, timeout=VERTEX_TIMEOUT_S,
                         headers={"Authorization": f"Bearer {token}"})


def _call_vertex(parts: List[dict]) -> dict:
    """POST :generateContent; returns the raw response body. thinkingBudget=0 —
    with thinking on, small output budgets return empty text (measured).

    Retry policy: exactly ONE retry, and only on HTTP 429. A 429 is a transient
    rate-limit collision that a short pause clears; every other status (a 4xx
    malformed request, a 5xx model fault) is retry-proof, so retrying it would
    just burn a second call and delay an honest failure. If the retry 429s too,
    the job fails as it always did — the error names the retry so nobody reads
    the failure as a first-try fluke."""
    token = _sa_token()
    if token is None:
        raise AnalyzeError("Vertex AI isn't configured on this deployment "
                           "(no service-account credentials).", reason="no_vertex")
    payload = {
        "contents": [{"role": "user", "parts": parts}],
        "generationConfig": {
            "temperature": 0.3, "maxOutputTokens": 8192,
            "responseMimeType": "application/json",
            "responseSchema": RESPONSE_SCHEMA,
            "thinkingConfig": {"thinkingBudget": 0},
        },
    }
    resp = _vertex_post(payload, token)
    retried = False
    if resp.status_code == 429:
        _sleep(VERTEX_RETRY_BACKOFF_S)
        resp = _vertex_post(payload, token)
        retried = True
    if resp.status_code != 200:
        again = " after one retry" if retried else ""
        raise AnalyzeError(f"Gemini call failed (HTTP {resp.status_code}{again}): "
                           f"{resp.text[:200]}", reason="vertex_error")
    return resp.json()


def validate_analysis(obj: Any) -> dict:
    """Defensive shape check on top of Vertex's responseSchema enforcement —
    a malformed reply becomes a named failure, never a half-rendered panel."""
    if not isinstance(obj, dict):
        raise AnalyzeError("Analysis is not a JSON object.", reason="bad_schema")
    for key in ("hook", "why_it_works", "transcript", "reformats"):
        if key not in obj:
            raise AnalyzeError(f"Analysis is missing '{key}'.", reason="bad_schema")
    if not isinstance(obj["hook"], str):
        raise AnalyzeError("'hook' must be a string.", reason="bad_schema")
    if (not isinstance(obj["why_it_works"], list)
            or not all(isinstance(x, str) for x in obj["why_it_works"])):
        raise AnalyzeError("'why_it_works' must be a list of strings.", reason="bad_schema")
    if not isinstance(obj["transcript"], list):
        raise AnalyzeError("'transcript' must be a list.", reason="bad_schema")
    for item in obj["transcript"]:
        if not isinstance(item, dict) or not all(
                isinstance(item.get(k), str) for k in ("speaker", "line", "t")):
            raise AnalyzeError("transcript items need speaker/line/t strings.",
                               reason="bad_schema")
    if not isinstance(obj["reformats"], list):
        raise AnalyzeError("'reformats' must be a list.", reason="bad_schema")
    for ref in obj["reformats"]:
        if not isinstance(ref, dict) or not all(
                isinstance(ref.get(k), str) for k in ("platform", "rationale")):
            raise AnalyzeError("reformat items need platform/rationale strings.",
                               reason="bad_schema")
        if not isinstance(ref.get("edl"), list):
            raise AnalyzeError("reformat items need an edl list.", reason="bad_schema")
        for seg in ref["edl"]:
            if not isinstance(seg, dict) or not all(
                    isinstance(seg.get(k), str) for k in ("in", "out", "note")):
                raise AnalyzeError("edl segments need in/out/note strings.",
                                   reason="bad_schema")
    return obj


def _parse_vertex(body: dict) -> Tuple[dict, dict]:
    """(validated analysis, usage record with cost)."""
    text = "".join(p.get("text", "") for p in
                   (body.get("candidates") or [{}])[0]
                   .get("content", {}).get("parts", []))
    if not text.strip():
        raise AnalyzeError("Gemini returned no text.", reason="vertex_error")
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError as exc:
        raise AnalyzeError(f"Gemini returned unparseable JSON: {exc}",
                           reason="bad_schema")
    usage = body.get("usageMetadata") or {}
    tokens_in = usage.get("promptTokenCount", 0)
    tokens_out = usage.get("candidatesTokenCount", 0)
    return validate_analysis(parsed), {
        "prompt_tokens": tokens_in, "output_tokens": tokens_out,
        "cost_usd": round(tokens_in * IN_RATE + tokens_out * OUT_RATE, 5),
    }


# --------------------------------------------------------------------------- #
# The job — synchronous core + single-flight-per-post async wrapper
# --------------------------------------------------------------------------- #
def run_analysis(post_id: str, db_conn: Callable, post_key_fn: Callable,
                 context_line: Optional[str] = None,
                 triggered_by: str = "unknown") -> dict:
    """The synchronous job: load → retrieve → call → validate → cache."""
    with db_conn() as conn:
        post = _post_row(conn, post_id)
        if not post:
            raise AnalyzeError("Post not found.", reason="not_found")
        parts, retrieval = retrieve(post, conn, post_key_fn)
    prompt = build_prompt(post, retrieval, context_line)
    body = _call_vertex([{"text": prompt}] + parts)
    analysis, usage = _parse_vertex(body)
    payload = {
        "state": "done",
        "post_id": post_id,
        "analyzed_at": _iso(),
        "analyzed_by": triggered_by,
        "model": MODEL,
        "mode": mode_for(retrieval),
        "retrieval": retrieval,
        "context_line": context_line,
        "analysis": analysis,
        **usage,
    }
    _write_cache(post_id, payload)
    return payload


def _run_thread(post_id: str, db_conn: Callable, post_key_fn: Callable,
                context_line: Optional[str], triggered_by: str) -> None:
    try:
        run_analysis(post_id, db_conn, post_key_fn, context_line, triggered_by)
        with _lock:
            _failures.pop(post_id, None)
    except AnalyzeError as exc:
        with _lock:
            _failures[post_id] = {"state": "failed", "post_id": post_id,
                                  "error": str(exc), "reason": exc.reason,
                                  "failed_at": _iso()}
    except Exception as exc:  # noqa: BLE001 — the panel reports, the app never dies
        print(f"[analyze] {post_id}: {exc!r}", file=sys.stderr)
        with _lock:
            _failures[post_id] = {"state": "failed", "post_id": post_id,
                                  "error": f"{type(exc).__name__}: {exc}",
                                  "reason": "error", "failed_at": _iso()}
    finally:
        with _lock:
            _jobs.pop(post_id, None)


def _assert_post_exists(post_id: str, db_conn: Callable) -> None:
    """Resolve the post BEFORE any job is spawned, so an unresolvable post_id is
    a synchronous rejection (the 400 POST /api/analyze documents) instead of an
    async job that starts, immediately fails, and leaves the caller polling for
    a `not_found` it could have been told outright. run_analysis keeps its own
    identical check: the row can still vanish between here and the thread."""
    with db_conn() as conn:
        if _post_row(conn, post_id) is None:
            raise AnalyzeError("Post not found.", reason="not_found")


def request_analysis(post_id: str, db_conn: Callable, post_key_fn: Callable,
                     context_line: Optional[str] = None, force: bool = False,
                     triggered_by: str = "unknown") -> dict:
    """The button's path: cached result unless force; single-flight per post
    (a concurrent click joins the running job). Raises AnalyzeError (→ 400) for
    a post_id that doesn't resolve — nothing is spawned for a post we can't load."""

    def already_answered() -> Optional[dict]:
        """A running job to join, or (unless forced) a finished cache. Under _lock."""
        if post_id in _jobs:
            return {**_jobs[post_id], "joined": True}
        if not force:
            cached = read_cache(post_id)
            if cached:
                return cached
        return None

    with _lock:
        settled = already_answered()
    if settled is not None:
        return settled
    # Outside the lock: this touches the DB, and _lock guards in-memory job state
    # for every post, not just this one.
    _assert_post_exists(post_id, db_conn)
    with _lock:
        settled = already_answered()   # a concurrent click may have won the race
        if settled is not None:
            return settled
        _failures.pop(post_id, None)
        job = {"state": "running", "post_id": post_id,
               "started_at": _iso(), "started_by": triggered_by}
        _jobs[post_id] = job
        snapshot = dict(job)
    threading.Thread(target=_run_thread,
                     args=(post_id, db_conn, post_key_fn, context_line, triggered_by),
                     daemon=True, name=f"analyze-{post_id[-12:]}").start()
    return snapshot


def job_status(post_id: str) -> dict:
    with _lock:
        job = _jobs.get(post_id)
        failure = _failures.get(post_id)
    if job:
        out = dict(job)
        started = datetime.fromisoformat(out["started_at"]).timestamp()
        out["elapsed_s"] = round(_now() - started)
        return out
    cached = read_cache(post_id)
    if cached:
        return cached
    if failure:
        return dict(failure)
    return {"state": "none", "post_id": post_id}


# --------------------------------------------------------------------------- #
# Capabilities — what THIS deployment can actually retrieve (booleans only)
# --------------------------------------------------------------------------- #
def capabilities() -> dict:
    """What the analyze pipeline can retrieve here — booleans, never the secret
    values themselves. The reformat panel reads this to set honest per-deployment
    expectations BEFORE a doomed click, not only on the failure after one.

      * vertex    — the model is reachable (service-account credentials present).
      * youtube   — YouTube winners reformat wherever Vertex is configured (no
                    media download; Gemini ingests the watch URL).
      * instagram — IG winners additionally need the Meta system-user token.
      * facebook  — FB winners need the same token; a per-page token is minted
                    from it at retrieve-time, so this flag is token-gated exactly
                    like instagram. The page-role requirement (the token must
                    actually administer the post's Page) can't be cheaply checked
                    here, so it's verified on the click and fails with a named
                    page_token_unavailable error rather than a crash."""
    vertex = _sa_credentials_path() is not None
    meta_token = bool(os.environ.get("META_SYSTEM_USER_TOKEN"))
    return {
        "vertex": vertex,
        "youtube": vertex,
        "instagram": vertex and meta_token,
        "facebook": vertex and meta_token,
    }


# --------------------------------------------------------------------------- #
# Endpoints
# --------------------------------------------------------------------------- #
class AnalyzeInputs(BaseModel):
    post_id: str
    context: Optional[str] = None
    force: bool = False


def attach(app: FastAPI, db_conn: Callable, post_key: Callable) -> None:
    """Wire GET /api/analysis + POST /api/analyze (the same injection pattern
    as review). Member-tier like everything user-facing; writes
    nothing to ClickUp, so WRITE_ENABLED deliberately does not gate it."""

    @app.get("/api/analysis")
    def analysis_status(post_id: str = Query(...)) -> dict:
        return job_status(post_id)

    @app.post("/api/analyze")
    def analyze(inputs: AnalyzeInputs, request: Request = None) -> dict:
        user = getattr(getattr(request, "state", None), "user", None) or {}
        who = user.get("email") if isinstance(user, dict) else None
        context = (inputs.context or "").strip()[:300] or None
        try:
            return request_analysis(inputs.post_id, db_conn, post_key,
                                    context_line=context, force=inputs.force,
                                    triggered_by=who or "anonymous")
        except AnalyzeError as exc:  # synchronous failures (bad post id)
            raise HTTPException(status_code=400, detail=str(exc))

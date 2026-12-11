"""Tier the corpus evidence for one trend — the audit-gated claim layer.

Evidence STRUCTURE decides the tier, never a BM25 score (scores aren't comparable across
queries — a sibling-sense "Big Brother" out-scored a real World Cup hit):

  Tier A  "there's a whole piece on this": an anchor matches a video TITLE and that SAME
          video has >=1 corroborating passage for the anchor (sense guard satisfied).
  Tier B  "he's talked about this": >=3 DISTINCT videos with anchor passage hits that pass
          the co-term sense guard.
  abstain the default, first-class outcome. abstain_reason says which wall it hit
          (no_anchor / no_evidence / too_few_videos / sense_guard_failed).

Honesty baked in:
  - captions carry NO speaker attribution -> every claim says "on Founder's channel", never
    "Founder said".
  - two evidence types kept distinct: channel_material (transcript) vs published_packaging
    (our content hooks, the actionable half with ticket lineage).
  - coverage_through (the index's coverage line, read from index_meta.json) on every
    result; archival evidence — uploaded more than the rolling window (365 days)
    before that line — is labelled, never hidden. Both come from the index instance
    being queried, so a receipt can only ever claim coverage that index actually has.
  - alias-derived hits (Black Ops -> Call of Duty) are tagged as such.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Sequence

from matcher.trend_corpus.anchors import (
    Anchor, AliasTable, extract_anchors, guard_terms, load_alias_table,
    segment_unanchored,
)
from matcher.trend_corpus import index_store
from matcher.trend_corpus.corpus_index import (
    CorpusIndex, HookHit, PassageHit, coverage_through, hook_hits,
)
from matcher.trend_corpus.tokens import contains_any, tokenize

_K_EVIDENCE = 8       # channel_material items surfaced per match (one excerpt per video)
_K_PACKAGING = 8      # published_packaging items surfaced per match
_EXCERPT_CHARS = 220


@dataclass
class MatchResult:
    trend_name: str
    tier: str                                  # 'A' | 'B' | 'abstain'
    claim: Optional[str] = None
    abstain_reason: Optional[str] = None
    anchors: List[dict] = field(default_factory=list)
    channel_material: List[dict] = field(default_factory=list)     # transcript evidence
    published_packaging: List[dict] = field(default_factory=list)  # our content hooks
    sense_guard: Optional[dict] = None
    archival_only: bool = False
    coverage_through: str = field(default_factory=coverage_through)

    def evidence_bundle(self) -> dict:
        """The JSON bundle stored in trend_corpus_matches.evidence."""
        return {
            "channel_material": self.channel_material,
            "published_packaging": self.published_packaging,
            "sense_guard": self.sense_guard,
            "archival_only": self.archival_only,
            "coverage_through": self.coverage_through,
        }


def _year(upload_date: Optional[str]) -> str:
    return (upload_date or "")[:4]


def _is_archival(upload_date: Optional[str], archival_cutoff: str) -> bool:
    """Archival == uploaded more than the rolling window (365 days) before the
    queried index's coverage_through. DECIDED 2026-07-17, replacing the
    calendar-year step rule and its Jan-1 cliff; the cutoff is single-sourced in
    index_store.archival_cutoff, shared with the archive lane. The label FREEZES
    at match time (receipts say what the index knew when the claim was made).

    archival_cutoff is passed in, never read from the module-level default: it
    must come from the SAME index the evidence came from, or a receipt labels
    evidence against a coverage line that index never had.

    Undated material stays NOT-archival (parity with the old rule): an unknown
    date can't honestly claim either label, and flipping the default would
    relabel history for no evidentiary gain. Day-00 sentinels compare at month
    grain, which the compact form already sorts correctly.
    """
    ud = index_store.normalize_upload_date(upload_date)
    return bool(ud) and ud < archival_cutoff


def _cutoff_iso(archival_cutoff: str) -> str:
    """Compact cutoff -> ISO for claim text: '20250717' -> '2025-07-17'."""
    c = archival_cutoff
    return f"{c[:4]}-{c[4:6]}-{c[6:]}" if len(c) == 8 else c


def _excerpt(text: str, anchor_tokens: Optional[Sequence[str]] = None) -> str:
    """Excerpt WINDOWED ON THE ANCHOR when it sits past the head — the receipt must show
    the phrase the match rests on, or the human auditor can't verify it by eye (round-1
    audit: 38/138 evidence excerpts were head-truncated with the anchor cut off, worst on
    march-madness 7/8). Falls back to the head when the anchor isn't regex-locatable in
    the raw text (e.g. a contraction that normalize collapsed)."""
    t = " ".join((text or "").split())
    if len(t) <= _EXCERPT_CHARS:
        return t
    if anchor_tokens:
        pat = r"\b" + r"\W+".join(re.escape(tok) for tok in anchor_tokens) + r"\b"
        m = re.search(pat, t, re.IGNORECASE)
        if m:
            mid = (m.start() + m.end()) // 2
            lo = max(0, mid - _EXCERPT_CHARS // 2)
            hi = min(len(t), lo + _EXCERPT_CHARS)
            lo = max(0, hi - _EXCERPT_CHARS)
            core = t[lo:hi].strip()
            return ("…" if lo > 0 else "") + core + ("…" if hi < len(t) else "")
    return t[:_EXCERPT_CHARS].rstrip() + "…"


def _guard_ok(p: PassageHit, guard_terms_list) -> bool:
    """A guarded anchor's passage counts only if a sense-confirming co-term is in the
    passage OR its video title. Unguarded anchors always pass."""
    if not guard_terms_list:
        return True
    return (contains_any(tokenize(p.text), guard_terms_list)
            or contains_any(tokenize(p.title), guard_terms_list))


def _channel_item(vid: str, title: str, upload_date: str, excerpt: str, t: int,
                  anchor: Anchor, kind: str, archival_cutoff: str) -> dict:
    return {
        "kind": kind,                     # 'title' (Tier A) | 'passage' (Tier B corroboration)
        "vid": vid,
        "title": title,
        "upload_date": upload_date,
        "year": _year(upload_date),
        "archival": _is_archival(upload_date, archival_cutoff),
        "watch_url": f"https://www.youtube.com/watch?v={vid}" + (f"&t={int(t)}s" if t else ""),
        "excerpt": excerpt,
        "anchor": anchor.phrase,
        "alias_of": anchor.alias_of,
    }


def _packaging_item(h: HookHit, anchor: Anchor) -> dict:
    return {
        "content_id": h.content_id,
        "hook": h.hook,
        "platform": h.platform,
        "clickup_task_id": h.clickup_task_id,
        "clickup_url": h.clickup_url,
        "source_drive_url": h.source_drive_url,
        "date": h.went_live_at or h.date_done,
        "has_ticket": h.has_ticket,
        "anchor": anchor.phrase,
        "alias_of": anchor.alias_of,
    }


def match_trend(trend_name: str, index: CorpusIndex,
                hooks: Optional[Sequence] = None,
                table: Optional[AliasTable] = None) -> MatchResult:
    """Anchor `trend_name` to Founder's corpus and return a tiered, evidence-bearing result.
    `index` must be ensure()'d; `hooks` is the preloaded content-hook list (may be None/empty
    when the content table is unavailable — packaging evidence just stays empty)."""
    if table is None:
        table = load_alias_table()
    anchors = extract_anchors(trend_name, table)
    if not anchors:
        # corpus-validated segmentation (fn-round2 2026-07-21): a lowercase hashtag
        # concatenation ("#jayz") yields no cased runs; try splitting its tokens,
        # accepting only phrases the corpus already attests in >= 3 distinct videos.
        # Evidence gates below are untouched — segmented anchors ride the same rails.
        anchors = segment_unanchored(
            trend_name,
            lambda toks: len({p.vid for p in index.passage_hits(toks)}))

    # Stamp from the index we are ABOUT TO QUERY, not the module default — the two
    # coincide in production but a custom index_dir would otherwise stamp a coverage
    # line this index never had.
    cutoff = index.archival_cutoff
    res = MatchResult(trend_name=trend_name, tier="abstain",
                      coverage_through=index.coverage_through)
    res.anchors = [{"phrase": a.phrase, "origin": a.origin, "alias_of": a.alias_of}
                   for a in anchors]
    if not anchors:
        res.abstain_reason = "no_anchor"
        return res

    # cache passage hits per anchor once + each anchor's raw vs guard-passing video sets.
    # Tracking PER ANCHOR (not one global guarded anchor) is what lets the sense_guard record
    # reflect the anchor the claim actually rests on, and lets sense_guard_failed fire only
    # when a GUARDED anchor is itself the thing that fell short.
    passages_by_anchor: Dict[str, List[PassageHit]] = {}
    guard_by_anchor: Dict[str, object] = {}
    raw_by_anchor: Dict[str, set] = {}
    qual_by_anchor: Dict[str, set] = {}
    for a in anchors:
        hits = index.passage_hits(a.tokens)
        g = guard_terms(a.phrase, table)
        passages_by_anchor[a.phrase] = hits
        guard_by_anchor[a.phrase] = g
        raw_by_anchor[a.phrase] = {p.vid for p in hits}
        qual_by_anchor[a.phrase] = {p.vid for p in hits if _guard_ok(p, g)}

    def _guard_rec(phrase: str, satisfied: bool) -> Optional[dict]:
        """A sense_guard record for a SPECIFIC anchor, or None if that anchor is unguarded."""
        g = guard_by_anchor.get(phrase)
        if not g:
            return None
        return {"anchor": phrase, "require_any": [" ".join(t) for t in g], "satisfied": satisfied}

    # published packaging (supplementary, computed regardless of tier) ------------
    seen_content = set()
    packaging: List[dict] = []
    for a in anchors:
        for h in hook_hits(hooks or [], a.tokens):
            if h.content_id in seen_content:
                continue
            seen_content.add(h.content_id)
            packaging.append(_packaging_item(h, a))
    res.published_packaging = packaging[:_K_PACKAGING]

    # -- Tier A: title match + corroborating passage in the same video ----------- #
    a_items: List[dict] = []
    seen_vid = set()
    for a in anchors:                                   # longest-first (most specific)
        guard = guard_by_anchor[a.phrase]
        corrob = {}
        for p in passages_by_anchor[a.phrase]:
            if _guard_ok(p, guard):
                corrob.setdefault(p.vid, p)             # first qualifying passage per video
        for v in index.title_hits(a.tokens):
            if v.vid in seen_vid or v.vid not in corrob:
                continue
            seen_vid.add(v.vid)
            p = corrob[v.vid]
            a_items.append(_channel_item(v.vid, v.title, v.upload_date,
                                         _excerpt(p.text, a.tokens), p.t, a, kind="title",
                                         archival_cutoff=cutoff))
    if a_items:
        res.tier = "A"
        res.channel_material = a_items[:_K_EVIDENCE]
        res.archival_only = all(i["archival"] for i in res.channel_material)
        # the WINNING anchor (the one the claim is about) — satisfied by construction
        # (a_items only include title videos with a guard-passing corroborating passage).
        res.sense_guard = _guard_rec(res.channel_material[0]["anchor"], True)
        res.claim = _claim_a(res.channel_material, anchors, cutoff)
        return res

    # -- Tier B: >=3 distinct videos with guard-passing passage hits ------------- #
    qual_first: Dict[str, tuple] = {}   # vid -> (passage, anchor) first qualifying
    for a in anchors:
        guard = guard_by_anchor[a.phrase]
        for p in passages_by_anchor[a.phrase]:
            if _guard_ok(p, guard):
                qual_first.setdefault(p.vid, (p, a))
    qual_vids = list(qual_first.keys())

    if len(qual_vids) >= 3:
        res.tier = "B"
        items = []
        for vid in qual_vids:
            p, a = qual_first[vid]
            items.append(_channel_item(vid, p.title, p.upload_date,
                                       _excerpt(p.text, a.tokens), p.t, a, kind="passage",
                                       archival_cutoff=cutoff))
        # Most-recent first so producers see live-ish material before deep archive.
        # Belt-and-braces: index_store.build_fts already normalizes every date on the way
        # into the DB these hits come from, so a raw '2026-03-' cannot reach here today.
        # Sorting through the normalizer anyway keeps this correct for any caller that
        # hands us un-normalized dates, and costs nothing. The bug this guards against
        # ('-' 0x2D < '0' 0x30 ranked a March video below a January one of the same year)
        # is pinned at its real source in tests/matcher/test_index_store.py.
        items.sort(key=lambda i: index_store.date_sort_key(i["upload_date"]), reverse=True)
        res.channel_material = items[:_K_EVIDENCE]
        res.archival_only = all(_is_archival(i["upload_date"], cutoff) for i in items)
        dom = _dominant(qual_first, anchors)         # the anchor the claim is phrased on
        res.sense_guard = _guard_rec(dom.phrase, True)
        res.claim = _claim_b(len(qual_vids), qual_first, anchors, res.archival_only,
                             cutoff)
        return res

    # -- abstain (the default) --------------------------------------------------- #
    # sense_guard_failed only when a GUARDED anchor is ITSELF what fell short: it cleared the
    # >=3-video bar on raw hits but the co-term guard cut it below 3 (Big Brother: 23 raw, 0
    # reality-TV). A >=3 count coming from a DIFFERENT unguarded anchor is just too_few_videos.
    failed = next((a for a in anchors
                   if guard_by_anchor[a.phrase]
                   and len(raw_by_anchor[a.phrase]) >= 3
                   and len(qual_by_anchor[a.phrase]) < 3), None)
    if failed is not None:
        res.abstain_reason = "sense_guard_failed"
        res.sense_guard = _guard_rec(failed.phrase, False)
    elif any(raw_by_anchor[a.phrase] for a in anchors):
        res.abstain_reason = "too_few_videos"       # some hits, but < 3 distinct videos, no title
    else:
        res.abstain_reason = "no_evidence"
    return res


def _dominant(qual_first: Dict[str, tuple], anchors) -> Anchor:
    """The anchor accounting for the most qualifying videos — used to phrase the claim."""
    counts: Dict[str, int] = {}
    for _p, a in qual_first.values():
        counts[a.phrase] = counts.get(a.phrase, 0) + 1
    best = max(counts, key=counts.get) if counts else anchors[0].phrase
    return next(a for a in anchors if a.phrase == best)


def _alias_note(a: Anchor) -> str:
    return f' (matched via the trend\'s "{a.alias_of}")' if a.alias_of else ""


def _claim_a(items: List[dict], anchors, archival_cutoff: str) -> str:
    top = items[0]
    a = next((x for x in anchors if x.phrase == top["anchor"]), anchors[0])
    # The boundary date is interpolated, never literal: _is_archival derives it from
    # coverage_through minus the rolling window, so a hardcoded date would go stale on
    # the first refresh — a claim the label contradicts.
    tail = (f" [archival — all pre-{_cutoff_iso(archival_cutoff)}]"
            if all(i["archival"] for i in items) else "")
    return (f'On Founder\'s channel there\'s a dedicated video on "{top["anchor"]}"'
            f'{_alias_note(a)} — "{top["title"]}" ({top["year"]}).{tail}')


def _claim_b(n_videos: int, qual_first: Dict[str, tuple], anchors, archival_only: bool,
             archival_cutoff: str) -> str:
    a = _dominant(qual_first, anchors)
    tail = f" [archival — all pre-{_cutoff_iso(archival_cutoff)}]" if archival_only else ""
    return (f'On Founder\'s channel, "{a.phrase}"{_alias_note(a)} comes up across '
            f'{n_videos} videos.{tail}')

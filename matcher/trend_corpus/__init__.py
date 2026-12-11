"""Lexical trend -> corpus matcher (v1): the anchoring layer between ingested
trend_report_items and Founder's own material (transcript "channel material" +
content "published packaging").

Design invariants (from the recon):
  - Multi-word phrase anchors only; single tokens are disqualified.
  - Evidence-STRUCTURE gating, never a global BM25/score threshold.
  - Abstention is the default and a first-class outcome.
  - Claims are worded "on Founder's channel" — captions carry no speaker attribution.
  - Every receipt surfaces coverage_through — the index's coverage line, single-sourced
    from data/title_index/index_meta.json and moved forward by a refresh
    (docs/INDEX-REFRESH.md) — and labels archival evidence (uploaded before that line's
    YEAR) as such. Both are read from the index instance being queried, so a receipt can
    only ever claim coverage that index actually has.
  - DOWNSTREAM-DARK until the precision audit clears (Tier A >= 0.9, Tier B >= 0.8).
"""

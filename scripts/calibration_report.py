#!/usr/bin/env python3
"""Calibration loop, read side: harvest the accumulated human-verdict corpus into
a dated, proposals-only report under docs/calibration/.

CONSTITUTION (absolute): this script PROPOSES recalibration; humans ship it.
It opens every database read-only, changes no gate, guard, threshold, or ranking
anywhere, and its single write surface is the markdown report file it emits.
Any proposal it prints ships — if approved — through the normal build discipline
as its own change.

Inputs (all optional except --db):
  --db            attribution.db copy to read (default: backups' newest hosted-*.db)
  --review-state  review_state.db copy (hosted dismissals live on the Railway
                  volume at $REVIEW_MEDIA_DIR/review_state.db, NOT in the data DB;
                  pull a copy first or the reject side reads as unavailable)
  --audit-dir     trend-corpus audit record (labels.json + gate_final.txt)
  --out           output directory (default docs/calibration)
  --as-of         report date, YYYY-MM-DD (default: today UTC) — also the
                  deterministic seed for the FN spot-check samples
  --fn-sample     total abstained items to sample per surface for the human
                  false-negative spot-check (default 12)

Run on demand:
  python scripts/calibration_report.py --db backups/hosted-2026-07-20-clean.db \
      --review-state var/review_state_hosted-2026-07-21.db
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import math
import os
import re
import sqlite3
import subprocess
import sys
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any, Optional

ROOT = Path(__file__).resolve().parent.parent

CONSTITUTION = (
    "**Constitution:** this report *proposes* recalibration; humans ship it. "
    "Generating it changed no gate, guard, threshold, or ranking anywhere. "
    "Each proposal below is input to an individual human decision; an approved "
    "proposal ships through the normal build discipline as its own change."
)

# Assumed gates the observations are compared against. Sources are cited so a
# reader can verify the assumption before approving anything built on it.
ASSUMED_GATES = [
    ("review queue", "phash", "Hamming <= 10 (tightened from 12 by the 2026-06-10 live pilot); confidence high", "matcher/phash.py"),
    ("review queue", "agreement", "L2 embedding top-1 == L3 unique hook hit; pilot precision 1.0 at coverage 0.556; confidence medium", "matcher/core.py"),
    ("review queue", "title_exact", "text score >= 0.93 and top-vs-runner-up margin >= 0.10; auto-confirm-eligible but queue policy is confirm-before-write", "matcher/text_match.py"),
    ("review queue", "title_strong", "text score >= 0.72 and margin >= 0.08; proposal tier", "matcher/text_match.py"),
    ("trend matcher", "Tier A", "audit precision gate >= 0.90", "docs/trend-corpus-audit-2026-07-14/gate_final.txt"),
    ("trend matcher", "Tier B", "audit precision gate >= 0.80", "docs/trend-corpus-audit-2026-07-14/gate_final.txt"),
]

# Trial-classification rounds: rule-level corrections, curated from git history +
# session records. There is NO per-item verdict store for trials (receipts are
# recomputed at deck build); this table is the recoverable record.
TRIAL_ROUNDS = [
    ("1", "2026-07-06/07", "b855d9e, 0563974, 2d3c85f",
     "Week convention Mon–Sun -> Sun–Sat (team standard); trial count = burst-day "
     "cadence surplus. Verified W27 = 29, digit-exact vs the team's manual count."),
    ("2", "2026-07-13/14", "9b86001, fdece3b, b0f43a7",
     "Ticketed-aware trial slots (ALL ticketed reels on a burst day); trials "
     "excluded from performer pools. Verified W28 = 44; W28 deck audit 177/177 "
     "digit-exact (session record)."),
    ("3", "2026-07-20", "5cfa590, 3c0c006",
     "Classification day boundaries ET (labels + on-deck receipts); scheduler "
     "covers account-basis sources; Views week-coverage sentinel."),
    ("4", "2026-07-21", "1ad0707",
     "Global ET week convention v2 — all movable consumers + sentinel twins. "
     "W26–W29 evidence sentinels GREEN; trial counts 40/27/45/35 (session record)."),
]

MIN_PRECISION_N = 20   # below this, precision cells print "—/n too small"
MIN_SHARE_N = 10       # below this, share cells print the raw fraction only
MIN_CLUSTER = 3        # a reject cluster below this size is listed, not proposed

STOPWORDS = frozenset(
    "the a an and or of to in on for with this that is are was be you your it its "
    "at as by from we our i my me not no do dont how what why when who".split())


# --------------------------------------------------------------------------- utils

def wilson(k: int, n: int, z: float = 1.96) -> tuple[float, float]:
    """Wilson score interval for k successes in n trials."""
    if n == 0:
        return (0.0, 1.0)
    p = k / n
    denom = 1 + z * z / n
    center = (p + z * z / (2 * n)) / denom
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / denom
    return (max(0.0, center - half), min(1.0, center + half))


def frac(k: int, n: int) -> str:
    """Every number carries its denominator."""
    if n == 0:
        return "0/0 (—)"
    return f"{k}/{n} ({k / n:.0%})"


def prec_cell(k: int, n: int) -> str:
    """Precision with Wilson CI, or the honest sparse marker. Never smoothed."""
    if n < MIN_PRECISION_N:
        return f"—/{n} too small" if n else "—/0"
    lo, hi = wilson(k, n)
    return f"{k}/{n} = {k / n:.2f} (CI {lo:.2f}–{hi:.2f})"


def det_sample(items: list[dict], n: int, seed: str, key: str) -> list[dict]:
    """Deterministic sample: rank by sha256(seed:id). Same as-of date -> same
    sample, so a spot-check round is reproducible and shareable."""
    ranked = sorted(items, key=lambda it: hashlib.sha256(
        f"{seed}:{it[key]}".encode()).hexdigest())
    return ranked[:n]


def stratified_fn_sample(items: list[dict], reason_key: str, id_key: str,
                         total: int, seed: str) -> list[dict]:
    """Proportional allocation over abstain reasons, min 1 per reason present."""
    by_reason: dict[str, list[dict]] = defaultdict(list)
    for it in items:
        by_reason[it.get(reason_key) or "(none)"].append(it)
    if not items:
        return []
    alloc: dict[str, int] = {}
    for reason in sorted(by_reason):
        alloc[reason] = max(1, round(total * len(by_reason[reason]) / len(items)))
    # trim overshoot from the largest strata (never below 1), then top up
    # undershoot into strata with headroom — ties broken by name so the
    # allocation is deterministic regardless of SQL row order. If distinct
    # reasons exceed `total`, the min-1 floor wins and the sample runs long.
    while sum(alloc.values()) > total and max(alloc.values()) > 1:
        biggest = max(sorted(alloc), key=lambda r: alloc[r])
        alloc[biggest] -= 1
    while sum(alloc.values()) < total:
        room = [r for r in sorted(alloc) if alloc[r] < len(by_reason[r])]
        if not room:
            break
        biggest = max(room, key=lambda r: len(by_reason[r]) - alloc[r])
        alloc[biggest] += 1
    out: list[dict] = []
    for reason, group in sorted(by_reason.items()):
        out.extend(det_sample(group, alloc[reason], seed, id_key))
    return out


def ro_connect(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def q(conn: sqlite3.Connection, sql: str, params: tuple = ()) -> list[sqlite3.Row]:
    return conn.execute(sql, params).fetchall()


def title_tokens(title: Optional[str]) -> frozenset:
    words = re.findall(r"[a-z0-9]{4,}", (title or "").lower())
    return frozenset(w for w in words if w not in STOPWORDS)


# ----------------------------------------------------------------- data loading

def load_dismissals(state_path: Optional[Path]) -> tuple[Optional[list[dict]], str]:
    """(rows, provenance line). rows=None means the file was unavailable —
    reported as a gap, never silently treated as zero dismissals."""
    if not state_path:
        return None, ("review_state.db not provided (--review-state). Hosted "
                      "dismissals live on the Railway volume at "
                      "$REVIEW_MEDIA_DIR/review_state.db — the reject side of the "
                      "queue is UNAVAILABLE in this run.")
    if not state_path.exists():
        return None, f"review_state copy {state_path} not found — reject side UNAVAILABLE."
    with ro_connect(state_path) as conn:
        rows = [dict(r) for r in q(conn, "SELECT * FROM dismissals")]
    mtime = dt.datetime.fromtimestamp(state_path.stat().st_mtime).strftime("%Y-%m-%d %H:%M")
    return rows, f"dismissals from {state_path} (copy dated {mtime}): {len(rows)} rows."


def load_fn_rounds(records_dir: Path) -> list[dict]:
    """Completed FN spot-check rounds (fn-round*/verdicts.json under the records
    dir, i.e. docs/calibration/ in the repo), oldest first. Each is the console's
    itemized export; absence is fine — the section reports what exists."""
    rounds = []
    for p in sorted(records_dir.glob("fn-round*/verdicts.json")):
        try:
            v = json.loads(p.read_text())
            v.setdefault("_meta", {})["_path"] = str(p.parent.name)
            rounds.append(v)
        except Exception:  # noqa: BLE001 — a malformed record is reported, not fatal
            rounds.append({"_meta": {"_path": str(p.parent.name), "error": "unreadable"}})
    return rounds


def load_audit(audit_dir: Optional[Path]) -> Optional[dict]:
    if not audit_dir or not (audit_dir / "labels.json").exists():
        return None
    labels = json.loads((audit_dir / "labels.json").read_text())
    gate_txt = ""
    gp = audit_dir / "gate_final.txt"
    if gp.exists():
        gate_txt = gp.read_text().strip()
    cards = []
    cp = audit_dir / "audit_cards.json"
    if cp.exists():
        cards = [c for c in json.loads(cp.read_text()) if isinstance(c, dict)]
    return {"labels": labels, "gate_text": gate_txt, "cards": cards, "dir": audit_dir}


def case_dismissed(head: sqlite3.Row, case_rows: list[sqlite3.Row],
                   dismissed_pairs: set[tuple[str, str]]) -> bool:
    """Mirror web/review.py semantics: a match case clears when its matched
    candidate is dismissed; an abstain clears when every shown proposal is."""
    oid = head["orphan_content_id"]
    if head["decision"] == "match":
        return (oid, head["matched_candidate_id"]) in dismissed_pairs
    return bool(case_rows) and all(
        (oid, r["candidate_media_id"]) in dismissed_pairs for r in case_rows)


# ----------------------------------------------------------------- sections

def section_inventory(conn, dismissals, audit, plays_counts, plays_since) -> list[str]:
    heads = q(conn, "SELECT decision, COUNT(*) n FROM match_proposals WHERE rank=0 GROUP BY 1")
    by_dec = {r["decision"]: r["n"] for r in heads}
    accepted = q(conn, "SELECT COUNT(*) n, MIN(accepted_at) lo, MAX(accepted_at) hi "
                       "FROM match_proposals WHERE rank=0 AND accepted_at IS NOT NULL")[0]
    gen = q(conn, "SELECT MIN(generated_at) lo, MAX(generated_at) hi FROM match_proposals")[0]
    trend = q(conn, "SELECT tier, COUNT(*) n FROM trend_corpus_matches GROUP BY 1")
    trend_by = {r["tier"]: r["n"] for r in trend}
    trend_win = q(conn, "SELECT MIN(report_date) lo, MAX(report_date) hi FROM trend_corpus_matches")[0]
    n_dis = len(dismissals) if dismissals is not None else None

    gold_n, gold_note = 0, ""
    if audit:
        claims_n = len(audit["labels"].get("claims", {}))
        cards_n = len(audit["cards"])
        abst_n = cards_n - claims_n if cards_n else 0
        gold_n = cards_n or claims_n
        spot = audit["labels"].get("_spotcheck_reported", {})
        gold_note = (f" ({claims_n} A/B claim labels + {abst_n} abstention cards, "
                     f"{spot.get('checked', '?')} spot-checked)")

    lines = [
        "## 1. Verdict-corpus inventory", "",
        "| dataset | rows | window | dense enough for per-band precision? |",
        "|---|---|---|---|",
        f"| Review-queue cases (match_proposals, rank 0) | {sum(by_dec.values())} cases: "
        f"{by_dec.get('match', 0)} machine-match, {by_dec.get('abstain', 0)} abstain | "
        f"generated {str(gen['lo'])[:10]} → {str(gen['hi'])[:10]} | structure yes — but see the one-sidedness finding |",
        f"| Human accepts (accepted_at stamps) | {accepted['n']} cases | "
        f"{str(accepted['lo'])[:10]} → {str(accepted['hi'])[:10]} | accept side only |",
        f"| Human dismissals (review_state.db) | {n_dis if n_dis is not None else 'UNAVAILABLE'} | "
        f"{'—' if not dismissals else dismissals[0]['dismissed_at'][:10] + ' → ' + dismissals[-1]['dismissed_at'][:10]} | "
        + ("**no — dismissal file not provided this run** |" if n_dis is None
           else f"**no — {n_dis} total rejects** |"),
        f"| Trend-matcher gold labels (audit 2026-07-14) | {gold_n} items{gold_note} "
        "| frozen 2026-07-14 | per-tier yes (small n); per-band no |",
        f"| Trend-matcher live verdicts | {sum(trend_by.values())} "
        f"(A {trend_by.get('A', 0)} / B {trend_by.get('B', 0)} / abstain {trend_by.get('abstain', 0)}) | "
        f"{trend_win['lo']} → {trend_win['hi']} | "
        f"{(dt.date.fromisoformat(trend_win['hi']) - dt.date.fromisoformat(trend_win['lo'])).days + 1}-day "
        "live window — drift not yet computable |",
        f"| Play feedback (plays.status) | {sum(plays_counts.values())} plays: "
        + ", ".join(f"{k} {v}" for k, v in sorted(plays_counts.items()))
        + f" | since {plays_since} | **no — {plays_counts.get('acted', 0)} acted / "
        f"{plays_counts.get('dismissed', 0)} dismissed** |",
        "| Trial-classification corrections | rule-level only (4 rounds; no per-item verdict store) | "
        "2026-07-06 → 2026-07-21 | not a calibration dataset — see §6 |",
        "",
    ]
    return lines


def section_queue(conn, dismissals, proposals, seed, fn_n, pending_note=None,
                  checked_ids=frozenset()):
    lines = ["## 2. Review queue — observed verdicts vs assumed gates", ""]
    dismissed_pairs = {(d["orphan_content_id"], d["candidate_media_id"])
                       for d in (dismissals or [])}

    heads = q(conn, "SELECT * FROM match_proposals WHERE rank=0")
    all_rows = q(conn, "SELECT orphan_content_id, candidate_media_id FROM match_proposals")
    rows_by_orphan: dict[str, list] = defaultdict(list)
    for r in all_rows:
        rows_by_orphan[r["orphan_content_id"]].append(r)

    # per-case: method, accepted, dismissed, platform, band
    plat = {r["post_id"]: r["platform"] for r in q(
        conn, "SELECT post_id, platform FROM posts WHERE post_id IN "
              "(SELECT DISTINCT candidate_post_id FROM match_proposals WHERE candidate_post_id IS NOT NULL)")}
    cases = []
    for h in heads:
        cases.append({
            "oid": h["orphan_content_id"],
            "decision": h["decision"],
            "method": h["accepted_by"],
            "accepted": h["accepted_at"] is not None,
            "accepted_month": (h["accepted_at"] or "")[:7],
            "accepted_day": (h["accepted_at"] or "")[:10],
            "dismissed": case_dismissed(h, rows_by_orphan[h["orphan_content_id"]], dismissed_pairs),
            "platform": plat.get(h["candidate_post_id"]),
            "cosine": h["cosine"], "text_score": h["text_score"],
            "abstain_reason": h["abstain_reason"],
            "title": h["orphan_title"], "generated": h["generated_at"][:10],
        })
    match_cases = [c for c in cases if c["decision"] == "match"]
    abstain_cases = [c for c in cases if c["decision"] == "abstain"]
    n_acc = sum(c["accepted"] for c in cases)
    n_dis = sum(c["dismissed"] for c in cases)

    if dismissals is None:
        reject_phrase = ("an **unavailable** dismissal record (review_state.db not "
                         "provided this run — the reject side cannot be read)")
    else:
        n_dis_rows = len(dismissals)
        reject_phrase = (
            f"**{n_dis_rows} dismissal row{'s' if n_dis_rows != 1 else ''}** "
            f"(resolving {n_dis} case{'s' if n_dis != 1 else ''} under the queue's "
            "clearing semantics — a dismissed shortlist row only clears a match "
            "case when it hits the matched candidate)")
    # two-sidedness keys on dismissal ROWS (each an explicit human verdict on a
    # candidate), not cleared cases: the queue's clearing semantics — and case
    # recomposition by matcher re-runs adding rows — can leave a well-adjudicated
    # corpus with few *cleared* cases while rejects are plentiful.
    two_sided = dismissals is not None and len(dismissals) >= 10
    if two_sided:
        lines += [
            "### 2.1 Verdict-corpus shape (read this before any number below)", "",
            f"The human verdict corpus is **two-sided this run**: {n_acc} accepts vs "
            f"{reject_phrase} across {len(cases)} cases. The accept-share cells "
            "below are therefore **real precision estimates over adjudicated "
            "cases**. One caveat stands: `pending` conflates *reviewed-but-"
            "undecidable* with *never-reviewed* — the queue records no explicit "
            "can't-tell state, so decidability is operator testimony, not data.", "",
        ]
    else:
        lines += [
            "### 2.1 The one-sidedness finding (read this before any number below)", "",
            f"The human verdict corpus is **{n_acc} accepts** vs {reject_phrase} across "
            f"{len(cases)} cases. Observed precision accepted/(accepted+rejected) "
            "is therefore **degenerate — near 1.0 by construction on every tier and "
            "band** — because reviewers have adjudicated by accepting what they agree "
            "with and *leaving the rest pending*, not by rejecting. Until rejects "
            "accrue, the tables below measure **adjudication coverage** (how much of "
            "each tier a human has looked at and confirmed), not precision. No "
            "threshold proposal can rest on them.", "",
        ]
    if pending_note:
        lines += [f"> **Operator note ({seed}):** {pending_note}", ""]

    # method table
    lines += ["### 2.2 Machine-match cases by accept tier", "",
              "| tier | cases | human-accepted | dismissed | pending | accept share among adjudicated |",
              "|---|---|---|---|---|---|"]
    known = ["phash", "agreement", "title_exact", "title_strong"]
    methods = known + sorted({c["method"] for c in match_cases
                              if c["method"] and c["method"] not in known})
    for method in methods:
        grp = [c for c in match_cases if c["method"] == method]
        a = sum(c["accepted"] for c in grp)
        d = sum(c["dismissed"] for c in grp)
        pend = len(grp) - a - d
        adjud = a + d
        share = prec_cell(a, adjud)
        lines.append(f"| {method} | {len(grp)} | {a} | {d} | {pend} | {share} |")
    a_all = sum(c["accepted"] for c in match_cases)
    d_all = sum(c["dismissed"] for c in match_cases)
    lines += [f"| **all** | {len(match_cases)} | {a_all} | {d_all} | "
              f"{len(match_cases) - a_all - d_all} | {prec_cell(a_all, a_all + d_all)} |", ""]

    # dismissals whose proposal rows a matcher re-run has since deleted: the
    # live join is gone, but rows written after the 2026-07-21 dismiss-context
    # change carry their own snapshot (ctx_* columns in review_state.db).
    pairs = {(r["orphan_content_id"], r["candidate_media_id"]) for r in all_rows}
    orphaned = [d for d in (dismissals or [])
                if (d["orphan_content_id"], d["candidate_media_id"]) not in pairs]
    if orphaned:
        with_ctx = [d for d in orphaned if d.get("ctx_decision")]
        tiers = Counter(d.get("ctx_tier") or "(no snapshot)" for d in orphaned)
        lines += [f"{len(orphaned)} dismissal row{'s' if len(orphaned) != 1 else ''} "
                  "no longer join to a live proposal (matcher re-runs recompose "
                  f"cases); {len(with_ctx)} carry their own context snapshot — "
                  "counted here by snapshot tier: "
                  + ", ".join(f"{t} {n}" for t, n in tiers.most_common())
                  + ". These are excluded from the case table above (no live case "
                  "to attach to) but included in reject-cluster mining.", ""]

    exact = [c for c in match_cases if c["method"] == "title_exact"]
    exact_pending = sum(1 for c in exact if not c["accepted"] and not c["dismissed"])
    strong = [c for c in match_cases if c["method"] == "title_strong"]
    lines += [
        f"Notable: `title_exact` — the tier the matcher deems auto-confirm-eligible — has "
        f"{exact_pending}/{len(exact)} cases unadjudicated, and `title_strong` "
        f"{sum(1 for c in strong if not c['accepted'] and not c['dismissed'])}/{len(strong)}. "
        "A session-recorded spot audit (2026-07-10, not versioned in the repo) sampled "
        "156 title_exact matches and found 0 wrong; that record is the only precision "
        "evidence the text tiers currently have.", "",
    ]

    # score bands
    lines += ["### 2.3 Score bands (adjudication coverage, not precision)", "",
              "Visual cascade (cosine, phash-era cases):", "",
              "| cosine band | cases | accepted | dismissed | pending |",
              "|---|---|---|---|---|"]
    def band_rows(items, keyfn, bands):
        out = []
        for label, lo, hi in bands:
            grp = [c for c in items if c is not None and keyfn(c) is not None
                   and lo <= keyfn(c) < hi]
            out.append((label, grp))
        return out
    vis = [c for c in match_cases if c["cosine"] is not None]
    for label, grp in band_rows(vis, lambda c: c["cosine"],
                                [("≥0.90", .90, 9), ("0.80–0.90", .80, .90),
                                 ("0.70–0.80", .70, .80), ("<0.70", -9, .70)]):
        a = sum(c["accepted"] for c in grp); d = sum(c["dismissed"] for c in grp)
        lines.append(f"| {label} | {len(grp)} | {a} | {d} | {len(grp) - a - d} |")
    lines += ["", "Text matcher (text_score):", "",
              "| text band | cases | accepted | dismissed | pending |",
              "|---|---|---|---|---|"]
    txt = [c for c in match_cases if c["text_score"] is not None]
    for label, grp in band_rows(txt, lambda c: c["text_score"],
                                [("exact ≥0.93", .93, 9), ("strong 0.72–0.93", .72, .93),
                                 ("<0.72", -9, .72)]):
        a = sum(c["accepted"] for c in grp); d = sum(c["dismissed"] for c in grp)
        lines.append(f"| {label} | {len(grp)} | {a} | {d} | {len(grp) - a - d} |")
    low_dis = sum(c["dismissed"] for c in vis if c["cosine"] is not None and c["cosine"] < 0.70)
    if low_dis == sum(c["dismissed"] for c in match_cases) and low_dis:
        lines += ["", f"Band sanity note: every case-level dismissal so far ({low_dis}) "
                  "sits in the <0.70 cosine band — directionally consistent with the "
                  "band ordering, though far too few to confirm it."]

    # platform + drift
    lines += ["", "### 2.4 Platform split and drift", "",
              "| platform | match cases | accepted | pending |", "|---|---|---|---|"]
    for p in sorted({c["platform"] or "(no join)" for c in match_cases}):
        grp = [c for c in match_cases if (c["platform"] or "(no join)") == p]
        a = sum(c["accepted"] for c in grp)
        lines.append(f"| {p} | {len(grp)} | {a} | {len(grp) - a} |")
    months = sorted({c["accepted_month"] for c in cases if c["accepted"]})
    lines += ["", "| month | accepts (cases) |", "|---|---|"]
    for m in months:
        lines.append(f"| {m} | {sum(1 for c in cases if c['accepted'] and c['accepted_month'] == m)} |")
    day_counts = Counter()
    for c in cases:
        if c["accepted"]:
            day_counts[c["accepted_day"]] += 1
    top_day, top_n = (day_counts.most_common(1) or [("—", 0)])[0]
    lines += ["", f"Accrual is batch-shaped: the busiest single day ({top_day}) carries "
              f"{frac(top_n, sum(day_counts.values()))} of all accepts (the FB "
              "batch-accept push), so month-over-month precision drift is not yet a "
              "meaningful series; the drift section will light up once verdicts "
              "accrue steadily.", ""]

    # proposals from queue structure — only while the corpus is one-sided; a
    # two-sided run supersedes the adjudication-push proposal by construction
    if not two_sided:
        proposals.append({
        "id": "P-1", "surface": "review queue",
        "title": "Run an adjudication push that records rejects, before any threshold tuning",
        "evidence": (f"{n_acc} accepts vs {n_dis} dismissed case(s); title_exact "
                     f"{exact_pending}/{len(exact)} unadjudicated, title_strong "
                     f"{sum(1 for c in strong if not c['accepted'] and not c['dismissed'])}/{len(strong)}; "
                     "every precision cell in §2.2 is degenerate."),
        "change": ("Human pass over the pending match cases (start with the "
                   f"{exact_pending} pending title_exact + all {len(strong)} title_strong), "
                   "using dismiss for genuine rejects rather than leaving them pending, "
                   "so the next report can estimate per-tier precision."),
        "effect": "Unlocks §2.2/2.3 as real precision tables; no production behavior changes.",
    })

    # FN sample over queue abstains — items already hand-checked in a prior
    # spot-check round are excluded from sampling (their verdicts are on record;
    # re-checking wastes human slots), but stay in the reason denominators.
    pending_abstains = [c for c in abstain_cases if not c["dismissed"] and not c["accepted"]]
    fresh_pool = [c for c in pending_abstains if c["oid"] not in checked_ids]
    n_excluded = len(pending_abstains) - len(fresh_pool)
    sample = stratified_fn_sample(fresh_pool, "abstain_reason", "oid", fn_n, seed)
    reasons = Counter(c["abstain_reason"] for c in pending_abstains)
    lines += ["### 2.5 Suggested FN spot-check sample (queue abstains)", "",
              "Abstain reasons over the live queue: "
              + ", ".join(f"{r} {frac(n, len(pending_abstains))}" for r, n in reasons.most_common()) + ".", "",
              f"Deterministic sample (seed = as-of date), {len(sample)} of "
              f"{len(fresh_pool)} pending abstains"
              + (f" ({n_excluded} already checked in prior rounds, excluded)"
                 if n_excluded else "")
              + ", stratified by reason:", "",
              "| orphan_content_id | reason | generated | title |", "|---|---|---|---|"]
    for s in sample:
        t = (s["title"] or "").replace("|", "\\|")[:70]
        lines.append(f"| `{s['oid']}` | {s['abstain_reason']} | {s['generated']} | {t} |")
    lines.append("")
    return lines, cases


def section_trend(conn, audit, proposals, seed, fn_n, fn_rounds=()):
    lines = ["## 3. Trend matcher — gold-set precision vs gates", ""]
    if audit:
        claims: dict = audit["labels"]["claims"]
        # tier per claim comes from the audit cards
        cards_path = audit["dir"] / "audit_cards.json"
        tier_of: dict[str, str] = {}
        if cards_path.exists():
            for card in json.loads(cards_path.read_text()):
                if isinstance(card, dict) and card.get("id"):
                    tier_of[card["id"]] = card.get("tier", "?")
        rows = []
        for tier in ("A", "B"):
            ids = [t for t in claims if tier_of.get(t) == tier]
            k = sum(1 for t in ids if claims[t] == "accept")
            n = len(ids)
            gate = 0.90 if tier == "A" else 0.80
            lo, hi = wilson(k, n)
            verdict = ("consistent with gate — n too small to distinguish above/below"
                       if lo <= gate <= hi else
                       ("**below gate**" if hi < gate else "above gate (over-conservative candidate)"))
            rows.append((tier, k, n, gate, lo, hi, verdict))
        lines += ["Frozen gold set (2026-07-14 audit; gates from gate_final.txt):", "",
                  "| tier | accepts/labels | observed | gate | Wilson CI | reading |",
                  "|---|---|---|---|---|---|"]
        for tier, k, n, gate, lo, hi, verdict in rows:
            obs = f"{k / n:.2f}" if n else "—"
            lines.append(f"| {tier} | {k}/{n} | {obs} | ≥{gate:.2f} | {lo:.2f}–{hi:.2f} | {verdict} |")
        spot = audit["labels"].get("_spotcheck_reported", {})
        lines += ["",
                  f"Abstention FN spot-check round 1 (audit record): {spot.get('found_material_recorded', '?')} of "
                  f"{spot.get('checked', '?')} hand-checked abstains had findable channel material — "
                  f"sample FN rate {spot.get('found_material_recorded', 0)}/{spot.get('checked', 0)}.", "",
                  "Source conflict, on record: `gate_final.txt` reports the spot-check "
                  "as 5/5 checked (FN rate 1.00); `labels.json` reports 5/7 (its note "
                  "explains the 2 checked-clean rows were never itemized in the "
                  "artifact export). This report uses labels.json as the more complete "
                  "record; the conflict itself is a reason to run round 2 with "
                  "itemized clean rows.", ""]
    else:
        lines += ["Audit record not found — gold-set section skipped.", ""]

    for rnd in fn_rounds:
        meta = rnd.get("_meta", {})
        if meta.get("error"):
            lines += [f"FN spot-check record `{meta.get('_path')}` present but unreadable.", ""]
            continue
        def _by_reason(items):
            found, tot = Counter(), Counter()
            for v in items.values():
                if v.get("checked"):
                    tot[v.get("reason") or "?"] += 1
                    if v.get("found_material"):
                        found[v.get("reason") or "?"] += 1
            return ", ".join(f"{r} {found[r]}/{n}" for r, n in tot.most_common())
        lines += [
            f"FN spot-check round {meta.get('round', '?')} "
            f"({meta.get('sampled_as_of', '?')}, `{meta.get('_path')}`): "
            f"trend **{meta.get('trend_fn', '?')}** ({_by_reason(rnd.get('trend', {}))}); "
            f"queue **{meta.get('queue_fn', '?')}** ({_by_reason(rnd.get('queue', {}))}). "
            "Root causes and shipped follow-ups live in that record.", ""]

    live = [dict(r) for r in q(conn, "SELECT report_date, trend_id, tier, abstain_reason, anchors "
                                     "FROM trend_corpus_matches")]
    names = {(r["report_date"], r["trend_id"]): r["trend_name"] for r in q(
        conn, "SELECT report_date, trend_id, trend_name FROM trend_report_items")}
    by_week: dict[str, Counter] = defaultdict(Counter)
    for r in live:
        d = dt.date.fromisoformat(r["report_date"])
        week = (d - dt.timedelta(days=(d.weekday() + 1) % 7)).isoformat()  # Sunday
        by_week[week][r["tier"]] += 1
    lines += ["Live verdicts by team week (Sun–Sat):", "",
              "| week of | A | B | abstain | match rate |", "|---|---|---|---|---|"]
    for wk in sorted(by_week):
        c = by_week[wk]
        tot = sum(c.values())
        lines.append(f"| {wk} | {c['A']} | {c['B']} | {c['abstain']} | {frac(c['A'] + c['B'], tot)} |")
    reasons = Counter(r["abstain_reason"] for r in live if r["tier"] == "abstain")
    n_abs = sum(reasons.values())
    lines += ["", "Live abstain reasons: "
              + ", ".join(f"{r} {frac(n, n_abs)}" for r, n in reasons.most_common()) + ".", ""]

    abstains = [{"key": f"{r['report_date']}/{r['trend_id']}",
                 "reason": r["abstain_reason"], "report_date": r["report_date"],
                 "trend_id": r["trend_id"],
                 "name": names.get((r["report_date"], r["trend_id"])) or r["trend_id"]}
                for r in live if r["tier"] == "abstain"]
    # sample per trend_id (latest occurrence) so one trend isn't sampled twice
    latest: dict[str, dict] = {}
    for a in sorted(abstains, key=lambda x: x["report_date"]):
        latest[a["trend_id"]] = a
    # a trend that MATCHED on another report date is near-certain to have
    # material — checking it wastes a human slot. Pull those out of the FN
    # pool and surface them separately: they are matcher-instability canaries.
    # Trends hand-checked in a prior round are excluded the same way.
    ever_matched = {r["trend_id"] for r in live if r["tier"] in ("A", "B")}
    checked_trends = {tid for rnd in fn_rounds
                      for tid, v in (rnd.get("trend") or {}).items() if v.get("checked")}
    canaries = sorted(t for t in latest if t in ever_matched)
    pool = [a for t, a in latest.items()
            if t not in ever_matched and t not in checked_trends]
    n_prior = sum(1 for t in latest if t in checked_trends and t not in ever_matched)
    sample = stratified_fn_sample(pool, "reason", "key", fn_n, seed)
    lines += [f"### 3.1 Suggested FN spot-check sample ({len(sample)} of "
              f"{len(pool)} distinct abstained trends"
              + (f"; {n_prior} prior-round-checked excluded" if n_prior else "")
              + ", stratified by reason)", ""]
    if canaries:
        lines += [f"Excluded from the pool, flagged as matcher-instability canaries "
                  f"({len(canaries)} trend{'s' if len(canaries) != 1 else ''} that "
                  "matched on one report date but abstained on another): "
                  + ", ".join(f"`{t}`" for t in canaries) + ".", ""]
    lines += ["| trend | reason | latest report |", "|---|---|---|"]
    for s in sample:
        lines.append(f"| {s['name']} (`{s['trend_id']}`) | {s['reason']} | {s['report_date']} |")
    lines.append("")

    # propose a spot-check round only when none has run since the audit — a
    # completed round supersedes this proposal (its record carries the follow-ups)
    if audit and not fn_rounds:
        spot = audit["labels"].get("_spotcheck_reported", {})
        k, n = spot.get("found_material_recorded", 0), spot.get("checked", 0)
        if n and k / n > 0.3:
            proposals.append({
                "id": "P-2", "surface": "trend matcher",
                "title": "FN spot-check round 2 on live abstains (sample in §3.1)",
                "evidence": (f"Audit FN spot-check found material behind {k}/{n} checked "
                             f"abstains; live abstain mix is {', '.join(f'{r} {c}' for r, c in reasons.most_common())} "
                             f"over {n_abs} abstains — no_anchor dominates, which is exactly "
                             "the reason alias/anchor coverage would fix."),
                "change": ("Human-check the §3.1 sample. If the FN rate on no_anchor holds "
                           "above ~0.5, the follow-up proposal is an anchor/alias-coverage "
                           "expansion — scoped and audited as its own build, per the "
                           "original audit protocol."),
                "effect": (f"Measurement only this round. If expansion later ships, upper bound "
                           f"is the {reasons.get('no_anchor', 0)} live no_anchor abstains."),
            })
    return lines


def section_reject_clusters(conn, dismissals, audit, proposals):
    lines = ["## 4. Reject-cluster mining → guard candidates", ""]
    rejects: list[dict] = []
    if dismissals:
        heads = {r["orphan_content_id"]: r for r in q(
            conn, "SELECT orphan_content_id, orphan_title, matched_candidate_id, "
                  "candidate_permalink FROM match_proposals WHERE rank=0")}
        for d in dismissals:
            h = heads.get(d["orphan_content_id"])
            # live head first; a re-run may have deleted it — then the
            # dismissal's own ctx snapshot (2026-07-21+) is the record.
            title = ((h["orphan_title"] if h else None)
                     or d.get("ctx_orphan_title") or "(title unavailable)")
            rejects.append({
                "kind": "queue dismissal", "id": d["orphan_content_id"],
                "candidate": d["candidate_media_id"],
                "title": title,
                "when": d["dismissed_at"][:10], "anchors": frozenset(),
                # never tokenize the placeholder — it would cluster all
                # context-less rejects into one spurious "shared title" group
                "tokens": title_tokens(title) if title != "(title unavailable)" else frozenset(),
            })
    if audit:
        for tid, verdict in audit["labels"].get("claims", {}).items():
            if verdict == "reject":
                rejects.append({"kind": "audit reject", "id": tid, "candidate": None,
                                "title": tid, "when": "2026-07-14",
                                "anchors": frozenset({tid}), "tokens": title_tokens(tid)})

    # cluster by repeated candidate (same FP source; a candidate dismissed
    # across DISTINCT orphans) and by shared title shingle.
    by_candidate: dict[str, list[dict]] = defaultdict(list)
    seen_pair: set = set()
    for r in rejects:
        if r["candidate"] and (r["candidate"], r["id"]) not in seen_pair:
            seen_pair.add((r["candidate"], r["id"]))
            by_candidate[r["candidate"]].append(r)
    # title shingles: ONE vote per orphan — dismissing several candidates on one
    # case is one title signal, not many — and clusters with the same member set
    # collapse to a single candidate carrying the union of their shared tokens
    # (else one long title family mints a proposal per sliding window).
    one_per_orphan = {r["id"]: r for r in rejects if r["tokens"]}
    shingle_members: dict[frozenset, set] = defaultdict(set)
    for r in one_per_orphan.values():
        toks = sorted(r["tokens"])
        for i in range(len(toks) - 2):
            shingle_members[frozenset(toks[i:i + 3])].add(r["id"])
    merged: dict[frozenset, frozenset] = {}
    for sh, members in shingle_members.items():
        if len(members) >= MIN_CLUSTER:
            key = frozenset(members)
            merged[key] = merged.get(key, frozenset()) | sh
    clusters = [(f"repeated false-positive candidate {cand}", grp)
                for cand, grp in sorted(by_candidate.items())
                if len(grp) >= MIN_CLUSTER]
    clusters += [("shared title tokens: " + ", ".join(sorted(toks)),
                  [one_per_orphan[m] for m in sorted(members)])
                 for members, toks in sorted(merged.items(),
                                             key=lambda kv: sorted(kv[0]))]

    lines += [f"Reject pool this run: **{len(rejects)} items** "
              f"({sum(1 for r in rejects if r['kind'] == 'queue dismissal')} queue dismissals + "
              f"{sum(1 for r in rejects if r['kind'] == 'audit reject')} audit rejects). "
              f"Minimum cluster size for a guard proposal: {MIN_CLUSTER}.", ""]
    if clusters:
        for label, grp in clusters:
            # estimated effect: pending/live items sharing the signature
            effect = "?"
            if label.startswith("repeated false-positive candidate"):
                cand = label.split()[-1]
                n_pend = q(conn, "SELECT COUNT(DISTINCT orphan_content_id) n FROM match_proposals "
                                 "WHERE candidate_media_id=? AND accepted_at IS NULL", (cand,))[0]["n"]
                effect = f"~{n_pend} pending cases share this candidate"
            lines += [f"- **{label}** ({len(grp)} rejects) — examples: "
                      + "; ".join(f"{r['id']} ({r['when']})" for r in grp[:3])
                      + f". Estimated effect: {effect}. → proposal added below."]
            proposals.append({
                "id": f"P-C{len(proposals)}", "surface": "guards",
                "title": f"Guard candidate from reject cluster: {label}",
                "evidence": f"{len(grp)} independent rejects share this signature.",
                "change": "Add a sense-guard/threshold entry for this signature (spec at approval time).",
                "effect": effect,
            })
        lines.append("")
    else:
        lines += ["**No cluster reaches the proposal bar.** With a reject pool this "
                  "small, that is the expected and honest outcome — the machinery is "
                  "in place and will surface clusters as rejects accrue. Raw rejects, "
                  "for visibility:", ""]
        # one display line per case — a dismiss-all on an 8-candidate case is
        # 8 rows but one human decision
        by_case: dict[tuple, list] = {}
        for r in rejects:
            by_case.setdefault((r["kind"], r["id"]), []).append(r)
        for (kind, rid), grp in by_case.items():
            r = grp[0]
            note = ""
            if rid == "g-day-trading":
                note = " — wrong-sense FP ('Attention Economy' is the book, not meme stocks); sense guard ALREADY shipped (72cb9c3, 2026-07-14)"
            elif rid == "g-march-madness":
                note = " — passing mentions failed the producer bar; no guard shipped (bar held on its own)"
            title = "" if r["title"] == rid else " " + r["title"][:60]
            multi = f" ({len(grp)} candidates dismissed)" if len(grp) > 1 else ""
            lines.append(f"- {kind}: `{rid}` ({r['when']}){title}{multi}{note}")
        lines.append("")
    return lines


def section_plays(conn) -> tuple[list[str], dict, str]:
    counts = Counter(r["status"] for r in q(conn, "SELECT status FROM plays"))
    since = (q(conn, "SELECT MIN(created_at) lo FROM plays")[0]["lo"] or "—")[:10]
    fresh_calls = q(conn, "SELECT COALESCE(verdict,'failed') v, COUNT(*) n, "
                          "COALESCE(SUM(cost_usd),0) c FROM play_freshness_calls GROUP BY 1")
    lines = ["## 5. Play feedback", "",
             f"{sum(counts.values())} plays composed since {since}: "
             + ", ".join(f"{k} {v}" for k, v in sorted(counts.items())) + ".",
             "Freshness-gate calls: "
             + (", ".join(f"{r['v']} {r['n']} (${r['c']:.2f})" for r in fresh_calls) or "none") + ".", "",
             "**Insufficient for tuning** — zero acted and zero dismissed verdicts. "
             "This section is established so it fills in as feedback accrues; no "
             "conclusion is drawn from it this round, and none should be.", ""]
    return lines, counts, since


def section_trials() -> list[str]:
    lines = ["## 6. Trial-classification correction history", "",
             "There is **no per-item verdict store** for trial classifications: deck "
             "receipts are recomputed from day-buckets at build time, and corrections "
             "have been rule-level — each round changed the classification *rule* and "
             "was verified against manually counted weeks. The recoverable record "
             "(curated from git + session records):", "",
             "| round | date | commits | correction |", "|---|---|---|---|"]
    for rnd, date, commits, desc in TRIAL_ROUNDS:
        lines.append(f"| {rnd} | {date} | {commits} | {desc} |")
    git_lines: list[str] = []
    try:
        out = subprocess.run(
            ["git", "log", "--format=%h %ad %s", "--date=short", "--since=2026-07-01",
             "--", "web/deck.py", "web/deck_trials.py", "web/deck_sentinels.py"],
            cwd=ROOT, capture_output=True, text=True, timeout=15)
        pat = re.compile(r"trial|classif|week|sentinel", re.I)
        git_lines = [ln for ln in out.stdout.splitlines() if pat.search(ln)]
    except Exception:
        pass
    if git_lines:
        lines += ["", "<details><summary>git change-log (deck classification files, "
                  f"{len(git_lines)} commits)</summary>", ""]
        lines += [f"- `{ln}`" for ln in git_lines]
        lines += ["", "</details>"]
    lines += ["", "Calibration verdict: **not a tunable dataset** — four rule versions "
              "with week-level verified totals cannot support per-item precision. The "
              "on-deck receipts shipped 2026-07-20 (5cfa590) are the substrate that "
              "would let future corrections be captured per-item; if the team starts "
              "flagging misclassified reels against receipts, this section becomes "
              "measurable.", ""]
    return lines


def section_proposals(proposals: list[dict]) -> list[str]:
    lines = ["## 8. Proposals — for individual human approval", "",
             "Nothing below is applied, scheduled, or staged. Approve, reject, or "
             "defer each independently; an approval ships as its own change through "
             "normal build discipline.", ""]
    if not proposals:
        lines.append("(none this round)")
    for p in proposals:
        lines += [f"### {p['id']} [{p['surface']}] {p['title']}", "",
                  f"- **Evidence:** {p['evidence']}",
                  f"- **Proposed change:** {p['change']}",
                  f"- **Estimated effect:** {p['effect']}",
                  "- **Status:** PROPOSED — not applied.", ""]
    return lines


# ----------------------------------------------------------------- main

def newest_hosted_db() -> Optional[Path]:
    cands = sorted((ROOT / "backups").glob("hosted-*.db"),
                   key=lambda p: p.stat().st_mtime, reverse=True)
    return cands[0] if cands else None


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--db", type=Path, default=newest_hosted_db())
    ap.add_argument("--review-state", type=Path, default=None)
    ap.add_argument("--audit-dir", type=Path,
                    default=ROOT / "docs" / "trend-corpus-audit-2026-07-14")
    ap.add_argument("--out", type=Path, default=ROOT / "docs" / "calibration")
    ap.add_argument("--as-of", default=dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d"))
    ap.add_argument("--fn-sample", type=int, default=12)
    ap.add_argument("--label", default=None,
                    help="filename/title suffix for same-day reruns (e.g. "
                         "'post-adjudication') — without it, a rerun that would "
                         "change an existing report refuses rather than clobber")
    ap.add_argument("--pending-note", default=None,
                    help="operator statement about pending cases, quoted (attributed) in §2.1")
    ap.add_argument("--records-dir", type=Path, default=None,
                    help="where fn-round*/verdicts.json records live (default: --out)")
    args = ap.parse_args()

    if not args.db or not args.db.exists():
        print(f"error: no database at {args.db}", file=sys.stderr)
        return 2
    conn = ro_connect(args.db)
    dismissals, dis_note = load_dismissals(args.review_state)
    if dismissals:
        dismissals.sort(key=lambda d: d["dismissed_at"])
    audit = load_audit(args.audit_dir)
    proposals: list[dict] = []

    plays_lines, plays_counts, plays_since = section_plays(conn)
    fn_rounds = load_fn_rounds(args.records_dir or args.out)
    checked_q = {oid for rnd in fn_rounds
                 for oid, v in (rnd.get("queue") or {}).items() if v.get("checked")}
    queue_lines, cases = section_queue(conn, dismissals, proposals, args.as_of,
                                       args.fn_sample, pending_note=args.pending_note,
                                       checked_ids=frozenset(checked_q))
    trend_lines = section_trend(conn, audit, proposals, args.as_of, args.fn_sample,
                                fn_rounds=fn_rounds)
    cluster_lines = section_reject_clusters(conn, dismissals, audit, proposals)
    trial_lines = section_trials()

    # cadence: verdicts accrued in the trailing 30 days
    cutoff = (dt.date.fromisoformat(args.as_of) - dt.timedelta(days=30)).isoformat()
    recent_accepts = q(conn, "SELECT COUNT(*) n FROM match_proposals WHERE rank=0 "
                             "AND accepted_at >= ?", (cutoff,))[0]["n"]
    recent_dis = sum(1 for d in (dismissals or []) if d["dismissed_at"][:10] >= cutoff)
    by_day = Counter(r["d"] for r in q(
        conn, "SELECT substr(accepted_at,1,10) d FROM match_proposals WHERE rank=0 "
              "AND accepted_at >= ?", (cutoff,)))
    top_day_share = (max(by_day.values()) / recent_accepts) if recent_accepts else 0
    cadence = [
        "## 9. Cadence read", "",
        f"Trailing 30 days (since {cutoff}): {recent_accepts} accepts, {recent_dis} "
        f"dismissal row{'s' if recent_dis != 1 else ''}, 0 play verdicts, 0 new gold labels. "
        f"{'The single busiest day carries ' + format(top_day_share, '.0%') + ' of those accepts — accrual is batch-shaped, not steady. ' if recent_accepts else ''}"
        "Verdicts arrive in adjudication pushes, so a fixed monthly clock would "
        "mostly re-print unchanged tables. Suggested (human decision, like "
        "everything here): **run on demand after each adjudication push or audit "
        "round, with a quarterly floor.**", ""]

    gates = ["## 7. Assumed gates on record", "",
             "| surface | tier | assumption | source |", "|---|---|---|---|"]
    gates += [f"| {s} | {t} | {a} | {src} |" for s, t, a, src in ASSUMED_GATES]
    gates += ["", "Queue tiers carry no numeric precision gate on record (their "
              "assumptions above are pilot/audit evidence); read §2.2's intervals "
              "against those assumptions directly. Trend tiers compare against "
              "their audit gates in §3.", ""]

    title_suffix = f" ({args.label})" if args.label else ""
    header = [
        f"# Calibration report — {args.as_of}{title_suffix}", "",
        CONSTITUTION, "",
        f"- Data: `{args.db.relative_to(ROOT) if args.db.is_relative_to(ROOT) else args.db}` "
        f"(mtime {dt.datetime.fromtimestamp(args.db.stat().st_mtime):%Y-%m-%d %H:%M}), read-only.",
        f"- Dismissals: {dis_note}",
        f"- Generated by `scripts/calibration_report.py` (on demand; not scheduled).", "",
    ]
    inventory = section_inventory(conn, dismissals, audit, plays_counts, plays_since)

    report = "\n".join(header + inventory + queue_lines + trend_lines
                       + cluster_lines + plays_lines + trial_lines + gates
                       + section_proposals(proposals) + cadence)

    args.out.mkdir(parents=True, exist_ok=True)
    name_suffix = f"-{args.label}" if args.label else ""
    out_path = args.out / f"{args.as_of}-calibration{name_suffix}.md"
    # never silently clobber a committed same-day report: identical content may
    # rewrite (idempotent re-runs), changed content must pick a --label
    if out_path.exists() and out_path.read_text() != report:
        print(f"error: {out_path} exists with different content — a same-day "
              "rerun over changed data must use --label (e.g. --label "
              "post-adjudication) so the earlier report stays on record.",
              file=sys.stderr)
        return 2
    out_path.write_text(report)

    # compact session summary
    n_acc = sum(1 for c in cases if c["accepted"])
    n_dis = sum(1 for c in cases if c["dismissed"])
    gold_n = len(audit["cards"]) if audit else 0
    sided = ("rejects unavailable" if dismissals is None
             else "two-sided" if len(dismissals) >= 10 else "one-sided")
    rejects_bit = ("rejects UNAVAILABLE (no --review-state)" if dismissals is None
                   else f"{len(dismissals)} dismissal rows -> {n_dis} case(s)")
    print(f"calibration report written: {out_path}")
    print(f"  corpus: {len(cases)} queue cases ({n_acc} accepts / {rejects_bit} — "
          f"{sided}), {gold_n}-item trend gold set, "
          f"{sum(plays_counts.values())} plays (0 verdicts)")
    print(f"  proposals: {len(proposals)} — " + "; ".join(p["id"] + " " + p["title"] for p in proposals))
    print("  nothing applied — every proposal awaits individual human approval")
    conn.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())

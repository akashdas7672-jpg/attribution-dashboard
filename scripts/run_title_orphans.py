"""TEXT-tier orphan cascade: title-hook matching -> match_proposals (additive).

Runs matcher/text_match over every text-matchable IG/FB orphan (see
ingest/title_candidates.MATCHABLE_ORPHAN_WHERE) and lands the results in the
SAME match_proposals table the Review Queue already reads — the exact machinery
the 268-case FB batch exercised: human accept -> ClickUp Live Link write with
read-back verify -> next sync links it. SUGGEST-NEVER-AUTO-WRITE: this runner
writes ONLY our own SQLite; nothing here touches ClickUp.

Coexistence with the visual cascade (scripts/run_orphans.py, run_fb_orphans.py):
  * The queue groups rows per orphan and rank 0 carries the case decision, so
    two layers must never both own an orphan. This runner FILLS THE VOID —
    orphans whose visual case is a MATCH (or human-stamped) are skipped; their
    visual evidence owns the case.
  * Visual ABSTAINS are no longer walls (fn-round2 2026-07-21: 3 of the 12
    sampled abstains were visually-owned FNs the text layer could see). The
    text tier now runs over them too:
      - text MATCH  -> TAKEOVER: the unstamped visual rows are replaced by the
        text case (measured on hosted-2026-07-20-clean: 5 takeovers, two at
        title_exact 0.95). Rank 0 flips to a text match the queue can accept.
      - text abstain w/ shortlist -> AUGMENT: caption-ranked suggestions are
        appended at rank 100+ under the untouched visual case (204 measured),
        so the reviewer sees the text layer's view before dismissing.
    Dismissals live in the web tier's review_state.db, which this runner cannot
    see — a dismissed-but-unstamped case may be recomposed here; its dismissal
    record (with evidence snapshot) survives in review_state regardless.
  * Its OWN rows self-refresh: an orphan whose rows are all method='text' and
    carry no accept stamp is re-decided each run (DELETE + reinsert) — as a
    scheduled post publishes, yesterday's below_threshold becomes today's
    title_exact. Stamped rows are never touched; text rows whose orphan is no
    longer matchable (got linked / status regressed) are cleaned up.
  * NEVER drops the table (the IG cascade's DROP-rebuild is the one hazard —
    do not re-run scripts/run_orphans.py without folding these rows forward).

Three columns are lazily ALTERed onto match_proposals (same pattern as the
accept stamps): method ('text'), text_score (per-candidate similarity),
rationale (one queue-visible line per case).

DRY-RUN by default; --apply writes (backing up the DB first unless --no-backup,
for runs against throwaway copies).

Usage:
  python scripts/run_title_orphans.py             # dry-run report
  python scripts/run_title_orphans.py --apply     # write proposals
"""
from __future__ import annotations

import argparse
import collections
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from db import db                                        # noqa: E402
from ingest.title_candidates import (                    # noqa: E402
    candidates_for, linked_permalinks, matchable_orphans,
)
from matcher.text_match import (                         # noqa: E402
    DECISION_MATCH, TOP_K, match_orphan_text, resolve_conflicts,
)

METHOD = "text"

# The visual runners' 23 columns + the 3 text-tier columns. The accept-stamp
# columns (accepted_by_user, accepted_at) are ensured to EXIST by ensure_schema
# (triage reads accepted_at) but are never written here — writethrough owns them.
PROPOSAL_COLUMNS = (
    "orphan_content_id", "candidate_media_id", "candidate_post_id", "rank",
    "phash_distance", "cosine", "hook_hit", "emb_top1", "corroborated", "decision",
    "accepted_by", "confidence", "abstain_reason", "matched_candidate_id",
    "orphan_title", "orphan_asset_type", "orphan_image", "candidate_image",
    "candidate_permalink", "candidate_published_at", "candidate_format", "tau",
    "generated_at", "method", "text_score", "rationale",
)

# Fresh-DB shape (mirrors scripts/run_orphans.py SCHEMA + the text columns).
# CREATE IF NOT EXISTS — this runner NEVER drops.
SCHEMA = """
CREATE TABLE IF NOT EXISTS match_proposals (
  orphan_content_id     TEXT NOT NULL,
  candidate_media_id    TEXT NOT NULL,
  candidate_post_id     TEXT,
  rank                  INTEGER NOT NULL,
  phash_distance        INTEGER,
  cosine                REAL,
  hook_hit              INTEGER,
  emb_top1              INTEGER DEFAULT 0,
  corroborated          INTEGER DEFAULT 0,
  decision              TEXT NOT NULL,
  accepted_by           TEXT,
  confidence            TEXT,
  abstain_reason        TEXT,
  matched_candidate_id  TEXT,
  orphan_title          TEXT,
  orphan_asset_type     TEXT,
  orphan_image          TEXT,
  candidate_image       TEXT,
  candidate_permalink   TEXT,
  candidate_published_at TEXT,
  candidate_format      TEXT,
  tau                   INTEGER NOT NULL,
  generated_at          TEXT NOT NULL,
  method                TEXT,
  text_score            REAL,
  rationale             TEXT,
  accepted_by_user      TEXT,
  accepted_at           TEXT,
  PRIMARY KEY (orphan_content_id, candidate_media_id)
);
"""

# The accept-stamp columns are included here because triage() reads accepted_at:
# writethrough only ALTERs them on the FIRST human accept, so a fresh or rebuilt
# table would otherwise crash the runner's default dry-run (review finding).
_TEXT_COLUMNS = (("method", "TEXT"), ("text_score", "REAL"), ("rationale", "TEXT"),
                 ("accepted_by_user", "TEXT"), ("accepted_at", "TEXT"))


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def ensure_schema(conn) -> None:
    conn.execute(SCHEMA)
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(match_proposals)")}
    for col, decl in _TEXT_COLUMNS:
        if col not in cols:
            conn.execute(f"ALTER TABLE match_proposals ADD COLUMN {col} {decl}")


def _wal_safe_copy(src: Path, dst: Path) -> None:
    s = sqlite3.connect(str(src)); d = sqlite3.connect(str(dst))
    try:
        s.backup(d)
    finally:
        d.close(); s.close()


def backup_local_db() -> Path:
    bdir = ROOT / "backups"; bdir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    bpath = bdir / f"attribution-pre-titlecascade-{stamp}.db"
    _wal_safe_copy(Path(db.get_db_path()), bpath)
    return bpath


# --------------------------------------------------------------------------- #
# Ownership triage: which orphans may this runner (re)write?
# --------------------------------------------------------------------------- #
def triage(conn, matchable_ids: set) -> dict:
    """Split existing match_proposals orphans into: visual-match (skip — visual
    evidence owns a decided case), stamped (skip — a human accepted),
    visual-abstain (text tier may take over / augment), text-refresh (ours,
    unstamped), text-stale (ours, unstamped, no longer matchable -> clean up)."""
    rows = conn.execute(
        "SELECT orphan_content_id oid, "
        "  SUM(CASE WHEN COALESCE(method,'') <> :m THEN 1 ELSE 0 END) other_rows, "
        "  SUM(CASE WHEN COALESCE(method,'') = :m THEN 1 ELSE 0 END) text_rows, "
        "  SUM(CASE WHEN accepted_at IS NOT NULL THEN 1 ELSE 0 END) stamped, "
        "  MAX(CASE WHEN rank = 0 THEN decision END) head_decision "
        "FROM match_proposals GROUP BY orphan_content_id", {"m": METHOD}
    ).fetchall()
    t = {"visual_match": set(), "visual_abstain": set(), "stamped": set(),
         "text_refresh": set(), "text_stale": set()}
    for r in rows:
        if r["stamped"]:
            t["stamped"].add(r["oid"])
        elif r["other_rows"]:
            if r["head_decision"] == "abstain" and r["oid"] in matchable_ids:
                t["visual_abstain"].add(r["oid"])
            else:
                t["visual_match"].add(r["oid"])
                if r["text_rows"]:          # stale augments under a case we no
                    t["text_stale"].add(r["oid"])  # longer touch -> clean them up
        elif r["oid"] in matchable_ids:
            t["text_refresh"].add(r["oid"])
        else:
            t["text_stale"].add(r["oid"])
    return t


# --------------------------------------------------------------------------- #
# Rows
# --------------------------------------------------------------------------- #
def _media_id(c) -> str:
    return c.native_post_id or f"txt:{c.post_id}"


def proposal_rows(orphan, result, generated_at: str, base_rank: int = 0) -> list:
    """match_proposals tuples for one decided case. Match: winner at rank 0 then
    the rest of the shortlist; abstain: shortlist as ranked suggestions. The
    whole case shares decision/confidence/rationale (rank 0 carries the case).
    base_rank > 0 emits AUGMENT rows — text suggestions appended under a case
    another layer owns (the visual rank 0 stays the head; 100+ keeps the two
    layers' rank spaces disjoint)."""
    ranked = list(result.shortlist)
    if result.decision == DECISION_MATCH and result.matched is not None:
        ranked = [result.matched] + [c for c in ranked
                                     if c.post_id != result.matched.post_id]
    ranked = ranked[:TOP_K]
    seen: set = set()  # PK is (orphan, media id) — never emit a media id twice per case
    ranked = [c for c in ranked
              if not (_media_id(c) in seen or seen.add(_media_id(c)))]
    matched_media = (_media_id(result.matched)
                     if result.decision == DECISION_MATCH and result.matched else None)
    asset_type = orphan["asset_type"] or orphan["title_format"]
    rows = []
    for rank, c in enumerate(ranked, start=base_rank):
        rows.append((
            orphan["content_id"], _media_id(c), c.post_id, rank,
            None, None, None, 0, 0, result.decision,
            result.accepted_by, result.confidence, result.abstain_reason,
            matched_media, orphan["title"], asset_type, None, None,
            c.permalink, c.published_at, c.post_format, 0,
            generated_at, METHOD, c.score, result.rationale,
        ))
    return rows


# --------------------------------------------------------------------------- #
# Run
# --------------------------------------------------------------------------- #
def run(apply: bool, no_backup: bool = False) -> int:
    conn = db.get_connection()
    try:
        ensure_schema(conn)

        orphans = matchable_orphans(conn)
        by_id = {o["content_id"]: o for o in orphans}
        t = triage(conn, set(by_id))
        writable = [o for o in orphans
                    if o["content_id"] not in t["visual_match"]
                    and o["content_id"] not in t["visual_abstain"]
                    and o["content_id"] not in t["stamped"]]
        augmentable = [o for o in orphans if o["content_id"] in t["visual_abstain"]]

        linked = linked_permalinks(conn)
        results = []
        for o in writable:
            results.append(
                (o, match_orphan_text(o["content_id"], o["title_hook"],
                                      candidates_for(conn, o, linked))))
        # visual-abstain pass: a text MATCH takes the case over; a shortlist-only
        # result augments the visual case at rank 100+; nothing -> untouched.
        takeovers, augments = [], []
        for o in augmentable:
            r = match_orphan_text(o["content_id"], o["title_hook"],
                                  candidates_for(conn, o, linked))
            if r.decision == DECISION_MATCH:
                takeovers.append((o, r))
            elif r.shortlist:
                augments.append((o, r))
        # conflict resolution sees every MATCH this run proposes (takeovers too)
        contested = resolve_conflicts([r for _, r in results]
                                      + [r for _, r in takeovers])
        # a takeover demoted to abstain by the conflict pass is no longer a
        # takeover — it augments instead (the visual case stays the head).
        still_takeover, demoted = [], 0
        for o, r in takeovers:
            if r.decision == DECISION_MATCH:
                still_takeover.append((o, r))
            else:
                demoted += 1
                if r.shortlist:
                    augments.append((o, r))
        takeovers = still_takeover

        dist = collections.Counter(
            (r.accepted_by if r.decision == DECISION_MATCH else f"abstain:{r.abstain_reason}")
            for _, r in results)
        generated_at = _now()
        all_rows = []
        emptied = 0
        for o, r in results:
            rows = proposal_rows(o, r, generated_at)
            if rows:
                all_rows.extend(rows)
            else:
                emptied += 1  # nothing worth listing (e.g. no_candidates)
        takeover_rows = [row for o, r in takeovers
                         for row in proposal_rows(o, r, generated_at)]
        augment_rows = [row for o, r in augments
                        for row in proposal_rows(o, r, generated_at, base_rank=100)]

        print(f"{'APPLY' if apply else 'DRY-RUN'}: text-tier cascade over "
              f"{len(orphans)} matchable orphans")
        print(f"  skipped (visual match)  : {len(t['visual_match'] & set(by_id))}")
        print(f"  skipped (accept-stamped): {len(t['stamped'] & set(by_id))}")
        print(f"  visual-abstain pool     : {len(augmentable)} "
              f"-> {len(takeovers)} takeovers, {len(augments)} augmented, "
              f"{demoted} takeover(s) demoted by conflicts")
        print(f"  refresh (prior text)    : {len(t['text_refresh'])}")
        print(f"  stale text rows to clean: {len(t['text_stale'])}")
        print(f"  contested demotions     : {contested}")
        for k, v in dist.most_common():
            print(f"    {k:30} {v}")
        print(f"  proposal rows to write  : {len(all_rows)} own-case "
              f"({len(results) - emptied} cases; {emptied} with nothing listable) "
              f"+ {len(takeover_rows)} takeover + {len(augment_rows)} augment")

        if not apply:
            print("DRY-RUN: no DB writes.")
            return 0

        if not no_backup:
            print(f"  backup: {backup_local_db()}")
        # our own unstamped rows only — visual/stamped orphans excluded above.
        # accepted_at re-checked AT DELETE TIME: triage() snapshotted it before
        # the (minutes-long) match pass, and a hosted accept landing in between
        # must not lose its stamp (review finding). INSERT OR IGNORE pairs with
        # it: a row that survived because it got stamped wins over the re-decide.
        # old text rows clear for: our own refresh/stale orphans AND the whole
        # visual-abstain pool (their prior augments re-derive this run).
        refreshable = t["text_refresh"] | t["text_stale"] | t["visual_abstain"]
        if refreshable:
            conn.executemany(
                "DELETE FROM match_proposals WHERE orphan_content_id = ? "
                "AND COALESCE(method,'') = ? AND accepted_at IS NULL",
                [(oid, METHOD) for oid in sorted(refreshable)])
        # TAKEOVER: the text match replaces the ENTIRE unstamped visual case —
        # rank 0 must flip to the text decision, and two layers never share a
        # case head. Same at-delete-time stamp guard as above.
        if takeovers:
            conn.executemany(
                "DELETE FROM match_proposals WHERE orphan_content_id = ? "
                "AND accepted_at IS NULL",
                [(o["content_id"],) for o, _ in takeovers])
        # same-transaction re-check: an orphan stamped since triage keeps its
        # accepted case verbatim — none of our freshly computed rows land for it.
        stamped_now = {r[0] for r in conn.execute(
            "SELECT DISTINCT orphan_content_id FROM match_proposals "
            "WHERE accepted_at IS NOT NULL")}
        write_rows = [row for row in all_rows + takeover_rows + augment_rows
                      if row[0] not in stamped_now]
        cols = ",".join(PROPOSAL_COLUMNS)
        ph = ",".join("?" * len(PROPOSAL_COLUMNS))
        conn.executemany(f"INSERT OR IGNORE INTO match_proposals ({cols}) VALUES ({ph})",
                         write_rows)
        conn.commit()
        n = conn.execute("SELECT COUNT(*) FROM match_proposals").fetchone()[0]
        print(f"APPLIED. match_proposals now holds {n} rows.")
        return 0
    finally:
        conn.close()


def main(argv: Optional[list] = None) -> int:
    ap = argparse.ArgumentParser(description="Text-tier orphan cascade -> match_proposals "
                                             "(writes ONLY the local SQLite; dry-run default).")
    ap.add_argument("--apply", action="store_true", help="Write proposals (default: dry-run).")
    ap.add_argument("--no-backup", action="store_true",
                    help="Skip the pre-write DB backup (for throwaway copies).")
    args = ap.parse_args(argv)
    return run(apply=args.apply, no_backup=args.no_backup)


if __name__ == "__main__":
    raise SystemExit(main())

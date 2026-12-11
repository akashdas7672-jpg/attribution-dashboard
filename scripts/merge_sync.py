"""Per-table merge-sync — merge a SOURCE attribution.db into a TARGET in place.

ATTACHes the source AS src into the target connection and merges per-table inside
ONE transaction (never a file swap). Lossless by construction, per
docs/MERGE-SYNC-DESIGN.md:

  match_proposals  INSERT OR IGNORE the 23 CASE columns by PK
                   (orphan_content_id, candidate_media_id). accepted_by_user /
                   accepted_at are NEVER named in any write, so the target's
                   review-accept stamps survive STRUCTURALLY. Shared PKs are
                   assert-equal'd on the case columns — diffs are REPORTED, never
                   overwritten (convergent invariant).
  posts/content/   COALESCE-preserve upsert (ON CONFLICT DO UPDATE SET
  credits/people     col = COALESCE(excluded.col, col)), NO DELETE: local-wins on
                     shared PKs, but a NULL in the payload NEVER clears a hosted
                     value (mirrors the ingest's own COALESCE) — so hosted-only
                     column values (Drive/platform fields the local copy hasn't
                     run Drive-resolve/backfill for) survive. Target-only rows
                     survive too. content.asset_type rides here (FB classifications).
  post_metrics     INSERT OR IGNORE  (append-only, immutable snapshots).
  pipeline_funnel  INSERT OR REPLACE (small derived aggregate).

Never opens review_state.db / sync_state.json (separate files, out of band).

DRY-RUN BY DEFAULT: runs the whole merge in a transaction, prints the before->after
diff + assertions, then ROLLS BACK. Pass --commit to persist. Safety model for the
real run: point --commit at a COPY of the hosted snapshot first (the dry-run), and
only at live /data/attribution.db after the diff is reviewed and explicitly approved.

Usage:
    python scripts/merge_sync.py apply <source.db> <target.db> [--commit] [--json]
"""
from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path

# The 23 cascade/case columns — MUST mirror scripts/run_fb_orphans.PROPOSAL_COLUMNS.
# The 2 stamp columns are DELIBERATELY excluded; they are hosted-authoritative and
# are never named in any write to the target.
CASE_COLUMNS = (
    "orphan_content_id", "candidate_media_id", "candidate_post_id", "rank",
    "phash_distance", "cosine", "hook_hit", "emb_top1", "corroborated", "decision",
    "accepted_by", "confidence", "abstain_reason", "matched_candidate_id",
    "orphan_title", "orphan_asset_type", "orphan_image", "candidate_image",
    "candidate_permalink", "candidate_published_at", "candidate_format", "tau",
    "generated_at",
)
STAMP_COLUMNS = ("accepted_by_user", "accepted_at")          # never written to target
PK_COLUMNS = ("orphan_content_id", "candidate_media_id")     # match_proposals PK

ENTITY_TABLES = ("people", "content", "posts", "credits")   # INSERT OR REPLACE, no delete
APPEND_TABLES = ("post_metrics",)                            # INSERT OR IGNORE
REPLACE_TABLES = ("pipeline_funnel",)                       # INSERT OR REPLACE
ALL_TABLES = ENTITY_TABLES + APPEND_TABLES + REPLACE_TABLES + ("match_proposals",)

# FB-orphan set always reads from the SOURCE payload's view: the target/hosted DB can
# predate the views (views are schema, not data, and are never merged). The
# orphan_content_id set is identical regardless of side.
FB_ORPHAN_SET = "SELECT orphan_content_id FROM src.v_fb_orphan_candidates"
FB_CLS_PRED = "lower(coalesce(platform,''))='facebook' AND asset_type IS NOT NULL"


def _cols(con, table, schema):
    return [r[1] for r in con.execute(f"PRAGMA {schema}.table_info({table})")]


def _count(con, table, schema="main"):
    return con.execute(f"SELECT COUNT(*) FROM {schema}.{table}").fetchone()[0]


def _fb_rows(con, schema="main"):
    return con.execute(
        f"SELECT COUNT(*) FROM {schema}.match_proposals WHERE orphan_content_id IN "
        f"({FB_ORPHAN_SET})").fetchone()[0]


def _stamps(con, schema="main"):
    return con.execute(
        f"SELECT COUNT(*) FROM {schema}.match_proposals WHERE accepted_at IS NOT NULL"
    ).fetchone()[0]


def _fb_classified(con, schema="main"):
    return con.execute(
        f"SELECT COUNT(*) FROM {schema}.content WHERE {FB_CLS_PRED}").fetchone()[0]


def _preflight(con):
    """Refuse to run unless the target's match_proposals carries BOTH the 23 case
    columns and the 2 stamp columns, and the stamp columns are absent from the write
    set — the structural guarantee that stamps can't be overwritten."""
    mp = set(_cols(con, "match_proposals", "main"))
    missing_case = [c for c in CASE_COLUMNS if c not in mp]
    missing_stamp = [c for c in STAMP_COLUMNS if c not in mp]
    if missing_case:
        raise SystemExit(f"ABORT: target match_proposals missing case columns: {missing_case}")
    if missing_stamp:
        raise SystemExit(f"ABORT: target match_proposals missing stamp columns: {missing_stamp} "
                         "(refusing — can't guarantee stamp survival on a pre-audit table)")
    if set(CASE_COLUMNS) & set(STAMP_COLUMNS):
        raise SystemExit("ABORT: stamp column present in CASE_COLUMNS — write set would touch stamps")


def _pk_cols(con, table):
    rows = sorted(((r[5], r[1]) for r in con.execute(f"PRAGMA main.table_info({table})") if r[5]),
                  key=lambda x: x[0])
    return [name for _, name in rows]


def _merge_entity(con, table, mode):
    """Merge over the FULL target column set, pulling each column by name from src.
    Errors (not silently nulls) if src lacks a target column. Modes:
      COALESCE — INSERT new rows; on PK conflict UPDATE each non-PK column to
                 COALESCE(excluded.col, col) (local-wins, but NULL never clears a
                 hosted value). The lossless entity merge.
      IGNORE   — INSERT OR IGNORE (append-only immutable rows, e.g. post_metrics).
      REPLACE  — INSERT OR REPLACE (full local-wins; small derived aggregates)."""
    tcols = _cols(con, table, "main")
    scols = set(_cols(con, table, "src"))
    missing = [c for c in tcols if c not in scols]
    if missing:
        raise SystemExit(f"ABORT: src.{table} missing columns present in target: {missing}")
    cl = ",".join(tcols)
    if mode == "COALESCE":
        pk = _pk_cols(con, table)
        nonpk = [c for c in tcols if c not in pk]
        if not pk or not nonpk:
            raise SystemExit(f"ABORT: {table} has no usable PK / no non-PK columns for COALESCE upsert")
        sets = ", ".join(f"{c}=COALESCE(excluded.{c}, {c})" for c in nonpk)
        # `WHERE 1` terminates the SELECT so the parser doesn't bind ON CONFLICT to it
        # (the documented INSERT...SELECT upsert disambiguation).
        con.execute(f"INSERT INTO main.{table} ({cl}) SELECT {cl} FROM src.{table} WHERE 1 "
                    f"ON CONFLICT({','.join(pk)}) DO UPDATE SET {sets}")
    else:
        con.execute(f"INSERT OR {mode} INTO main.{table} ({cl}) SELECT {cl} FROM src.{table}")


def _convergent_report(con):
    """Per-column mismatch tally over match_proposals rows shared by PK (case cols
    only). 0 across the board = the convergent invariant holds. A volatile column
    like generated_at lighting up is informational, not a stamp risk."""
    noncmp = [c for c in CASE_COLUMNS if c not in PK_COLUMNS]
    join = ("src.match_proposals s JOIN main.match_proposals m "
            "ON s.orphan_content_id=m.orphan_content_id "
            "AND s.candidate_media_id=m.candidate_media_id")
    shared = con.execute(f"SELECT COUNT(*) FROM {join}").fetchone()[0]
    per_col = {}
    for c in noncmp:
        n = con.execute(f"SELECT COUNT(*) FROM {join} WHERE s.{c} IS NOT m.{c}").fetchone()[0]
        if n:
            per_col[c] = n
    where_any = " OR ".join(f"s.{c} IS NOT m.{c}" for c in noncmp)
    any_diff = con.execute(f"SELECT COUNT(*) FROM {join} WHERE {where_any}").fetchone()[0]
    samples = [dict(r) for r in con.execute(
        f"SELECT s.orphan_content_id, s.candidate_media_id FROM {join} WHERE {where_any} LIMIT 8")]
    return {"shared_rows": shared, "rows_with_any_diff": any_diff,
            "per_column": per_col, "samples": samples}


def apply(source: str, target: str, commit: bool = False) -> dict:
    con = sqlite3.connect(target, uri=True)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA busy_timeout=5000")
    con.execute("PRAGMA foreign_keys=OFF")          # REPLACE must not cascade-delete
    # source ATTACHed READ-ONLY (immutable) — the merge only ever SELECTs from it.
    con.execute(f"ATTACH DATABASE 'file:{Path(source).resolve()}?immutable=1' AS src")
    _preflight(con)

    snap = lambda: {t: _count(con, t) for t in ALL_TABLES}
    con.execute("BEGIN IMMEDIATE")
    before = snap()
    before_stamps, before_fb, before_fbcls = _stamps(con), _fb_rows(con), _fb_classified(con)

    # 1) match_proposals — additive case insert (stamps never named) -------------
    cl = ",".join(CASE_COLUMNS)
    con.execute(f"INSERT OR IGNORE INTO main.match_proposals ({cl}) "
                f"SELECT {cl} FROM src.match_proposals")
    convergent = _convergent_report(con)            # shared rows unchanged by IGNORE
    # 2) entity tables — COALESCE-preserve upsert (local-wins, never null a hosted value)
    for t in ENTITY_TABLES:
        _merge_entity(con, t, "COALESCE")
    # 3) post_metrics — append-only ---------------------------------------------
    for t in APPEND_TABLES:
        _merge_entity(con, t, "IGNORE")
    # 4) pipeline_funnel — replace ----------------------------------------------
    for t in REPLACE_TABLES:
        _merge_entity(con, t, "REPLACE")

    after = snap()
    after_stamps, after_fb, after_fbcls = _stamps(con), _fb_rows(con), _fb_classified(con)
    before_ig = before["match_proposals"] - before_fb
    after_ig = after["match_proposals"] - after_fb

    assertions = {
        "stamps_unchanged": (before_stamps == after_stamps, before_stamps, after_stamps),
        "ig_cases_unchanged": (before_ig == after_ig, before_ig, after_ig),
        "fb_rows_added": (after_fb - before_fb),
        "no_table_decreased": ({t: (before[t], after[t]) for t in ALL_TABLES if after[t] < before[t]} or "ok"),
        "fb_classified": (before_fbcls, after_fbcls),
        "convergent_clean": (convergent["rows_with_any_diff"] == 0, convergent["rows_with_any_diff"]),
    }

    report = {"source": source, "target": target, "committed": commit,
              "before": before, "after": after,
              "stamps": {"before": before_stamps, "after": after_stamps},
              "fb_rows": {"before": before_fb, "after": after_fb},
              "ig_rows": {"before": before_ig, "after": after_ig},
              "fb_classified": {"before": before_fbcls, "after": after_fbcls},
              "convergent": convergent, "assertions": assertions}

    if commit:
        con.execute("COMMIT")
        con.execute("PRAGMA wal_checkpoint(TRUNCATE)")   # fold wal into the file for clean inspection
    else:
        con.execute("ROLLBACK")
    con.execute("DETACH DATABASE src")
    con.close()
    return report


def _print(rep: dict) -> None:
    print(f"\n=== merge_sync {'COMMIT' if rep['committed'] else 'DRY-RUN (rolled back)'} ===")
    print(f"source: {rep['source']}\ntarget: {rep['target']}\n")
    print(f"{'table':<18}{'before':>12}{'after':>12}{'delta':>10}")
    for t, b in rep["before"].items():
        a = rep["after"][t]
        print(f"{t:<18}{b:>12}{a:>12}{a-b:>+10}")
    print(f"\nstamps (accepted_at): {rep['stamps']['before']} -> {rep['stamps']['after']}")
    print(f"FB match rows       : {rep['fb_rows']['before']} -> {rep['fb_rows']['after']}")
    print(f"IG match rows       : {rep['ig_rows']['before']} -> {rep['ig_rows']['after']}")
    print(f"FB-classified content: {rep['fb_classified']['before']} -> {rep['fb_classified']['after']}")
    cv = rep["convergent"]
    print(f"\nconvergent (match_proposals shared rows): {cv['shared_rows']} shared, "
          f"{cv['rows_with_any_diff']} with any case-col diff")
    if cv["per_column"]:
        print(f"  per-column diffs: {cv['per_column']}")
        print(f"  samples: {cv['samples']}")
    print("\nassertions:")
    for k, v in rep["assertions"].items():
        print(f"  {k}: {v}")


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if len(argv) < 3 or argv[0] != "apply":
        print(__doc__)
        return 2
    commit = "--commit" in argv
    as_json = "--json" in argv
    paths = [a for a in argv[1:] if not a.startswith("-")]
    source, target = paths[0], paths[1]
    for p in (source, target):
        if not Path(p).is_file():
            raise SystemExit(f"ABORT: not a file: {p}")
    if Path(source).resolve() == Path(target).resolve():
        raise SystemExit("ABORT: source and target are the same file")
    rep = apply(source, target, commit=commit)
    if as_json:
        print(json.dumps(rep, indent=1, default=str))
    else:
        _print(rep)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

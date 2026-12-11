"""Tests for ingest/trend_corpus.py — the idempotent sync-step writer (Slice 4).

Temp DB + a tiny synthetic transcript index. Pins: matching landed trend_report_items
into trend_corpus_matches (right grain + tiers + evidence JSON), idempotent re-runs,
per-report_date supersede (a dropped trend loses its stale match), graceful empty no-op,
dry-run writes nothing, and the TREND_CORPUS_MATCH_ENABLED flag.

No network. Run: ./.venv/bin/python tests/ingest/test_trend_corpus.py
"""
from __future__ import annotations

import gzip
import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

_TMP = Path(tempfile.mkdtemp())
os.environ["ATTRIBUTION_DB_PATH"] = str(_TMP / "tc.db")
# synthetic frozen index for the matcher
IDX = _TMP / "idx"
IDX.mkdir()
os.environ["TITLE_INDEX_DIR"] = str(IDX)
os.environ["TREND_CORPUS_INDEX_DB"] = str(_TMP / "cache.db")

from db import db  # noqa: E402
from ingest import trend_corpus  # noqa: E402

FAILURES = []


def check(name, got, want):
    if got != want:
        FAILURES.append(f"{name}: got {got!r}, want {want!r}")


def check_true(name, cond, note=""):
    if not cond:
        FAILURES.append(f"{name}: {note}")


def q(sql, *params):
    conn = db.get_connection()
    try:
        return conn.execute(sql, params).fetchall()
    finally:
        conn.close()


def _build_synth_index():
    videos = [["vTA", "My World Cup Soccer Recap", "20221201"]]
    passages = [["vTA", 12, "the world cup soccer final was unbelievable"]]
    with gzip.open(IDX / "videos.jsonl.gz", "wt", encoding="utf-8") as f:
        for v in videos:
            f.write(json.dumps(v) + "\n")
    with gzip.open(IDX / "passages.jsonl.gz", "wt", encoding="utf-8") as f:
        for p in passages:
            f.write(json.dumps(p) + "\n")
    (IDX / "index_meta.json").write_text(json.dumps({"index_version": 1}))


def _seed_report(report_date, items):
    conn = db.get_connection()
    try:
        conn.execute(
            """INSERT OR REPLACE INTO trend_reports
               (report_date, schema_version, quiet_day, briefs_count, trends_count, ingested_at)
               VALUES (?,1,0,0,?,datetime('now'))""", (report_date, len(items)))
        conn.execute("DELETE FROM trend_report_items WHERE report_date=?", (report_date,))
        for tid, name in items:
            conn.execute(
                """INSERT INTO trend_report_items (report_date, trend_id, kind, trend_name)
                   VALUES (?,?,'trend',?)""", (report_date, tid, name))
        conn.commit()
    finally:
        conn.close()


def main() -> int:
    db.init_db()
    _build_synth_index()

    # a content hook for the published-packaging leg
    conn = db.get_connection()
    conn.execute("""INSERT INTO content (content_id, title, clickup_task_id, clickup_url, platform)
                    VALUES ('c1','World Cup reel','T1','https://app.clickup.com/t/T1','instagram')""")
    conn.commit()
    conn.close()

    # two report days; wc continues across both (day-over-day), plus an abstain + a no-anchor
    _seed_report("2026-07-10", [("wc", "World Cup soccer"),
                                ("xyz", "Nonexistent Topic Xyz"),
                                ("bare", "#zz")])
    _seed_report("2026-07-11", [("wc", "World Cup soccer")])

    # -- dry-run writes nothing ---------------------------------------------- #
    rc = trend_corpus.run(dry_run=True)
    check("dry-run rc", rc, 0)
    check("dry-run wrote nothing", q("SELECT COUNT(*) FROM trend_corpus_matches")[0][0], 0)

    # -- real run ------------------------------------------------------------ #
    rc = trend_corpus.run()
    check("run rc", rc, 0)
    check("rows written (3 + 1)", q("SELECT COUNT(*) FROM trend_corpus_matches")[0][0], 4)

    wc = q("""SELECT tier, claim, evidence, coverage_through FROM trend_corpus_matches
              WHERE report_date='2026-07-10' AND trend_id='wc'""")[0]
    check("wc tier A", wc[0], "A")
    check_true("wc claim on Founder's channel", "on founder's channel" in (wc[1] or "").lower())
    check_true("wc claim not 'Founder said'", "founder said" not in (wc[1] or "").lower())
    check("wc coverage_through", wc[3], "2026-03-31")
    ev = json.loads(wc[2])
    check_true("wc evidence has channel_material", len(ev["channel_material"]) >= 1)
    check_true("wc evidence has published_packaging (c1)",
               any(p["content_id"] == "c1" for p in ev["published_packaging"]))
    check_true("wc evidence upload_date present", ev["channel_material"][0]["upload_date"] == "20221201")

    xyz = q("SELECT tier, abstain_reason FROM trend_corpus_matches WHERE trend_id='xyz'")[0]
    check("xyz abstain", xyz[0], "abstain")
    check("xyz reason no_evidence", xyz[1], "no_evidence")
    bare = q("SELECT tier, abstain_reason FROM trend_corpus_matches WHERE trend_id='bare'")[0]
    check("bare abstain no_anchor", (bare[0], bare[1]), ("abstain", "no_anchor"))

    # continuity: wc exists on both dates
    check("wc on both dates", q("SELECT COUNT(*) FROM trend_corpus_matches WHERE trend_id='wc'")[0][0], 2)

    # -- idempotent: re-run -> identical row count, no dupes ------------------ #
    trend_corpus.run()
    check("idempotent row count", q("SELECT COUNT(*) FROM trend_corpus_matches")[0][0], 4)
    check("idempotent PK unique",
          q("""SELECT COUNT(*) FROM (SELECT report_date, trend_id FROM trend_corpus_matches
               GROUP BY report_date, trend_id HAVING COUNT(*) > 1)""")[0][0], 0)

    # -- supersede: 2026-07-10 re-uploaded with only wc -> xyz/bare matches gone #
    _seed_report("2026-07-10", [("wc", "World Cup soccer")])
    trend_corpus.run(report_date="2026-07-10")
    check("supersede: 07-10 now 1 row",
          q("SELECT COUNT(*) FROM trend_corpus_matches WHERE report_date='2026-07-10'")[0][0], 1)
    check("supersede: stale xyz removed",
          q("SELECT COUNT(*) FROM trend_corpus_matches WHERE trend_id='xyz'")[0][0], 0)
    check("supersede: other date untouched",
          q("SELECT COUNT(*) FROM trend_corpus_matches WHERE report_date='2026-07-11'")[0][0], 1)

    # -- graceful: no items for a date -> clean no-op ------------------------ #
    check("empty date no-op rc", trend_corpus.run(report_date="2099-01-01"), 0)

    # -- flag gate ----------------------------------------------------------- #
    os.environ.pop("TREND_CORPUS_MATCH_ENABLED", None)
    check_true("flag off by default", not trend_corpus.enabled())
    os.environ["TREND_CORPUS_MATCH_ENABLED"] = "true"
    check_true("flag on when set", trend_corpus.enabled())
    os.environ.pop("TREND_CORPUS_MATCH_ENABLED", None)

    if FAILURES:
        print(f"FAIL ({len(FAILURES)}):")
        for f in FAILURES:
            print("  -", f)
        return 1
    print("OK — sync-step write, tiers, evidence JSON, idempotency, supersede, graceful no-op, flag")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

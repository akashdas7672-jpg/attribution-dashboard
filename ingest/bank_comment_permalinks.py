"""Bank Sprout-gated comment-found published permalinks as ClickUp posts (Approach A).

WRITES ONLY to the local attribution.db (never to ClickUp/Drive/Sprout). Each banked row is
a permalink BRIDGE: content_id = the credited ClickUp ticket, permalink = the comment URL,
permalink_source = 'comment' (the low-confidence marker), source = 'clickup', no metrics.
The existing matcher (post_key join) then lights up coverage automatically — no rebuild.

Rules enforced at WRITE time (belt-and-suspenders with the dry-run report):
  • Sprout-gated  — bank only if post_key matches a metric-bearing Sprout post.
  • Field wins    — skip if the ticket already has a field Live-Link post.
  • Cross-ticket  — skip if this post_key is already on a DIFFERENT ticket (never auto-credit
                    two editors for one post).
  • Idempotent    — deterministic post_id 'clickup:<task_id>:<post_key>' -> UPSERT.

Usage:
  ./.venv/bin/python -m ingest.bank_comment_permalinks            # dry-run (no write)
  ./.venv/bin/python -m ingest.bank_comment_permalinks --commit   # write (backs up first)
"""

from __future__ import annotations

import argparse
import json
import shutil
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from web.api import post_key  # noqa: E402
from db import db  # noqa: E402

_PLATFORM = {"ig": "instagram", "yt": "youtube", "tt": "tiktok", "x": "x", "th": "threads",
             "fb": "facebook"}  # fb:p:/fb:v: keys (numeric FB shapes) — split(":")[0] is "fb"
REPORT = ROOT / "scripts" / "out" / "comment_permalink_dryrun.json"


def sprout_post_keys(conn) -> set:
    """Every post_key of a metric-bearing Sprout post — the Approach-A gate."""
    keys = set()
    for (pl,) in conn.execute(
        "SELECT sp.permalink FROM posts sp JOIN v_post_metrics_latest m ON m.post_id = sp.post_id "
        "WHERE sp.permalink IS NOT NULL"
    ):
        k = post_key(pl)
        if k:
            keys.add(k)
    return keys


def _ticket_content_id(conn, task_id):
    """The content row to attach the banked post to — prefer the clickup:<task_id> ticket
    row, else any content carrying this clickup_task_id (the matcher bridges siblings)."""
    row = conn.execute(
        "SELECT content_id FROM content WHERE clickup_task_id = ? "
        "ORDER BY (content_id = 'clickup:' || ?) DESC, content_id LIMIT 1",
        (task_id, task_id),
    ).fetchone()
    return row[0] if row else None


def _has_field_live_link(conn, task_id) -> bool:
    """A non-comment clickup post with a permalink on this ticket == a field Live Link (wins)."""
    return conn.execute(
        "SELECT 1 FROM posts p JOIN content c ON c.content_id = p.content_id "
        "WHERE c.clickup_task_id = ? AND p.source = 'clickup' AND p.permalink IS NOT NULL "
        "AND COALESCE(p.permalink_source, '') <> 'comment' LIMIT 1",
        (task_id,),
    ).fetchone() is not None


def _postkey_on_other_ticket(conn, task_id, pk) -> bool:
    """Is this post_key already on a DIFFERENT ticket's clickup post? -> ambiguous, abstain."""
    for (_other, pl) in conn.execute(
        "SELECT c.clickup_task_id, p.permalink FROM posts p JOIN content c ON c.content_id = p.content_id "
        "WHERE p.source = 'clickup' AND p.permalink IS NOT NULL AND c.clickup_task_id IS NOT NULL "
        "AND c.clickup_task_id <> ?",
        (task_id,),
    ):
        if post_key(pl) == pk:
            return True
    return False


def bank_candidates(conn, candidates, *, commit: bool) -> dict:
    """Apply the Approach-A rules to each {task_id, post_key, permalink} candidate and (when
    commit) UPSERT a comment-sourced bridge post. Returns stats + the banked rows."""
    sk = sprout_post_keys(conn)
    stats: Counter = Counter()
    banked = []
    for cand in candidates:
        task_id, pk, permalink = cand["task_id"], cand["post_key"], cand["permalink"]
        if pk not in sk:
            stats["skip_no_sprout"] += 1
            continue
        cid = _ticket_content_id(conn, task_id)
        if not cid:
            stats["skip_no_content"] += 1
            continue
        if _has_field_live_link(conn, task_id):
            stats["skip_field_wins"] += 1
            continue
        if _postkey_on_other_ticket(conn, task_id, pk):
            stats["skip_ambiguous"] += 1
            continue
        platform = _PLATFORM.get(pk.split(":")[0])
        post_id = f"clickup:{task_id}:{pk}"
        existed = conn.execute("SELECT 1 FROM posts WHERE post_id = ?", (post_id,)).fetchone() is not None
        if commit:
            conn.execute(
                "INSERT INTO posts(post_id, content_id, platform, permalink, permalink_source, source) "
                "VALUES(?,?,?,?, 'comment', 'clickup') "
                "ON CONFLICT(post_id) DO UPDATE SET content_id = excluded.content_id, "
                "platform = excluded.platform, permalink = excluded.permalink, "
                "permalink_source = excluded.permalink_source, source = excluded.source",
                (post_id, cid, platform, permalink),
            )
        stats["updated" if existed else "banked"] += 1
        banked.append({"post_id": post_id, "content_id": cid, "platform": platform,
                       "permalink": permalink, "post_key": pk})
    if commit:
        conn.commit()
    return {"stats": dict(stats), "banked": banked}


def approach_a_candidates(report_path: Path) -> list[dict]:
    """The clean, Sprout-matching, non-ambiguous, credited, non-field candidates (Approach A)."""
    d = json.loads(Path(report_path).read_text())
    seen, out = set(), []
    for c in d["all_candidates"]:
        if not (c["credited"] and not c["already_field_linked"]
                and not c["ambiguous_cross_ticket"] and c["would_match_sprout"]):
            continue
        key = (c["task_id"], c["post_key"])
        if key in seen:
            continue
        seen.add(key)
        out.append({"task_id": c["task_id"], "post_key": c["post_key"], "permalink": c["permalink"]})
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--commit", action="store_true", help="write to the DB (default: dry-run, no write)")
    ap.add_argument("--report", default=str(REPORT))
    args = ap.parse_args()

    cands = approach_a_candidates(Path(args.report))
    print(f"Approach-A candidates in report: {len(cands)}")
    db.init_db()  # idempotent — ensures the permalink_source column exists

    if args.commit:
        src = db.get_db_path()
        bak = src.with_suffix(src.suffix + ".pre-comment-bank.bak")
        shutil.copy2(src, bak)
        print(f"backed up DB -> {bak}")

    conn = db.get_connection()
    try:
        result = bank_candidates(conn, cands, commit=args.commit)
    finally:
        conn.close()

    print(("COMMITTED" if args.commit else "DRY-RUN (no write)") + " — stats:", result["stats"])
    for b in result["banked"]:
        print(f"  {b['post_id']:48} {b['post_key']:24} -> {b['content_id']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

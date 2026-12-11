"""READ-ONLY dry-run for #3 — bank comment-found PUBLISHED permalinks as posts.

This WRITES NOTHING to the DB or to ClickUp. It reads:
  - attribution.db (mode=ro): the Sprout post_key universe, existing field Live Links,
    editor credits, and which content is currently needs-link.
  - ClickUp comments (read-only GET /task/{id}/comment) for the scanned content tickets.

It produces the deciding numbers + a candidate report (console + scripts/out/*.json):
  • candidates: (ticket, permalink, post_key, would_match_sprout)
  • projected coverage lift — Approach A (Sprout-gated) vs Approach C (all post_key-able)
  • the A-vs-C number: post_key-able comment URLs that do NOT match any Sprout post
  • cross-ticket duplicate permalinks (abstained — flagged for human resolution)

Hard rules honored:
  • field/assignee Live Links WIN — tickets that already have a field Live Link are
    excluded from comment-banking entirely (no override).
  • post_key is the abstain gate — no fuzzy matching; FB/LinkedIn and any non-extractable
    URL abstain (return None) and are never banked.
  • same permalink across >1 ticket -> ABSTAIN (bank none), flagged ambiguous.

Run:
  ./.venv/bin/python scripts/comment_permalink_dryrun.py --limit 40     # quick probe
  ./.venv/bin/python scripts/comment_permalink_dryrun.py --tasks all    # full scan
"""

from __future__ import annotations

import argparse
import json
import re
import sqlite3
import sys
import time
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from dotenv import load_dotenv  # noqa: E402

load_dotenv()

from web.api import post_key  # noqa: E402  (the SAME abstain gate the matcher uses)
from ingest.clickup import ClickUpClient, load_config  # noqa: E402

DB = ROOT / "attribution.db"

# ---- URL extraction from one ClickUp comment -------------------------------- #
# Social hosts whose post URLs post_key() can key (FB/LinkedIn included so we can
# SEE them abstain in the report, not silently drop them). Scheme optional — ClickUp
# comment_text often stores links scheme-stripped.
_URL_RE = re.compile(
    r"(?:https?://)?(?:www\.|m\.)?"
    r"(?:instagram\.com|tiktok\.com|youtube\.com|youtu\.be|twitter\.com|x\.com|"
    r"threads\.net|facebook\.com|fb\.watch|linkedin\.com)/[^\s)>\]\"'}]+",
    re.IGNORECASE,
)
_MENTION_KEYS = ("link_mention", "doc_mention", "bookmark")

# Hosts we'd PLAUSIBLY want as a published permalink. A None post_key on one of these is a
# meaningful abstain (FB/LinkedIn, or a malformed IG/YT link); a None on anything else
# (drive.google.com, artlist.io, docs…) is just an asset/reference link — not counted.
_SOCIAL_HOSTS = (
    "instagram.com", "tiktok.com", "youtube.com", "youtu.be", "twitter.com",
    "x.com", "threads.net", "facebook.com", "fb.watch", "linkedin.com",
)


def _host(url: str) -> str:
    from urllib.parse import urlparse
    h = urlparse(url).netloc.lower()
    for p in ("www.", "m.", "mobile."):
        if h.startswith(p):
            return h[len(p):]
    return h


def _norm(url: str) -> str:
    url = url.strip().rstrip(".,);]>\"'")
    if not re.match(r"^https?://", url, re.IGNORECASE):
        url = "https://" + url
    return url


def comment_urls(comment: dict) -> list[str]:
    """Every candidate URL in one comment: fragment mentions + attributes.link + text."""
    urls: list[str] = []
    for frag in comment.get("comment") or []:
        if not isinstance(frag, dict):
            continue
        for key in _MENTION_KEYS:
            m = frag.get(key)
            if isinstance(m, dict) and m.get("url"):
                urls.append(m["url"])
        link = (frag.get("attributes") or {}).get("link")
        if link:
            urls.append(link)
    urls += _URL_RE.findall(comment.get("comment_text") or "")
    return [_norm(u) for u in urls]


def post_keys_in_comments(comments: list[dict]) -> dict[str, dict]:
    """{post_key: {post_key,url,date,author}} — most-recent occurrence per key. Also tracks
    URLs on known social hosts that ABSTAIN (post_key None) for the report's transparency."""
    found: dict[str, dict] = {}
    abstained: list[str] = []  # social-host URLs that abstained (FB/LinkedIn/malformed)
    for c in comments or []:
        date = int(c.get("date") or 0)
        user = c.get("user") or {}
        author = user.get("email") or user.get("username")
        for url in comment_urls(c):
            k = post_key(url)
            if k:  # post_key gate passed — a bankable published permalink
                prev = found.get(k)
                if prev is None or date > prev["date"]:
                    found[k] = {"post_key": k, "url": url, "date": date, "author": author}
            elif _host(url) in _SOCIAL_HOSTS:  # wanted but abstained (e.g. FB/LinkedIn)
                abstained.append(url)
            # else: drive/artlist/docs/etc — an asset link, not a publish; ignore.
    found["__abstained__"] = abstained  # sentinel; stripped before use
    return found


# ---- DB precompute (read-only) ---------------------------------------------- #
def load_db() -> dict:
    c = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    c.row_factory = sqlite3.Row

    sprout_keys: set[str] = set()
    for (pl,) in c.execute(
        "SELECT sp.permalink FROM posts sp JOIN v_post_metrics_latest m ON m.post_id = sp.post_id "
        "WHERE sp.permalink IS NOT NULL"
    ):
        k = post_key(pl)
        if k:
            sprout_keys.add(k)

    # Tasks that already have a field Live-Link post (rule #1 winners).
    field_linked_tasks: set[str] = set()
    field_keys_by_task: dict[str, set[str]] = defaultdict(set)
    for r in c.execute(
        "SELECT ct.clickup_task_id AS task, p.permalink AS pl "
        "FROM posts p JOIN content ct ON ct.content_id = p.content_id "
        "WHERE p.source = 'clickup' AND p.permalink IS NOT NULL AND ct.clickup_task_id IS NOT NULL"
    ):
        field_linked_tasks.add(r["task"])
        k = post_key(r["pl"])
        if k:
            field_keys_by_task[r["task"]].add(k)

    # Editor-credited content per task + the crediting editors.
    task_content: dict[str, set[str]] = defaultdict(set)
    content_editors: dict[str, set[str]] = defaultdict(set)
    for r in c.execute(
        "SELECT DISTINCT ct.clickup_task_id AS task, cr.content_id AS cid, cr.person_id AS pid "
        "FROM credits cr JOIN content ct ON ct.content_id = cr.content_id "
        "WHERE LOWER(cr.role) = 'editor' AND ct.clickup_task_id IS NOT NULL"
    ):
        task_content[r["task"]].add(r["cid"])
        content_editors[r["cid"]].add(r["pid"])

    all_tasks = [r[0] for r in c.execute(
        "SELECT DISTINCT clickup_task_id FROM content WHERE clickup_task_id IS NOT NULL"
    )]
    c.close()

    already_linked_tasks = {t for t in field_linked_tasks if field_keys_by_task[t] & sprout_keys}
    return {
        "sprout_keys": sprout_keys,
        "field_linked_tasks": field_linked_tasks,
        "already_linked_tasks": already_linked_tasks,
        "task_content": task_content,
        "content_editors": content_editors,
        "all_tasks": all_tasks,
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--tasks", choices=["all", "credited"], default="all",
                    help="scan all content tickets (default) or only editor-credited ones")
    ap.add_argument("--limit", type=int, default=0, help="cap tasks scanned (0 = no cap; probe with e.g. 40)")
    ap.add_argument("--sleep", type=float, default=0.05, help="polite delay between comment calls (s)")
    args = ap.parse_args()

    db = load_db()
    cfg = load_config()
    client = ClickUpClient(cfg["token"])

    tasks = db["all_tasks"] if args.tasks == "all" else [t for t in db["all_tasks"] if t in db["task_content"]]
    if args.limit:
        tasks = tasks[: args.limit]

    sys.stderr.write(f"[dry-run] scanning {len(tasks)} ClickUp tickets' comments (read-only)…\n")
    per_task: dict[str, dict] = {}
    abstained_total = 0
    t0 = time.time()
    for i, tid in enumerate(tasks, 1):
        try:
            keys = post_keys_in_comments(client.get_task_comments(tid))
        except Exception as exc:  # noqa: BLE001
            sys.stderr.write(f"  ! {tid}: {type(exc).__name__}: {exc}\n")
            keys = {"__abstained__": []}
        abstained_total += len(keys.pop("__abstained__", []))
        per_task[tid] = keys
        if args.sleep:
            time.sleep(args.sleep)
        if i % 50 == 0:
            rate = i / max(time.time() - t0, 1e-9)
            sys.stderr.write(f"  …{i}/{len(tasks)} ({time.time()-t0:.0f}s, {rate:.1f}/s)\n")

    # cross-ticket duplicate detection
    key_tasks: dict[str, set[str]] = defaultdict(set)
    for tid, keys in per_task.items():
        for k in keys:
            key_tasks[k].add(tid)
    ambiguous_keys = {k for k, ts in key_tasks.items() if len(ts) > 1}

    candidates: list[dict] = []
    for tid, keys in per_task.items():
        for k, occ in keys.items():
            editors = sorted({pid for cid in db["task_content"].get(tid, ()) for pid in db["content_editors"].get(cid, ())})
            candidates.append({
                "task_id": tid,
                "post_key": k,
                "permalink": occ["url"],
                "would_match_sprout": k in db["sprout_keys"],
                "credited": tid in db["task_content"],
                "already_field_linked": tid in db["field_linked_tasks"],
                "already_linked": tid in db["already_linked_tasks"],
                "ambiguous_cross_ticket": k in ambiguous_keys,
                "editors": editors,
                "content_ids": sorted(db["task_content"].get(tid, ())),
                "comment_author": occ["author"],
            })

    # bankable (clean) = editor-credited, no field Live Link (rule #1), not ambiguous (rule #3)
    def clean(cd: dict) -> bool:
        return cd["credited"] and not cd["already_field_linked"] and not cd["ambiguous_cross_ticket"]

    clean_cands = [cd for cd in candidates if clean(cd)]
    clean_match = [cd for cd in clean_cands if cd["would_match_sprout"]]      # Approach A
    clean_nomatch = [cd for cd in clean_cands if not cd["would_match_sprout"]]  # Approach C only

    lift_content_A = {cid for cd in clean_match for cid in cd["content_ids"]}
    lift_editors_A = {pid for cd in clean_match for pid in cd["editors"]}
    lift_content_C_extra = {cid for cd in clean_nomatch for cid in cd["content_ids"]} - lift_content_A

    pk_able = {(cd["task_id"], cd["post_key"]) for cd in candidates}
    pk_able_clean = {(cd["task_id"], cd["post_key"]) for cd in clean_cands}
    no_sprout_clean = {(cd["task_id"], cd["post_key"]) for cd in clean_nomatch}

    summary = {
        "scanned_tickets": len(tasks),
        "tickets_with_any_post_key_url": sum(1 for v in per_task.values() if v),
        "post_key_able_urls_total": len(pk_able),
        "post_key_able_urls_on_bankable_tickets": len(pk_able_clean),
        "social_urls_that_abstained": abstained_total,
        "cross_ticket_duplicate_permalinks": len(ambiguous_keys),
        "approach_A_sprout_gated": {
            "bankable_candidates": len(clean_match),
            "content_items_newly_linked": len(lift_content_A),
            "editors_gaining_a_link": len(lift_editors_A),
        },
        "approach_C_all_post_key_able": {
            "additional_candidates_no_sprout_match_yet": len(clean_nomatch),
            "extra_content_items_pending_sprout": len(lift_content_C_extra),
        },
        "A_vs_C_DECIDING_NUMBER__post_key_able_comment_urls_NOT_matching_sprout": len(no_sprout_clean),
    }

    out_dir = ROOT / "scripts" / "out"
    out_dir.mkdir(exist_ok=True)
    report = {
        "summary": summary,
        "ambiguous_cross_ticket_permalinks": [
            {"post_key": k, "tickets": sorted(key_tasks[k])} for k in sorted(ambiguous_keys)
        ],
        "candidates_sample": sorted(clean_cands, key=lambda c: (not c["would_match_sprout"], c["task_id"]))[:60],
        "all_candidates": candidates,
    }
    (out_dir / "comment_permalink_dryrun.json").write_text(json.dumps(report, indent=2, ensure_ascii=False))

    # console summary
    print("\n" + "=" * 74)
    print("DRY-RUN — comment-found published permalinks (READ-ONLY, no DB writes)")
    print("=" * 74)
    for k, v in summary.items():
        if isinstance(v, dict):
            print(f"{k}:")
            for kk, vv in v.items():
                print(f"    {kk:42} {vv}")
        else:
            print(f"  {k:54} {v}")
    print("\n— sample clean candidates (ticket, post_key, would_match_sprout, permalink) —")
    for cd in report["candidates_sample"][:25]:
        print(f"  {cd['task_id']:12} {cd['post_key']:26} match={str(cd['would_match_sprout']):5} {cd['permalink'][:60]}")
    if ambiguous_keys:
        print(f"\n— {len(ambiguous_keys)} ambiguous (same permalink across >1 ticket) → ABSTAINED —")
        for k in list(sorted(ambiguous_keys))[:12]:
            print(f"  {k:26} tickets={sorted(key_tasks[k])}")
    print(f"\nfull report: {out_dir / 'comment_permalink_dryrun.json'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

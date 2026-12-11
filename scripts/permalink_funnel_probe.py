"""READ-ONLY published-permalink funnel over main-pipeline (ClickUp) tickets.

GET-only against ClickUp; reads Sprout permalinks from attribution.db (mode=ro). No
writes. Funnel per the ask:
  (1) Live Link field populated?
  (2) if not -> a per-post permalink in Platform field / description / comments?
  (3) does any found permalink match a Sprout post?
Plus a breakdown of WHERE the usable links live.

Phase 1 streams every in-scope ticket once (no per-ticket calls) for status + Live Link
+ Platform field + description. Phase 2 fetches comments ONLY for complete-but-no-Live-Link
tickets (the small subset). Phase 3 matches found permalinks to Sprout locally.

Run: ./.venv/bin/python scripts/permalink_funnel_probe.py
"""
from __future__ import annotations

import re
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from ingest import clickup  # noqa: E402
from db import db  # noqa: E402
from web.api import post_key  # noqa: E402  (Tier 3 now matches on the (platform, post_id) key)

PUBLISHED_RE = re.compile(
    r"https?://(?:www\.)?(?:instagram\.com|youtube\.com|youtu\.be|tiktok\.com|"
    r"facebook\.com|fb\.watch|twitter\.com|x\.com|linkedin\.com|threads\.net|"
    r"pinterest\.com|snapchat\.com)/[^\s)>\]\"'<]+",
    re.IGNORECASE,
)
FIELD_PLATFORM = "96205876-5a6c-a7cf-f00d-796c25410335"  # dropdown (confirmed), not a URL
COMPLETE_STATUSES = {"complete"}  # the published universe (Live Link populated here)


def published_urls(text):
    return PUBLISHED_RE.findall(text or "")


def task_description(task):
    return "\n".join(p for p in (
        task.get("markdown_description") or "", task.get("text_content") or "",
        task.get("description") or "",
    ) if p)


def comment_all_text(comment):
    parts = [comment.get("comment_text") or ""]
    for frag in comment.get("comment") or []:
        if not isinstance(frag, dict):
            continue
        parts.append(frag.get("text") or "")
        for key in ("link_mention", "doc_mention", "bookmark"):
            m = frag.get(key)
            if isinstance(m, dict) and m.get("url"):
                parts.append(m["url"])
        link = (frag.get("attributes") or {}).get("link")
        if link:
            parts.append(link)
    return " ".join(p for p in parts if p)


def norm(u):
    if not u:
        return None
    u = u.strip()
    for p in ("https://www.", "http://www.", "https://", "http://"):
        if u.lower().startswith(p):
            u = u[len(p):]
            break
    return u.rstrip("/")


def main():
    cfg = clickup.load_config()
    client = clickup.ClickUpClient(cfg["token"])
    by_id, by_name = clickup.build_platform_maps(client.list_lists(cfg["folder_id"]))
    scope = [clickup.PARENT_EVENTS_LIST_ID] + list(by_id.keys())

    # Sprout posts reduced to (platform, post_id) keys for Tier 3 (the new matcher).
    sconn = sqlite3.connect(f"file:{db.get_db_path()}?mode=ro", uri=True)
    sprout = {post_key(r[0]) for r in sconn.execute(
        "SELECT permalink FROM posts WHERE source='sprout' AND permalink IS NOT NULL")} - {None}
    sconn.close()

    # ---- Phase 1: stream once, no per-ticket calls -------------------------- #
    status_dist, recs = {}, []
    for task in client.iter_team_tasks(cfg["workspace_id"], scope):
        if clickup.should_skip_task(task.get("name")):
            continue
        if not clickup.task_platforms(task, by_id, by_name):
            continue
        st = (task.get("status") or {}).get("status") if isinstance(task.get("status"), dict) else None
        status_dist[st] = status_dist.get(st, 0) + 1
        live = clickup.text_field(task, clickup.FIELD_LIVE_LINK)
        plat_raw = clickup.text_field(task, FIELD_PLATFORM)
        recs.append({
            "id": str(task.get("id")), "status": st, "live": live,
            "plat_field_url": bool(published_urls(plat_raw or "")),
            "desc_pub": published_urls(task_description(task)),
        })

    complete = [r for r in recs if r["status"] in COMPLETE_STATUSES]
    live_by_status = {}
    for r in recs:
        if r["live"]:
            live_by_status[r["status"]] = live_by_status.get(r["status"], 0) + 1

    # ---- Phase 2: comments ONLY for complete-but-no-Live-Link --------------- #
    need_comments = [r for r in complete if not r["live"]]
    print(f"Phase 2: scanning comments on {len(need_comments)} complete-but-no-Live-Link tickets…", file=sys.stderr)
    for i, r in enumerate(need_comments, 1):
        urls = set()
        for cm in client.get_task_comments(r["id"]):
            urls |= set(published_urls(comment_all_text(cm)))
        r["comment_pub"] = sorted(urls)
        if i % 50 == 0:
            print(f"  …{i}/{len(need_comments)}", file=sys.stderr)

    # ---- Phase 3: classify each complete ticket's usable permalink ---------- #
    def usable(r):
        # priority: Live Link field > description > comment ; Platform field never has URLs
        if r["live"]:
            return "live_link", r["live"]
        if r.get("desc_pub"):
            return "description", r["desc_pub"][0]
        if r.get("plat_field_url"):
            return "platform_field", None
        if r.get("comment_pub"):
            return "comment", r["comment_pub"][0]
        return "nowhere", None

    where = {"live_link": 0, "description": 0, "comment": 0, "platform_field": 0, "nowhere": 0}
    t1 = t2 = t3 = 0
    t3_by_src = {"live_link": 0, "description": 0, "comment": 0}
    for r in complete:
        src, url = usable(r)
        where[src] += 1
        if src == "live_link":
            t1 += 1
        elif src in ("description", "comment", "platform_field"):
            t2 += 1
        if url and post_key(url) in sprout:
            t3 += 1
            t3_by_src[src] = t3_by_src.get(src, 0) + 1

    print("\n" + "=" * 68)
    print("MAIN-PIPELINE PERMALINK FUNNEL")
    print("=" * 68)
    print(f"in-scope main-pipeline tickets (all statuses) : {len(recs)}")
    print(f"  status distribution: {dict(sorted(status_dist.items(), key=lambda x:-x[1]))}")
    print(f"  Live Link populated, by status: {live_by_status}")
    print(f"\nUNIVERSE = complete tickets                    : {len(complete)}")
    print(f"  TIER 1  Live Link field populated            : {t1}")
    print(f"  TIER 2  no Live Link, permalink found elsewhere: {t2}")
    print(f"            (description / comment / platform-field)")
    print(f"  ——       neither (no usable permalink)        : {where['nowhere']}")
    print(f"  TIER 3  a found permalink MATCHES a Sprout post: {t3}   (post-id key match)")
    print(f"            by source: {t3_by_src}")
    print("\nWHERE the usable per-post link actually lives (complete tickets):")
    for k in ("live_link", "platform_field", "description", "comment", "nowhere"):
        print(f"  {k:16}: {where[k]}")
    print("=" * 68)
    print(f"(distinct Sprout post-id keys available for matching: {len(sprout)})")


if __name__ == "__main__":
    main()

"""Seed + propose moment pairs (one-off, idempotent, re-runnable).

WRITES ONLY to the local attribution.db (never to ClickUp/Drive/Sprout/any
external system): creates rows in `moment_pairs` — a NEW table; nothing else is
touched. Safe to re-run: every insert is OR IGNORE on the canonical
(post_a, post_b) key, so a second run inserts nothing and overwrites nothing —
in particular it can never resurrect or alter a human decision.

Two phases:
  1. SEEDS — db/seeds/moment_pairs_seed.json: 13 ticket-lineage pairs + 63
     transcript-confirmed TikTok pairs, loaded as decision='confirmed',
     decided_by='seed'. Measured truth, never re-adjudicated by hand.
  2. MACHINE PROPOSALS — trigram-Jaccard over normalised captions
     (byte-identical normalisation to the caption-join validation), cross-channel
     only, C2 disqualification (>10-post boilerplate keys out, <25-char keys
     out), CAP strongest-first. Approved shape: top 400, effective floor ~0.91.
     No time-window narrowing — measured publish gaps have a 61-day median.

    .venv/bin/python scripts/moment_pairs_backfill.py [--db PATH] [--cap 400] [--dry-run]
"""
from __future__ import annotations

import argparse
import json
import re
import sqlite3
import sys
import unicodedata
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from db import db as dbmod  # noqa: E402

SEED_PATH = ROOT / "db" / "seeds" / "moment_pairs_seed.json"
CAP_DEFAULT = 400
MIN_KEY_CHARS = 25
MAX_POSTS_PER_KEY = 10   # kills exactly the 612-post YouTube boilerplate (measured)

URL_RE = re.compile(r"\S*https?://\S+|www\.\S+")
WS_RE = re.compile(r"\s+")


def norm(t: str | None) -> str:
    if not t:
        return ""
    t = unicodedata.normalize("NFKC", t).casefold()
    t = URL_RE.sub(" ", t)
    return WS_RE.sub(" ", t).strip()


def grams(s: str, n: int = 3) -> frozenset:
    return frozenset(s[i:i + n] for i in range(len(s) - n + 1)) if len(s) >= n else frozenset()


def jac(a: frozenset, b: frozenset) -> float:
    if not a or not b:
        return 0.0
    i = len(a & b)
    return i / (len(a) + len(b) - i)


def cohort(conn) -> list[dict]:
    rows = conn.execute("""
      SELECT p.post_id, p.platform, ct.title
      FROM posts p JOIN content ct ON ct.content_id = p.content_id AND ct.origin='sprout'
      WHERE p.source='sprout'
        AND LOWER(p.handle) IN ('founder prime','founder pr-i-me','founderhq','founderprime')
        AND (p.post_format LIKE '%REEL%' OR p.post_format LIKE '%SHORT%' OR p.post_format LIKE '%VIDEO%'
             OR UPPER(COALESCE(p.content_category,''))='VIDEO')
        AND COALESCE(p.post_format,'') NOT IN ('INSTAGRAM_STORY','TWITTER_REPLY','RETWEET_COMMENT','FACEBOOK_AD')
        AND p.platform IN ('youtube','instagram','facebook','tiktok','linkedin')
        AND ct.title IS NOT NULL
    """).fetchall()
    posts = [{"pid": r[0], "pl": r[1], "k": norm(r[2])} for r in rows]
    posts = [p for p in posts if len(p["k"]) >= MIN_KEY_CHARS]
    kcount: dict[str, int] = defaultdict(int)
    for p in posts:
        kcount[p["k"]] += 1
    posts = [p for p in posts if kcount[p["k"]] <= MAX_POSTS_PER_KEY]
    for p in posts:
        p["g"] = grams(p["k"])
    return posts


def proposals(posts: list[dict], cap: int) -> list[dict]:
    out = []
    n = len(posts)
    for i in range(n):
        A = posts[i]
        for j in range(i + 1, n):
            B = posts[j]
            if A["pl"] == B["pl"]:
                continue
            s = jac(A["g"], B["g"])
            if s >= 0.30:          # generous pool floor; the cap does the real work
                out.append({"a": A["pid"], "b": B["pid"], "s": s})
    # deterministic strongest-first: score desc, then canonical ids
    out.sort(key=lambda x: (-x["s"], x["a"], x["b"]))
    return out[:cap]


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--db", default=None, help="attribution.db path override")
    ap.add_argument("--cap", type=int, default=CAP_DEFAULT)
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    if args.db:
        import os
        os.environ["ATTRIBUTION_DB_PATH"] = args.db
    dbmod.init_db()                      # CREATE IF NOT EXISTS — idempotent
    conn = dbmod.get_connection()
    now = datetime.now(timezone.utc).isoformat()

    seeds = json.load(open(SEED_PATH))["pairs"]
    valid = {r[0] for r in conn.execute("SELECT post_id FROM posts")}
    missing = [s for s in seeds if s["post_a"] not in valid or s["post_b"] not in valid]
    if missing:
        print(f"WARNING: {len(missing)} seed pair(s) reference post_ids absent from this DB "
              f"— skipped, listed below (expected on partial/older copies):")
        for s in missing:
            print(f"  {s['post_a']} | {s['post_b']}")
    ins_seed = 0
    for s in seeds:
        if s in missing:
            continue
        if s["post_a"] == s["post_b"]:
            print(f"WARNING: self-pair skipped (a==b): {s['post_a']}")
            continue
        a, b = sorted((s["post_a"], s["post_b"]))
        if not args.dry_run:
            cur = conn.execute(
                """INSERT OR IGNORE INTO moment_pairs
                   (post_a, post_b, score, signals, provenance, decision,
                    decided_by, decided_at, created_at)
                   VALUES (?,?,NULL,?,?, 'confirmed', 'seed', ?, ?)""",
                (a, b, json.dumps(s["signals"]), s["provenance"], now, now))
            ins_seed += cur.rowcount
    print(f"seeds: {len(seeds)} in file, {ins_seed} inserted (rest already present/skipped)")

    posts = cohort(conn)
    print(f"cohort entering matching: {len(posts)}")
    props = proposals(posts, args.cap)
    print(f"machine proposals at cap {args.cap}: {len(props)} "
          f"(weakest score {props[-1]['s']:.3f})" if props else "no proposals")
    ins_m = 0
    for p in props:
        a, b = sorted((p["a"], p["b"]))
        if not args.dry_run:
            cur = conn.execute(
                """INSERT OR IGNORE INTO moment_pairs
                   (post_a, post_b, score, signals, provenance, decision,
                    decided_by, decided_at, created_at)
                   VALUES (?,?,?,?, 'machine', NULL, NULL, NULL, ?)""",
                (a, b, round(p["s"], 4), json.dumps(["caption_trigram"]), now))
            ins_m += cur.rowcount
    if not args.dry_run:
        conn.commit()
    n_all = conn.execute("SELECT COUNT(*) FROM moment_pairs").fetchone()[0]
    n_pend = conn.execute("SELECT COUNT(*) FROM moment_pairs WHERE decision IS NULL").fetchone()[0]
    n_conf = conn.execute("SELECT COUNT(*) FROM moment_pairs WHERE decision='confirmed'").fetchone()[0]
    print(f"machine proposals inserted: {ins_m}")
    print(f"table now: {n_all} rows | pending {n_pend} | confirmed {n_conf}")
    conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

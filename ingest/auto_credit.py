"""Automated editor credits for non-human entities — Larry & Perplexity Computers.

READ-ONLY against every external system. Reads our OWN posts table and writes only
local `people` + `credits`. No network. Runs as a sync step (web/syncjob.py) after
Sprout has populated posts, and is idempotent + DECLARATIVE: every run wipes the
prior `attribution_method='automated_rule'` credits and re-derives them from the
current rules, so the credit set always exactly reflects the rules (no stale rows,
no drift across re-runs).

The entities rank inline with human editors on the leaderboard but carry a visible
"automated" tag, driven by `people.is_automated=1` (set here; humans stay 0). The
credit's `attribution_method='automated_rule'` records the provenance (distinct from
assignee / ideator / asset_drop) and powers web/credit.py's 4th resolver tier.

Rules (credits from 2026-06-01 onward; one editor credit per matching sprout post —
content is 1:1 with the post for these accounts, so content-level credit == post-level):

  Larry:
    * Every Threads account EXCEPT founderhqarabic (covered by the Arabic rule below)
    * @TeamFounderHQ  (x.com/TeamFounderHQ) — ALL posts (any post_type: tweets/replies/QTs)
    * @founderhqtv    (x.com/founderhqtv)   — ALL posts (any post_type)
    * @founderhq TEXT-only ORIGINAL tweets — text-only, non-reply, non-retweet. The text-vs-video
      signal is scrape-derived (weekly CSV -> ingest/x_text_tweets -> x_text_tweets), joined by
      status id. Video/photo @founderhq tweets stay attributed as they are.
    * FV Arabic content — ALL of it, June-onward (all its platforms)

  Perplexity Computers + FVVE humans (PER POST, 2026-07-09 — replaces the old
  "FVVE FB in-feed -> Perplexity" channel rule, which miscredited ~19%):
    * from post_attribution (ingest/publer.py): signature -> Perplexity;
      mapped Publer seat -> the human who scheduled it ('publer_seat' method);
      unmapped/ambiguous/sync posts are SURFACED in the summary, never credited

FV Arabic is credited entirely to Larry from June onward (no date-split — the earlier
6/21 Marco->Larry boundary was arbitrary and misrepresented Marco). founderhqarabic on Threads
is therefore credited to Larry via the Arabic rule, so the Threads rule excludes it to keep
the rules disjoint — the net credit is Larry either way.

Account identity is anchored on the most STABLE key per platform (display-name handles
collide across pages): X by the permalink @handle; FB by page id; Threads/IG/YT by the
verified handle. Anchors confirmed against live data 2026-06-29 (each matches exactly the
intended account; see docs/LARRY-ATTRIBUTION.md).

NOTE: the @founderhq X text-only rule (once PARKED — Sprout exposes no media field for X) now reads
A.I.R.'s own media class, carried into posts.content_category by ingest/air_replica. The weekly
OpenClaw/yt-dlp scrape CSV that used to supply it is RETIRED (2026-09-26): A.I.R. has the signal
natively, all-time, with no scrape. A post A.I.R. has not classified credits nothing (graceful).
See docs/LARRY-ATTRIBUTION.md.

Usage:
  python -m ingest.auto_credit --dry-run     # print what WOULD be credited, write nothing
  python -m ingest.auto_credit               # write people + credits
"""
from __future__ import annotations

import argparse
import sys
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from db import db  # noqa: E402

# --- crediting window ------------------------------------------------------ #
CREDIT_START = "2026-06-01"   # global floor: credits apply June-onward only

# --- entities -------------------------------------------------------------- #
LARRY = "larry"
PERPLEXITY = "perplexity-computers"

# The automated (non-human) entities this runner creates + flags is_automated=1.
AUTOMATED_ENTITIES = [
    {"person_id": LARRY, "display_name": "Larry"},
    {"person_id": PERPLEXITY, "display_name": "Perplexity Computers"},
]

# --- stable account anchors ------------------------------------------------ #
FVVE_FB_PAGE_ID = "109999999999016"        # FounderHQ Video Experience (FB)
ARABIC_FB_PAGE_ID = "539999999999020"      # secondary-language FB page

# FV Arabic account set across platforms (curated; anchored per-platform):
#   threads  -> handle 'founderhqarabic'
#   facebook -> page id 539999999999020
#   instagram-> handle 'FounderHQ Video Experience بالعربي' (only IG handle containing عرب)
#   youtube  -> handle 'المؤسس الأول'                  (only YT handle containing المؤسس)
ARABIC_ACCOUNT_SQL = (
    "("
    "(platform='threads'   AND handle='founderhqarabic') OR "
    f"(platform='facebook'  AND substr(native_post_id,1,instr(native_post_id,'_')-1)='{ARABIC_FB_PAGE_ID}') OR "
    "(platform='instagram' AND handle LIKE '%عرب%') OR "
    "(platform='youtube'   AND handle LIKE '%المؤسس%')"
    ")"
)

# Each rule: (label, person_id, where_sql). The global June-onward floor + the
# content_id/published_at NOT-NULL guards are added uniformly in compute_assignments.
RULES: list[tuple[str, str, str]] = [
    ("threads (non-Arabic) -> Larry", LARRY,
     "platform='threads' AND handle <> 'founderhqarabic'"),
    ("x @TeamFounderHQ (all post_types) -> Larry", LARRY,
     "platform='x' AND lower(permalink) LIKE '%/teamfounderhq/%'"),
    ("x @founderhqtv (all post_types) -> Larry", LARRY,
     "platform='x' AND lower(permalink) LIKE '%/founderhqtv/%'"),
    # Rule 2 — @founderhq TEXT-only ORIGINAL tweets. The text-vs-video signal is scrape-derived
    # (OpenClaw/yt-dlp -> weekly CSV -> ingest/x_text_tweets -> x_text_tweets table), joined by the
    # X status id (posts.native_post_id). Scope: originals only — post_format='TWEET' excludes
    # TWITTER_REPLY + RETWEET_COMMENT.
    #
    # ⚠️ SOURCE CHANGED 2026-09-26. This read a WEEKLY SCRAPE CSV
    # (ingest/x_text_tweets) because Sprout exposes no media field for X. A.I.R.
    # does: measured on its FounderHQ X rows, post_type is text / video / image and
    # post_category separates POST from COMMENT — 4,507 text posts all-time, 941
    # in the last 90 days. Pulse was RECEIVING that and discarding it, because
    # _FORMAT_DEFAULT collapses every X post to 'TWEET'; the replica now preserves
    # it in `content_category`, the column whose vocabulary this already is.
    #
    # Strictly better than the CSV: all-time instead of one week, no scrape, no
    # Drive drop, no chain to break, and it distinguishes three media classes
    # rather than text-vs-everything. The graceful property is kept — a post
    # A.I.R. has not classified has content_category NULL and credits nothing.
    ("x @founderhq text-only originals (A.I.R. media class) -> Larry", LARRY,
     "platform='x' AND lower(permalink) LIKE '%/founderhq/%' AND post_format='TWEET' "
     "AND content_category = 'TEXT'"),
    # FVVE FB in-feed is credited PER POST from post_attribution (ingest/publer.py):
    # signature -> Perplexity; mapped Publer seat -> the human; unmapped/ambiguous/
    # sync SURFACE (see the per-post block below). This is the "channel-ownership
    # fallback as today" tier for posts with NO per-post signal AT ALL — i.e. no
    # post_attribution row (Publer not synced yet / a post Publer never linked).
    # It is guarded by NOT IN (post_attribution) so it NEVER overrides a per-post
    # decision and never surfaces-then-recredits a surfaced post. Its load-bearing
    # job is the DEPLOY GAP: until PUBLER_API_TOKEN is set on Railway,
    # post_attribution is empty, so this keeps every FVVE in-feed post crediting
    # Perplexity exactly as before (a token-less sync must not WIPE Perplexity to
    # zero); it self-shrinks to the unlinked residual once the token lands.
    ("FVVE FB in-feed, no per-post signal -> Perplexity (channel fallback)", PERPLEXITY,
     f"platform='facebook' AND substr(native_post_id,1,instr(native_post_id,'_')-1)='{FVVE_FB_PAGE_ID}' "
     "AND post_format='FACEBOOK_POST' "
     "AND post_id NOT IN (SELECT post_id FROM post_attribution)"),
    ("FV Arabic (all, June-onward) -> Larry", LARRY, ARABIC_ACCOUNT_SQL),
]

# Credit attribution_method per per-post classification: Perplexity signature
# credits stay 'automated_rule' (they ARE an automated rule; per-post evidence
# lives in post_attribution); seat credits to HUMANS carry 'publer_seat' —
# their own web/credit.py tier, a per-post signal above account-level rules.
_PER_POST_METHODS = {"signature": "automated_rule", "publer_seat": "publer_seat"}
# Non-crediting classifications, surfaced in the run summary — never guessed.
_SURFACED_METHODS = ("unmapped_seat", "ambiguous_join", "sync_source", "other_source")


# --------------------------------------------------------------------------- #
# Pure-ish computation (takes a conn; no writes)
# --------------------------------------------------------------------------- #
def _post_attribution_ready(conn) -> bool:
    return bool(conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='post_attribution'"
    ).fetchone())


def compute_assignments(conn) -> tuple[dict[str, tuple[str, str]], dict[str, int], list[tuple]]:
    """Resolve content_id -> (person_id, attribution_method) across the account
    rules AND the per-post classifier output (post_attribution — the shared-
    channel splitter, FVVE FB first).

    Returns (assignments, per_rule_counts, collisions). A collision is the same
    content claimed by two DIFFERENT people — by construction the rules are disjoint,
    so any collision is a data anomaly we FLAG and refuse to credit (never guess).
    Surfaced per-post buckets (unmapped seat / ambiguous join / sync source) are
    reported in per_rule counts and credit NOTHING."""
    assignments: dict[str, tuple[str, str]] = {}
    per_rule: dict[str, int] = {}
    collisions: list[tuple] = []
    for label, person_id, where in RULES:
        rows = conn.execute(
            f"SELECT DISTINCT content_id FROM posts "
            f"WHERE content_id IS NOT NULL AND published_at IS NOT NULL "
            f"AND substr(published_at,1,10) >= ? AND ({where})",
            (CREDIT_START,),
        ).fetchall()
        per_rule[label] = len(rows)
        for r in rows:
            cid = r[0]
            prev = assignments.get(cid)
            if prev is None:
                assignments[cid] = (person_id, "automated_rule")
            elif prev[0] != person_id:
                collisions.append((cid, prev[0], person_id, label))

    # --- per-post classifications (post_attribution; June floor applies) ------
    if _post_attribution_ready(conn):
        rows = conn.execute(
            """
            SELECT pa.content_id, pa.person_id, pa.method
            FROM post_attribution pa
            JOIN posts p ON p.post_id = pa.post_id
            WHERE pa.content_id IS NOT NULL AND p.published_at IS NOT NULL
              AND substr(p.published_at,1,10) >= ?
            """,
            (CREDIT_START,),
        ).fetchall()
        for method in list(_PER_POST_METHODS) + list(_SURFACED_METHODS):
            n = sum(1 for r in rows if r["method"] == method)
            if n or method in _PER_POST_METHODS:
                tag = "" if method in _PER_POST_METHODS else " (SURFACED, not credited)"
                per_rule[f"per-post {method}{tag}"] = n
        for r in rows:
            method = _PER_POST_METHODS.get(r["method"])
            if not method or not r["person_id"]:
                continue
            cid = r["content_id"]
            prev = assignments.get(cid)
            if prev is None:
                assignments[cid] = (r["person_id"], method)
            elif prev[0] != r["person_id"]:
                collisions.append((cid, prev[0], r["person_id"], f"per-post {r['method']}"))
    return assignments, per_rule, collisions


# --------------------------------------------------------------------------- #
# Writers (idempotent + declarative)
# --------------------------------------------------------------------------- #
def _upsert_automated_person(conn, entity: dict, now_iso: str) -> None:
    conn.execute(
        """
        INSERT INTO people (person_id, display_name, active, first_seen, is_automated)
        VALUES (:person_id, :display_name, 1, :first_seen, 1)
        ON CONFLICT(person_id) DO UPDATE SET
          display_name = COALESCE(people.display_name, excluded.display_name),
          is_automated = 1
        """,
        {**entity, "first_seen": now_iso},
    )


def _write_credits(conn, assignments: dict[str, tuple[str, str]]) -> int:
    """DECLARATIVE: drop all prior rule-derived credits (account rules AND
    per-post seat credits), then insert the current set. DO NOTHING on conflict
    so a real (assignee/ideator/asset_drop) credit on the same (content, person,
    editor) is NEVER downgraded to a rule-derived one."""
    conn.execute("DELETE FROM credits "
                 "WHERE attribution_method IN ('automated_rule', 'publer_seat')")
    written = 0
    for cid, (pid, method) in assignments.items():
        cur = conn.execute(
            """
            INSERT INTO credits (content_id, person_id, role, source, attribution_method)
            VALUES (?, ?, 'editor', ?, ?)
            ON CONFLICT(content_id, person_id, role) DO NOTHING
            """,
            (cid, pid, "publer" if method == "publer_seat" else "automated", method),
        )
        # Count ACTUAL inserts: a DO NOTHING (a pre-existing human credit on the same
        # content/person/role blocks the automated one) yields rowcount 0, so the summary
        # never overstates how many automated credits were written.
        written += max(cur.rowcount, 0)
    return written


# --------------------------------------------------------------------------- #
# Run
# --------------------------------------------------------------------------- #
def run(dry_run: bool = False) -> int:
    db.init_db()  # applies the people.is_automated migration if missing
    conn = db.get_connection()
    try:
        assignments, per_rule, collisions = compute_assignments(conn)

        # FLAG (never approximate) any content claimed by two different people; exclude it.
        bad = {c[0] for c in collisions}
        if collisions:
            print(f"  ⚠ {len(collisions)} content collision(s) (same content, two people) "
                  f"— EXCLUDED from crediting, not guessed:", file=sys.stderr)
            for cid, prev, new, label in collisions[:10]:
                print(f"      {cid}: {prev} vs {new} (at rule '{label}')", file=sys.stderr)
        clean = {cid: pm for cid, pm in assignments.items() if cid not in bad}

        by_person = Counter(pid for pid, _method in clean.values())

        print(f"{'DRY-RUN: ' if dry_run else ''}rule-derived credits "
              f"(June-onward; {len(clean)} content row(s)):")
        for label, n in per_rule.items():
            print(f"  rule  {label:52} : {n} content")
        for pid, n in sorted(by_person.items(), key=lambda kv: -kv[1]):
            print(f"  -> {pid:22} : {n} credit(s)")

        if dry_run:
            print("\nDRY-RUN: nothing written.")
            return 0

        now_iso = datetime.now(timezone.utc).isoformat()
        for entity in AUTOMATED_ENTITIES:
            _upsert_automated_person(conn, entity, now_iso)
        written = _write_credits(conn, clean)
        conn.commit()
        print(f"\nwrote {written} rule-derived credit(s); flagged Larry & Perplexity "
              f"is_automated=1. Declarative: prior automated_rule + publer_seat "
              f"credits replaced by the current rule set.")
        return 0
    finally:
        conn.close()


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Write automated editor credits (Larry/Perplexity) "
                    "into attribution.db. Read-only against external systems."
    )
    parser.add_argument("--dry-run", action="store_true",
                        help="Print what would be credited; write nothing.")
    args = parser.parse_args(argv)
    return run(dry_run=args.dry_run)


if __name__ == "__main__":
    raise SystemExit(main())

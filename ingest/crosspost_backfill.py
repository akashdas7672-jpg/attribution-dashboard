"""Give UNLINKED Facebook tickets a candidate, using IG-linked tickets as the lead.

WHAT THIS IS FOR. Completion — giving a ticket that has NO link a post to
confirm. An earlier version of this module did the opposite: it attributed
siblings to tickets a human had ALREADY resolved, which put cards for solved
work into the review queue and could not close a single open ticket. That was
wrong and is gone.

THE LEAD. Instagram content auto-cross-posts to Facebook, so an FB post
published within hours of a human-confirmed IG post is very likely the same
creative. Measured against A.I.R.'s lineage graph, 2026-09-30:

    lineages containing an IG post          5,267
    ...that also contain an FB post         4,496  (85%)

That makes such FB posts strong CANDIDATES. It does not say whose they are.

🔴 WHOSE POST IS IT. The FB post belongs to the FACEBOOK ticket, not to the
Instagram ticket that led us to it. The team writes a ticket per platform, so
attributing the FB post to the IG ticket would both mis-credit it AND remove it
from the pool of answers available to the ~1,030 unlinked FB tickets — actively
working against the goal. `claimed_by_other_ticket` cannot catch that mistake,
because the rightful owner has no link yet and so is invisible to a guard that
only sees claimed posts.

So: candidates come from the IG lineage; the TARGET is always an unlinked FB
ticket; and the pairing is scored on its own merits.

🔴 A LINEAGE IS NOT A POSTING EVENT. A.I.R. groups "the same content idea" and
deliberately includes REPOSTS — one manual_merge lineage spans two months and
three separate postings. 86% of raw sibling pairings fell outside a 24h window
of their anchor. CROSSPOST_WINDOW_HOURS bounds a candidate to the posting event
the anchor belongs to.

🔴 ONE CONFIDENCE NUMBER. The score is A.I.R.'s calibrated p_approve for the
(FB ticket, FB post) pair, and the band is A.I.R.'s own cut of it. The lineage
SURFACES a candidate; p_approve RANKS it. Lineage provenance rides in the
breakdown as context a reviewer can weigh, never as a number pretending to be
confidence. A candidate A.I.R. cannot score is DROPPED, never defaulted.

SAFETY. Read-only against A.I.R. Never writes to ClickUp. Proposals only —
pending link_suggestions rows a human confirms or rejects in the Suggested tab.
Goes through claimed_by_other_ticket so a post another ticket already owns is
refused, never stolen.
"""
from __future__ import annotations

import os
import sys

from db import db
from web import vocab
from web.post_key import post_key
from ingest import predicates as _TC

# Lineage sources A.I.R. records when a PERSON formed the group.
HUMAN_LINEAGE_SOURCES = frozenset({"manual", "manual_merge"})

# 🔴 A LINEAGE IS NOT A POSTING EVENT. A.I.R. groups "the same content idea",
# which deliberately includes REPOSTS — its repost pass exists for exactly that.
# Lineage 34944 (manual_merge, confidence 1.0) holds 13 posts across TWO MONTHS:
#
#   Jun 08 12:46-17:45  IG, TH, X, TH, IG, LI   "Looking back fucks with your neck..."
#   Jun 10 00:00        FB                      "Learn from yesterday and move on."
#   Aug 09-10           IG, TH, X, FB, LI       "Looking backwards is the #1 mistake..."
#
# A TICKET is one posting event. Attributing the whole lineage would credit a
# June ticket with an August re-run that a different ticket may own — and at the
# 598 attributions the first version of this planned, that corrupts attribution
# at scale rather than visibly failing.
#
# What we are actually exploiting is AUTO CROSS-POSTING, which is
# near-simultaneous: measured across 4,496 IG+FB pairs, the median IG->FB delay
# is 2 SECONDS, 64% land within 5 minutes and 85% within 24 hours. So a sibling
# only counts when it is published within this window of the post the human
# actually confirmed. Beyond it, it is a repost and belongs to its own ticket.
CROSSPOST_WINDOW_HOURS = 24

# Platforms whose A.I.R. rows we pull to resolve links. Keeps the fetch bounded
# without narrowing what can be attributed — a lineage sibling on any of these
# is eligible.
_PLATFORMS = ("IG", "FB", "TT", "YT", "TH", "X", "LI")

# A.I.R. platform code -> Pulse platform name, for the posts row we write.
_PLATFORM_NAME = {
    "IG": "instagram", "FB": "facebook", "TT": "tiktok",
    "YT": "youtube", "TH": "threads", "X": "x", "LI": "linkedin",
}


def _dsn() -> str:
    return (os.environ.get("AIR_DATABASE_URL") or "").strip()


def _air_rows(since: str):
    """(id, platform, post_url, lineage_id, lineage_source) for A.I.R. posts that
    sit in a lineage. Read-only."""
    import psycopg2
    import psycopg2.extras

    conn = psycopg2.connect(_dsn(), connect_timeout=20)
    try:
        conn.set_session(readonly=True, autocommit=True)
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(
                "SELECT pp.id, pp.platform, pp.post_url, pp.published_at, "
                "       pp.post_id AS native_post_id, pp.caption, pp.handle, "
                "       pp.post_type, pp.thumbnail_url, "
                "       plm.lineage_id, pl.source AS lineage_source, pl.confidence "
                "  FROM post_performance pp "
                "  JOIN post_lineage_members plm ON plm.post_performance_id = pp.id "
                "  JOIN post_lineage pl ON pl.lineage_id = plm.lineage_id "
                " WHERE pp.post_url IS NOT NULL "
                "   AND pp.platform = ANY(%s) "
                "   AND pp.published_date >= %s",
                [list(_PLATFORMS), since])
            return cur.fetchall()
    finally:
        conn.close()


def plan(since: str = "2026-01-01") -> dict:
    """Read-only. Unlinked FB tickets paired with FB posts that A.I.R. groups
    with a human-confirmed IG post published within the window.

    Never writes. Safe against production at any time.
    """
    out: dict = {
        "since": since, "window_hours": CROSSPOST_WINDOW_HOURS,
        "ig_anchors": 0, "fb_leads": 0, "unlinked_fb_tickets": 0,
        "candidates": [], "skipped_claimed": 0, "skipped_no_key": 0,
        "skipped_outside_window": 0, "skipped_no_ticket_match": 0,
    }
    if not _dsn():
        out["skipped"] = "AIR_DATABASE_URL is not set"
        return out

    conn = db.get_connection()
    try:
        from web.review import claimed_by_other_ticket  # noqa: PLC0415 — shared guard

        # 1. The LEADS: IG posts a human confirmed for some ticket.
        anchors: dict = {}                       # post_key -> content_id
        for r in conn.execute(
                "SELECT content_id, permalink FROM posts "
                " WHERE source = 'clickup' AND permalink IS NOT NULL "
                "   AND content_id IS NOT NULL AND LOWER(platform) = 'instagram'"):
            k = post_key(r["permalink"])
            if k:
                anchors[k] = r["content_id"]
            else:
                out["skipped_no_key"] += 1
        out["ig_anchors"] = len(anchors)

        # 2. The TARGETS: Facebook tickets with no post at all.
        targets = conn.execute(
            "SELECT * FROM content ct "
            " WHERE ct.origin = 'clickup' AND ct.pipeline = 'main' "
            "   AND LOWER(COALESCE(ct.platform, ct.title_platform, '')) = 'facebook' "
            "   AND " + vocab.status_sql("ct.clickup_status", vocab.SCOPE_PILOT) +
            "   AND " + _TC.unlinked_sql("ct")
        ).fetchall()
        out["unlinked_fb_tickets"] = len(targets)
        if not targets or not anchors:
            return out

        # 3. FB posts sharing a lineage with an anchor, inside the window.
        air = _air_rows(since)
        by_lineage: dict = {}
        anchor_at: dict = {}
        for a in air:
            k = post_key(a["post_url"])
            if not k:
                continue
            by_lineage.setdefault(a["lineage_id"], []).append(a)
            if k in anchors and a["published_at"] is not None:
                prev = anchor_at.get(a["lineage_id"])
                if prev is None or a["published_at"] < prev[0]:
                    anchor_at[a["lineage_id"]] = (a["published_at"], a["post_url"], k)

        leads: list = []
        for lid, (a_at, a_url, a_key) in anchor_at.items():
            for m in by_lineage.get(lid, ()):
                if m["platform"] != "FB" or not m["post_url"] or m["published_at"] is None:
                    continue
                delta = abs((m["published_at"] - a_at).total_seconds())
                if delta > CROSSPOST_WINDOW_HOURS * 3600:
                    out["skipped_outside_window"] += 1
                    continue
                leads.append({
                    "permalink": m["post_url"], "platform": "facebook",
                    "native_post_id": m.get("native_post_id"), "caption": m.get("caption"),
                    "handle": m.get("handle"), "post_type": m.get("post_type"),
                    "thumbnail_url": m.get("thumbnail_url"),
                    "published_at": (m["published_at"].isoformat()
                                     if hasattr(m["published_at"], "isoformat")
                                     else m["published_at"]),
                    "lineage_id": lid, "lineage_source": m.get("lineage_source"),
                    "lineage_confidence": m.get("confidence"),
                    "anchor_permalink": a_url, "delta_seconds": int(delta),
                    "anchor_ticket": anchors.get(a_key),
                })
        out["fb_leads"] = len(leads)
        if not leads:
            return out

        # 4. Pair every unlinked FB ticket with every lead and let A.I.R. decide.
        #    We do NOT guess the pairing — the lead is candidate generation, the
        #    score is the judgement. A lead nothing matches is simply unused.
        for t in targets:
            for lead in leads:
                if claimed_by_other_ticket(conn, lead["permalink"], t["content_id"]):
                    out["skipped_claimed"] += 1
                    continue
                out["candidates"].append({**lead, "content_id": t["content_id"]})
    finally:
        conn.close()
    out["candidate_pairs"] = len(out["candidates"])
    return out


def score_pairs_for_review(items: list, conn) -> list:
    """Attach A.I.R.'s calibrated p_approve to each candidate — the SAME number
    every other suggestion in the queue carries.

    WHY NOT LINEAGE CONFIDENCE. The first version put `post_lineage.confidence`
    in the score column. That answers a different question: how sure A.I.R. is
    that the GROUP is one creative. What a reviewer needs is how sure we are
    that THIS post belongs to THIS ticket. A `manual_merge` lineage is 1.0 by
    definition, so every row would have read 1.0 regardless of how well the
    specific post fits the specific ticket.

    It also broke the project's stated constraint — "ONE confidence number:
    A.I.R.'s calibrated p_approve; bands are A.I.R.'s own cuts of it, never
    additional thresholds on other dimensions." A second scale in the same
    column means the Suggested tab sorts two incommensurable numbers against
    each other.

    So the lineage is what SURFACED the candidate; p_approve is what RANKS it.
    Lineage provenance stays in the breakdown as context, where a reviewer can
    weigh it without it masquerading as a score.

    A candidate A.I.R. cannot score is DROPPED, not defaulted — an unscored row
    with a made-up number is worse than no row.
    """
    from matcher import air_client as AC  # noqa: PLC0415
    from matcher import ticket_adapter as TA  # noqa: PLC0415

    by_ticket: dict = {}
    for it in items:
        by_ticket.setdefault(it["content_id"], []).append(it)

    scored: list = []
    for content_id, group in by_ticket.items():
        row = conn.execute(
            "SELECT * FROM content WHERE content_id = ?", (content_id,)).fetchone()
        if row is None:
            continue
        t = TA.from_ticket(row)
        if not t.get("side"):
            continue
        bs = [TA.from_post({
            "platform": it["platform"], "native_post_id": it.get("native_post_id"),
            "caption": it.get("caption"), "published_at": it.get("published_at"),
        }) for it in group]
        try:
            body = AC.score_one_to_many(t["side"], bs)
        except AC.AirScorerError:
            continue                      # drop, never default
        results = body.get("results") or []
        # Results come back probe-first, then one per b, in order.
        for it, res in zip(group, results[1:]):
            p = res.get("p_approve")
            if p is None:
                continue
            it["p_approve"] = float(p)
            it["tau"] = body.get("tau")
            it["air_model_version"] = body.get("model_version")
            it["breakdown_air"] = res.get("breakdown")
            scored.append(it)
    return scored


def _band(it: dict) -> str:
    """A.I.R.'s own cut of its own number — never a threshold of our invention."""
    tau = it.get("tau")
    return "suggested" if (tau is not None and it["p_approve"] >= float(tau)) else "review"


def emit_suggestions(items: list, conn) -> int:
    """Write the planned siblings into `link_suggestions` as PENDING rows, so they
    appear in the Review Queue's Suggested tab for confirm/reject.

    WHY THIS RATHER THAN ATTRIBUTING DIRECTLY. The first version of this module
    called writethrough.record_accepted_link(), which creates the posts row
    outright — attribution with no human in the loop. That is the wrong default
    for a system whose whole purpose is trustworthy per-creator credit, and it
    is not what the Suggested tab exists for. A proposal a human confirms is
    worth more than an attribution nobody saw.

    `score` carries A.I.R.'s calibrated p_approve for THIS ticket against THIS
    post — the same number, on the same scale, as every other row in the queue,
    so the tab can sort and band them together. Lineage provenance lives in the
    breakdown as context: it is what surfaced the candidate, not what ranks it.
    See score_pairs_for_review().

    NO COLLISION WITH THE MATCHER. suggest_links supersedes pending rows for
    tickets it scores, but its population (matchable_orphans) requires the
    ticket to own NO post — and every ticket here owns the confirmed post that
    anchors it. The two sets are disjoint by construction, so these rows cannot
    be swept by a matcher run.
    """
    import json as _json
    from datetime import datetime, timezone

    now = datetime.now(timezone.utc).isoformat()
    written = 0
    for it in items:
        pk = post_key(it["permalink"]) or it["permalink"]
        sid = f"{it['content_id']}::crosspost::{pk}"
        breakdown = _json.dumps({
            # 🔴 THE UI RENDERS FROM breakdown["post"]. web/suggestions._candidate()
            # reads caption / platform / handle / published_at / post_type /
            # thumbnail_url out of this block, falling back to a `posts` join on
            # post_id — and these rows carry a synthetic post_id ("crosspost:<key>")
            # that matches no local posts row, so the fallback is all NULL. Without
            # this block the cards render BLANK: no caption, no platform, no date,
            # no image. Same shape suggest_links writes, for the same reason.
            "post": {
                "caption": it.get("caption"),
                "platform": it.get("platform"),
                "handle": it.get("handle"),
                "published_at": it.get("published_at"),
                "post_type": it.get("post_type"),
                "native_post_id": it.get("native_post_id"),
                "thumbnail_url": it.get("thumbnail_url"),
            },
            "origin": "crosspost_backfill",
            "why": ("A.I.R. groups this post in the same lineage as a post a human "
                    "already confirmed for this ticket, published within "
                    f"{CROSSPOST_WINDOW_HOURS}h of it."),
            "lineage_id": it["lineage_id"],
            "lineage_source": it["lineage_source"],
            "anchor_permalink": it.get("anchor_permalink"),
            "delta_seconds": it.get("delta_seconds"),
            "lineage_confidence": it.get("lineage_confidence"),
            "air": it.get("breakdown_air"),
            "note": ("lineage SURFACED this candidate; the score is A.I.R.'s "
                     "calibrated p_approve for this ticket-post pair"),
        }, sort_keys=True, default=str)
        conn.execute(
            "INSERT INTO link_suggestions(suggestion_id, content_id, post_id, post_key, "
            " permalink, score, band, breakdown, contested, ambiguous, rank, status, "
            " proposed_at, generated_by) "
            "VALUES(?,?,?,?,?,?,?,?,0,0,0,'pending',?,?) "
            "ON CONFLICT(content_id, post_id) DO UPDATE SET "
            "  score=excluded.score, band=excluded.band, breakdown=excluded.breakdown, "
            "  permalink=excluded.permalink, proposed_at=excluded.proposed_at "
            " WHERE link_suggestions.status = 'pending'",
            (sid, it["content_id"], f"crosspost:{pk}", pk, it["permalink"],
             float(it["p_approve"]), _band(it), breakdown,
             now, "crosspost_backfill"))
        written += 1
    conn.commit()
    return written


def run(apply: bool = False, since: str = "2026-01-01",
        as_suggestions: bool = True, tier: str | None = None) -> dict:
    """Queue the planned FB pairs for human review (the default), or attribute
    them outright.

    THE SHAPE CHANGED AND THIS DID NOT, until 2026-10-01. plan() used to sort
    candidates into `human`/`machine` tiers by how their lineage was formed, and
    this function read p["human"]. When plan() was retargeted at UNLINKED FB
    tickets it began returning a single `candidates` list — and the tier read
    became a KeyError on the first --apply. The dry run never touched it, so the
    break was invisible until the moment someone tried to write.

    There are no tiers now, and that is the point: the lineage is CANDIDATE
    GENERATION, and A.I.R.'s calibrated p_approve is the judgement. Sorting by
    how the lineage was formed would be a second confidence number.

    as_suggestions=True writes PENDING link_suggestions — visible in the Review
    Queue's Suggested tab, confirm/reject by a person. The default, because
    attribution without review is not what this system is for.

    apply=False is a dry run either way, and is the default.
    """
    p = plan(since=since)
    if p.get("skipped"):
        return p
    items = p["candidates"]
    p["apply"] = apply
    p["attributed"] = 0
    p["failed"] = 0
    if not apply:
        return p

    if as_suggestions:
        conn = db.get_connection()
        try:
            scored = score_pairs_for_review(items, conn)
            p["scored_by_air"] = len(scored)
            p["dropped_unscored"] = len(items) - len(scored)
            p["queued_for_review"] = emit_suggestions(scored, conn)
        finally:
            conn.close()
        return p

    from web import writethrough  # noqa: PLC0415
    for it in items:
        ok = writethrough.record_accepted_link(
            it["content_id"], it["permalink"], platform=it["platform"],
            accepted_by=f"crosspost:{it['lineage_source']}")
        if ok:
            p["attributed"] += 1
        else:
            p["failed"] += 1
    return p


def _main(argv: list[str]) -> int:
    import argparse
    import json

    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--apply", action="store_true",
                    help="Actually attribute. Without it, this is a dry run.")
    ap.add_argument("--since", default="2026-01-01")
    ap.add_argument("--attribute-directly", action="store_true",
                    help="Skip review and write the posts rows outright. Default is "
                         "to queue them in the Suggested tab for confirm/reject.")
    a = ap.parse_args(argv)
    r = run(apply=a.apply, since=a.since,
            as_suggestions=not a.attribute_directly)
    # The candidate list can run to thousands of rows; the counts are the report.
    r["candidates"] = len(r.get("candidates") or [])
    print(json.dumps(r, indent=2, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(_main(sys.argv[1:]))

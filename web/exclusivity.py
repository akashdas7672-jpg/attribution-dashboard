"""ONE POST, ONE TICKET — and the claim moves when a human rejects it.

THE PROBLEM THIS REPLACES. suggest_links wrote a row per (ticket, post) pair, so
a post that ranked for six tickets appeared in six queues, each flagged
`contested`. 484 pending rows were in that state on 2026-10-01. Two consequences,
the second worse than the first:

  * six reviewers could be asked the same question about the same post, and five
    of those answers are wasted work;
  * affirming it on one ticket left it VISIBLE on the other five. The unique
    index stopped a second affirm, but only by raising — and by then the ClickUp
    Live Link had already been written, so the reviewer got
    "ClickUp Live Link written, but this post is already affirmed onto another
    ticket ... resolve the collision by hand". A trap, not a guard.

THE RULE (operator, 2026-10-02). A post is VISIBLE on at most one ticket: the one
where it scores highest. Its other pairings are HELD — kept, not deleted, because
they are the re-route path. When a human rejects the visible pairing, the post
moves to the next-best ticket that is still open and unlinked. When a human
affirms it, every other pairing is retired: the post is spoken for.

A post already carried by a ticket is never eligible for anything. That is the
one-way door in this system, and it is checked here as well as at scan time,
because a ticket can be linked between a pass and a decision.

WHY ONE FUNCTION. Write-time, reject-time and affirm-time all need the same
answer to "who should see this post now?". Three implementations of that is how
they would drift; rebalance() is the only thing that ever moves a row between
pending and held.
"""
from __future__ import annotations

from typing import Iterable, Optional

from ingest import predicates as _P
from web.post_key import post_key

# The lifecycle vocabulary is SHARED (ingest.predicates). This module kept its
# own HELD/PENDING/SUPERSEDED/MOVABLE until 2026-10-03; five modules spelling
# out the same state machine is how `held` could be added and quietly mean
# different things in different places.
HELD = _P.HELD
PENDING = _P.PENDING
SUPERSEDED = _P.SUPERSEDED

# The states rebalance() is allowed to move between. Anything a HUMAN decided
# (affirmed / rejected) is immovable — the whole point of asking them.
MOVABLE = _P.AWAITING_STATUSES

# 🔴 ONLY A CLAIM COMPETES FOR A POST.
#
# `considered` rows (ingest.predicates.BAND_CONSIDERED) are the retention tier:
# A.I.R. scored and ranked the post but placed it below its own evidence bar, and
# we keep it so a reviewer can still reach it. That is NOT a claim on the post,
# so it must not contend here.
#
# WHY THIS IS EXPLICIT. rebalance() arbitrated every movable row whatever its
# band. The moment the band discard was lifted, each ticket proposed ~25 posts,
# so almost every post had several suitors and one-post-one-ticket HELD all but
# the best — which would have moved the recall this change bought (46.4% ->
# 72.7%) straight into `held`, invisible, and the operator would have seen no
# improvement at all. A ticket's own long tail stays reachable; only
# suggested/review arbitrate.
#
# An AFFIRMED post is still spoken for against every band — that is
# _claimed_keys / affirmed_here below, which is a different rule and unchanged.
CLAIMING_BANDS = _P.BANDS_DEFAULT_QUEUE
_CLAIMS = "(" + ", ".join(f"'{b}'" for b in CLAIMING_BANDS) + ")"


def _claimed_keys(conn) -> set:
    """post_keys already carried by a TICKET. These are finished work.

    Reuses ingest.title_candidates.linked_permalinks rather than asking the
    question again. THAT MATTERS, and here is what inventing a second definition
    cost on 2026-10-02: this function first read every permalink in `posts`,
    which looked right and was catastrophically wrong. `posts` holds the whole
    candidate corpus — 101,292 A.I.R. rows and 36,205 Sprout rows alongside 895
    real ClickUp links, and EVERY one of them carries a content_id, so neither
    "is in posts" nor "has a content_id" discriminates. A ticket link is
    `source = 'clickup'`, and nothing else.

    Run against production, the broken version retired all 4,145 pending rows as
    "already linked" and emptied the review queue. It was recoverable only
    because a snapshot was taken first.
    """
    from ingest.title_candidates import linked_permalinks  # noqa: PLC0415

    return linked_permalinks(conn)


def _open_tickets(conn) -> set:
    """content_ids that are still unlinked — the only tickets a post may move to."""
    return {r[0] for r in conn.execute(
        "SELECT content_id FROM content WHERE NOT EXISTS "
        "(SELECT 1 FROM posts p WHERE p.content_id = content.content_id)")}


def rebalance(conn, post_ids: Optional[Iterable[str]] = None,
              commit: bool = True) -> dict:
    """Make at most one pairing per post visible, on its best open ticket.

    Scoped to `post_ids` when given — a decision only needs to rebalance the one
    post it touched. Without it, every post with a movable row is rebalanced,
    which is what a fresh scoring pass wants.
    """
    stats = {"posts": 0, "promoted": 0, "held": 0, "retired_claimed": 0,
             "retired_ticket_linked": 0, "unchanged": 0}

    if post_ids is None:
        # ANY band. A post that is already spoken for must be retired from every
        # tier still offering it, and that rule is not a claim contest — see the
        # partition inside the loop.
        ids = [r[0] for r in conn.execute(
            f"SELECT DISTINCT post_id FROM link_suggestions "
            f"WHERE status IN {MOVABLE}")]
    else:
        ids = [p for p in dict.fromkeys(post_ids) if p]
    if not ids:
        return stats

    claimed = _claimed_keys(conn)
    open_tickets = _open_tickets(conn)

    for pid in ids:
        # 🔴 TWO RULES, TWO POPULATIONS, AND I CONFLATED THEM ONCE.
        #
        #   RETIREMENT  "this post is already linked to a ticket"  -> EVERY band.
        #               Not a contest; the post is finished work and no tier may
        #               keep offering it.
        #   ARBITRATION "which open ticket gets to show it"        -> CLAIMS only.
        #               A `considered` row is not a claim, so it must not be held
        #               behind a better one (that would bury the retained tail).
        #
        # Both the id list and this query used to filter on CLAIMING_BANDS, which
        # meant a post whose only pending rows were `considered` was never
        # rebalanced AT ALL — the retirement never reached it. Measured after a
        # scoring pass raced a reviewer on 2026-10-05: 11 affirmed posts were
        # still offered by 41 `considered` rows, and 14 affirmed tickets still
        # carried 32 of them. A comment in this file claimed the retirement was
        # "unchanged"; the code had it behind the same filter.
        rows = conn.execute(
            f"SELECT suggestion_id, content_id, permalink, score, status, band "
            f"FROM link_suggestions WHERE post_id = ? AND status IN {MOVABLE} "
            f"ORDER BY score DESC, suggestion_id", (pid,)).fetchall()
        if not rows:
            continue
        stats["posts"] += 1

        # A human already affirmed this post somewhere, or the post is carried by
        # a ticket: it is spoken for and nothing else may offer it.
        affirmed_here = conn.execute(
            "SELECT 1 FROM link_suggestions WHERE post_id = ? AND status = 'affirmed' LIMIT 1",
            (pid,)).fetchone()
        key = post_key(rows[0]["permalink"]) or rows[0]["permalink"]
        if affirmed_here or (key in claimed):
            for r in rows:
                conn.execute(
                    "UPDATE link_suggestions SET status = ?, decided_note = ? "
                    "WHERE suggestion_id = ?",
                    (SUPERSEDED, "post is already linked to a ticket", r["suggestion_id"]))
                stats["retired_claimed"] += 1
            continue

        # Retire anything whose TICKET is finished, whatever its band — same
        # reasoning as above: finished work stops being offered.
        for r in rows:
            if r["content_id"] not in open_tickets and r["band"] not in CLAIMING_BANDS:
                conn.execute(
                    "UPDATE link_suggestions SET status = ?, decided_note = ? "
                    "WHERE suggestion_id = ?",
                    (SUPERSEDED, "ticket already has a linked post", r["suggestion_id"]))
                stats["retired_ticket_linked"] += 1

        # ARBITRATION is claims-only.
        winner = None
        for r in [x for x in rows if x["band"] in CLAIMING_BANDS]:
            if r["content_id"] not in open_tickets:
                # The ticket got linked since this was scored. Retire the pairing
                # rather than hold it: that ticket is finished work.
                conn.execute(
                    "UPDATE link_suggestions SET status = ?, decided_note = ? "
                    "WHERE suggestion_id = ?",
                    (SUPERSEDED, "ticket already has a linked post", r["suggestion_id"]))
                stats["retired_ticket_linked"] += 1
                continue
            want = PENDING if winner is None else HELD
            if winner is None:
                winner = r["suggestion_id"]
            if r["status"] != want:
                conn.execute("UPDATE link_suggestions SET status = ? WHERE suggestion_id = ?",
                             (want, r["suggestion_id"]))
                stats["promoted" if want == PENDING else "held"] += 1
            else:
                stats["unchanged"] += 1

    if commit:
        conn.commit()
    return stats


def on_decision(conn, suggestion_id: str) -> dict:
    """Rebalance the post behind one decided suggestion.

    Called after a reject (so the post re-routes to its next-best open ticket)
    and after an affirm (so every other pairing is retired instead of lying in
    another reviewer's queue waiting to 409).
    """
    r = conn.execute("SELECT post_id FROM link_suggestions WHERE suggestion_id = ?",
                     (suggestion_id,)).fetchone()
    if not r:
        return {"posts": 0}
    return rebalance(conn, post_ids=[r[0]])


def resolve_ticket(conn, content_id: str, commit: bool = True) -> dict:
    """A ticket that has been linked leaves the pool. Retire what it still offers.

    THE INCONSISTENCY THIS CLOSES (operator, 2026-10-03). Affirming a post wrote
    the link correctly — the posts row, the ClickUp Live Link, the audit stamp —
    and then LEFT the ticket's other candidates pending, so the queue kept
    presenting the same ticket and asking whether to add more posts to it. The
    reviewer could not tell whether their decision had registered at all.

    It was deliberate once: a cross-posted creative is live on several platforms,
    and "Also live here" let a ticket collect one post per platform. But the
    matcher never agreed — ingest.title_candidates.matchable_orphan_where treats
    a ticket with ANY linked post as finished and will not score it again. So the
    scoring half of the system called the ticket done while the review half kept
    asking. Two halves disagreeing about what "resolved" means is worse than
    either answer, and the operator's rule is the simple one: one link, resolved,
    out of the pool.

    Human decisions are untouched — only `pending` and `held` rows are retired,
    never an `affirmed` or `rejected` one.

    COST, stated plainly: a creative genuinely live on IG AND FB can no longer
    collect its second platform through this queue. The cross-post path
    (ingest/crosspost_backfill) targets UNLINKED tickets, so that case now needs
    a deliberate route rather than an accidental one.
    """
    cur = conn.execute(
        f"UPDATE link_suggestions SET status = ?, decided_note = ? "
        f"WHERE content_id = ? AND status IN {MOVABLE}",
        (SUPERSEDED, "ticket resolved — a post is linked", content_id))
    freed = [r[0] for r in conn.execute(
        "SELECT DISTINCT post_id FROM link_suggestions WHERE content_id = ? "
        "AND status = ? AND decided_note = ?",
        (content_id, SUPERSEDED, "ticket resolved — a post is linked"))]
    out = {"retired": cur.rowcount, "freed_posts": len(freed)}
    # Those posts are now unclaimed: each may move to its next-best open ticket,
    # which is the same re-route a reject performs.
    if freed:
        rebalance(conn, post_ids=freed, commit=False)
    if commit:
        conn.commit()
    return out

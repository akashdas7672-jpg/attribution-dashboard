"""ONE tool for bulk linking: report what would be written, and QA the deployment.

    python scripts/bulk_link.py report [--csv PATH] [--tier 0.80]
    python scripts/bulk_link.py qa

WHY ONE FILE AND NOT TWO. This replaces bulk_link_report.py and bulk_link_qa.py,
which both called `_bulk_select`, both printed a tier table, and both had their
own idea of how to format a rate. Two files meant two places for the same
numbers to be computed and rendered, which is the drift this whole workstream
exists to remove — a report that disagrees with the endpoint shows up as wrong
links on live tickets, not as a failing test. `tier_table()` and `fmt_rate()` are
now shared by both modes.

NEITHER MODE WRITES ANYTHING. No ClickUp call, no UPDATE, no DDL. `qa` proves
the write gate holds by being REFUSED (428), which is the one assertion that can
only be made against the real deployment and makes it without writing.

Run on the container with bare tokens only — `railway ssh` space-joins its
arguments and drops quoting (docs/DEPLOY-RAILWAY.md:138) and piping a script to
`python -` hangs without a TTY:

    railway ssh -- python /app/scripts/bulk_link.py qa
    railway ssh -- python /app/scripts/bulk_link.py report --csv /data/bulk80.csv
"""
from __future__ import annotations

import csv
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from db import db                          # noqa: E402
from ingest import predicates as _P        # noqa: E402
from web import calibration as CAL         # noqa: E402
from web.suggestions import _bulk_select   # noqa: E402

TIERS = (0.80, 0.70, 0.60, 0.50)
FAILED = 0


# ---------------------------------------------------------------- shared


def check(name, got, want):
    global FAILED
    ok = got == want
    if not ok:
        FAILED += 1
    print("  %s: %s%s" % ("ok" if ok else "FAIL", name,
                          "" if ok else "  -- got %r, want %r" % (got, want)))


def note(name, value):
    print("   .. %s: %s" % (name, value))


def fmt_rate(wrong, n):
    """A rounded 0 reads as 'no errors expected', which is never what it means."""
    return "%.1f (%.0f%%)" % (wrong, 100 * wrong / n) if n else "-"


def rate_only_counts(conn):
    """How many pending rows clear each tier BY RATE ALONE, ignoring the
    selection rules. Reported next to `eligible` because the "44 high
    confidence" figure quoted to the operator was counted this way — without
    the rank-0 rule — so the gap must be visible rather than quietly closed."""
    counts = {t: 0 for t in TIERS}
    suppressed = 0
    for r in conn.execute("SELECT score, runner_up_score, rank FROM link_suggestions "
                          "WHERE status = 'pending'"):
        # THIS COLUMN WAS ITSELF BUILT ON THE BUG IT EXISTS TO EXPOSE. It called
        # measured() without rank, so rank>0 rows contributed a top-candidate
        # rate and inflated "by rate" against "eligible". Counted separately now:
        # "how many rows have no rate because they are not a top candidate" is
        # the number that actually means something.
        if r["rank"]:
            suppressed += 1
            continue
        rate = (CAL.measured(r["score"], r["runner_up_score"],
                             rank=r["rank"]) or {}).get("rate")
        if rate is None:
            continue
        for t in TIERS:
            if rate >= t:
                counts[t] += 1
    return counts, suppressed


def tier_table(conn):
    """The one tier table, shared by both modes. Returns {tier: selection}."""
    rate_only, suppressed = rate_only_counts(conn)
    sel_by_tier = {}
    print("\n%-8s %10s %10s %14s %s"
          % ("tier", "by rate", "eligible", "exp. wrong", "note"))
    print("-" * 74)
    for t in TIERS:
        sel = _bulk_select(conn, t)
        sel_by_tier[t] = sel
        wrong = sum(1.0 - c["measured_rate"] for c in sel)
        gap = rate_only[t] - len(sel)
        print("%-8s %10d %10d %14s %s"
              % ("≥%d%%" % round(t * 100), rate_only[t], len(sel),
                 fmt_rate(wrong, len(sel)),
                 "%d excluded by the selection rules" % gap if gap else ""))
    print("\n%d pending row(s) are NOT a top candidate (rank > 0) and so carry no "
          "measured rate at all -- see web/calibration.measured." % suppressed)
    print("\nrules: band in %s | rank 0 | measured rate required | clickup status "
          "complete | not already linked | one ticket once | one post once"
          % (tuple(_P.BANDS_DEFAULT_QUEUE),))
    return sel_by_tier


def describe(sel, tier):
    if not sel:
        print("\n≥ %d%% tier is empty." % round(tier * 100))
        return
    print("\n≥ %d%% tier, %d ticket(s):" % (round(tier * 100), len(sel)))
    plats, cells = {}, {}
    for c in sel:
        k = c["ticket_platform"] or "(none)"
        plats[k] = plats.get(k, 0) + 1
        ck = "%s x %s" % (c["measured_bucket"], c["measured_margin"])
        cells[ck] = cells.get(ck, 0) + 1
    print("   platforms: " + " · ".join(
        "%s %d" % kv for kv in sorted(plats.items(), key=lambda kv: -kv[1])))
    print("   calibration cells: " + " · ".join(
        "%s (%d)" % kv for kv in sorted(cells.items(), key=lambda kv: -kv[1])))


# ---------------------------------------------------------------- report


def cmd_report(argv) -> int:
    csv_path = argv[argv.index("--csv") + 1] if "--csv" in argv else None
    tier = float(argv[argv.index("--tier") + 1]) if "--tier" in argv else 0.80

    with db.get_connection() as conn:
        print("pending suggestion rows: %d" % conn.execute(
            "SELECT COUNT(*) FROM link_suggestions WHERE status='pending'").fetchone()[0])
        sel_by_tier = tier_table(conn)
        sel = sel_by_tier.get(tier) or _bulk_select(conn, tier)
        describe(sel, tier)

        if csv_path and sel:
            cols = ["measured_rate", "measured_n", "measured_bucket", "measured_margin",
                    "score", "ticket_platform", "ticket_title", "content_id",
                    "clickup_url", "permalink", "post_id", "suggestion_id"]
            with open(csv_path, "w", newline="", encoding="utf-8") as fh:
                w = csv.DictWriter(fh, fieldnames=cols, extrasaction="ignore")
                w.writeheader()
                for c in sel:
                    w.writerow(c)
            print("\nwrote %s (%d rows)" % (csv_path, len(sel)))
    print("\nNOTHING WAS WRITTEN.")
    return 0


# ---------------------------------------------------------------- qa


def fingerprint():
    """The invariants a read-only QA must not disturb."""
    with db.get_connection() as c:
        mix = tuple(sorted((r[0], r[1]) for r in c.execute(
            "SELECT status, COUNT(*) FROM link_suggestions GROUP BY 1")))
        human = c.execute("SELECT COUNT(*) FROM link_suggestions "
                          "WHERE decided_by LIKE '%@%'").fetchone()[0]
        linked = c.execute("SELECT COUNT(*) FROM posts WHERE source='clickup' "
                           "AND permalink IS NOT NULL").fetchone()[0]
    return mix, human, linked


def cmd_qa(argv) -> int:
    """In-process against the REAL database. pulse sits behind Cloudflare
    Access, so a laptop cannot curl these endpoints without a service token —
    and a token would be verifying Cloudflare, not this change. A bare
    TestClient exercises the real routing table, the real injection and the real
    data, which is where a regression in this work would live. The lifespan does
    NOT run under a bare TestClient (web/api.py:848), so no scheduler starts."""
    before = fingerprint()
    print("BEFORE: status mix %s | human decisions %d | clickup-linked posts %d"
          % (dict(before[0]), before[1], before[2]))

    from fastapi.testclient import TestClient  # noqa: PLC0415
    from web.api import app  # noqa: PLC0415

    client = TestClient(app)      # bare: no lifespan, no scheduler

    print("\n1. THE REVIEWER'S SURFACE (what the human is using right now, and")
    print("   the endpoint this release refactored — so it is checked FIRST):")
    r = client.get("/api/suggestions/counts")
    check("/api/suggestions/counts responds", r.status_code, 200)
    head = (r.json() or {}).get("headline") or {}
    check("the headline carries every number the subheader renders",
          all(k in head for k in ("pending", "pending_high_confidence", "no_match",
                                  "no_match_facebook", "linked", "linked_confirmed_here")),
          True)
    for k in ("pending", "pending_high_confidence", "no_match", "linked"):
        note(k, head.get(k))
    r = client.get("/api/suggestions/queue")
    check("/api/suggestions/queue responds", r.status_code, 200)
    groups = (r.json() or {}).get("groups") or []
    note("queue groups", len(groups))
    check("the queue still returns tickets to review", len(groups) > 0, True)

    print("\n2. THE SINGLE-AFFIRM PATH (read-only probe of the refactor):")
    if groups and (groups[0].get("candidates") or []):
        sid = groups[0]["candidates"][0]["suggestion_id"]
        r = client.post("/api/suggestions/affirm/preview", json={"suggestion_id": sid})
        check("/affirm/preview resolves a real suggestion", r.status_code, 200)
        plan = r.json() or {}
        check("...and returns every field the write reads",
              all(k in plan for k in ("ready", "errors", "warnings", "live_link",
                                      "clickup_task_id", "clickup_write")), True)
        note("plan.ready", plan.get("ready"))
        note("plan.errors", plan.get("errors"))
    else:
        check("a pending suggestion was available to probe", False, True)

    print("\n3. THE BULK PLAN (routed, coherent, read-only):")
    with db.get_connection() as conn:
        tier_table(conn)
    r = client.post("/api/suggestions/bulk/preview", json={"threshold": 0.80})
    check("/bulk/preview responds", r.status_code, 200)
    p80 = r.json() or {}
    for k in ("eligible", "selected", "would_write", "expected_wrong",
              "expected_wrong_pct", "truncated", "limit"):
        note(k, p80.get(k))
    check("every selected row's measured rate clears the threshold",
          all((row.get("measured_rate") or 0) >= 0.80 for row in p80.get("ready", [])), True)
    check("every selected row is rank 0",
          all((row.get("rank") or 0) == 0 for row in p80.get("ready", [])), True)
    check("expected_wrong is the error mass, not a hidden zero",
          (p80.get("expected_wrong") or 0) > 0 if p80.get("would_write") else True, True)
    for b in (p80.get("blocked") or [])[:5]:
        print("     blocked %s -> %s" % (b.get("content_id"), b.get("errors")))
    r = client.post("/api/suggestions/bulk/preview", json={"threshold": 0.40})
    check("a threshold below the floor is refused (422)", r.status_code, 422)

    print("\n4. THE WRITE GATE, IN PRODUCTION, WITHOUT WRITING:")
    r = client.post("/api/suggestions/bulk/apply", json={"threshold": 0.80})
    check("apply with NO token is refused (428)", r.status_code, 428)
    note("expected token", ((r.json() or {}).get("detail") or {}).get("expected_confirm"))
    r = client.post("/api/suggestions/bulk/apply",
                    json={"threshold": 0.80, "confirm": "APPLY 99999 AT 0.80"})
    check("apply with a WRONG-COUNT token is refused (428)", r.status_code, 428)
    r = client.post("/api/suggestions/bulk/apply",
                    json={"threshold": 0.80, "confirm": "APPLY 1 AT 0.50"})
    check("apply with another THRESHOLD's token is refused (428)", r.status_code, 428)

    print("\n5. NOTHING MOVED:")
    after = fingerprint()
    check("the status mix is unchanged", after[0], before[0])
    check("the human decision count is unchanged", after[1], before[1])
    check("the clickup-linked post count is unchanged", after[2], before[2])

    print()
    print("QA PASSED — nothing was written." if not FAILED
          else "%d CHECK(S) FAILED" % FAILED)
    return 1 if FAILED else 0


def main(argv) -> int:
    mode = argv[1] if len(argv) > 1 else ""
    if mode == "report":
        return cmd_report(argv)
    if mode == "qa":
        return cmd_qa(argv)
    print(__doc__)
    return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))

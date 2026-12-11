"""On-demand sync — ONE entry point for the button today and a cron tomorrow.

`request_sync()` is what the POST /api/sync endpoint calls; `run_sync()` is the
plain synchronous job underneath it. A future schedule is a cron invoking the
SAME job (`python -m web.syncjob`) — a config change, not a rework.

The job runs the ingests IN-PLACE against the live DB: the recon
(docs/SYNC-ON-DEMAND.md) found the database already in WAL mode on both local
and the volume, and both ingests committing in short per-batch transactions —
so readers are never blocked, and `busy_timeout` (db.get_connection) makes
concurrent writers queue for milliseconds instead of erroring. The hosted path
always runs ClickUp with --skip-drive-resolve semantics; Drive resolution
stays a local/occasional job.

Safety model:
  * SINGLE-FLIGHT: one job at a time; concurrent requests JOIN the running job
    (the response carries who started it).
  * COOLDOWN: 10 minutes after a COMPLETED sync (failures don't cool down —
    you want to retry after fixing the cause).
  * AUDIT: every run records who triggered it (session email / "cron" / "cli").
  * RESTART HONESTY: state checkpoints to a JSON file next to the DB; if the
    process comes up and the file claims "running", that run is marked
    failed/interrupted rather than haunting the UI forever.
  * Ingest writes the app's OWN database — deliberately NOT gated by
    WRITE_ENABLED (which governs ClickUp writes, unchanged).
"""
from __future__ import annotations

import json
import sys
import threading
import time
import traceback
from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
from typing import Callable, Dict, Optional, Sequence

from db import db

COOLDOWN_S = 600
# Order matters: attribute refreshes assignee->editor credits right after the ClickUp
# ingest (same ticket universe; its alias merges / suppressed-editor purges settle
# BEFORE auto_credit re-lands automated credits); sprout populates posts BEFORE
# auto_credit derives account-level credits from them; air_meta overlays accurate Meta
# (FB/IG) numbers on top of the posts/metrics the earlier sources populated.
# xcsv_sweep pulls the weekly X-classification drop from Drive into the drop dir
# (validated + upserted through the x_text_tweets path); it runs right BEFORE
# x_text_tweets so a landed CSV is re-read with the rest of the dir, and before
# auto_credit so Rule 2 derives from fresh classifications in the SAME sync. An
# unset XCSV_DRIVE_FOLDER_ID / missing OAuth triple is a clean no-op (like publer).
# x_text_tweets loads the weekly X text/video classification (a local CSV drop) that
# auto_credit's Rule 2 reads, so it MUST run before auto_credit. auto_credit only reads
# posts + x_text_tweets and writes our own credits/people, so its position relative to
# air_meta is immaterial.
# air_insights (feature store: daily view trajectories, YT traffic/watch-time, TT
# impression mix) reads the same A.I.R. Postgres after air_meta and maps ids through
# posts, so it too needs sprout populated first; nothing downstream reads its tables yet.
# publer pulls per-post scheduling seats (the shared-channel splitter's feed) and
# classifies post_attribution; it reads posts (sprout must run first) and MUST run
# before auto_credit, which converts the classifications into credits. A missing
# PUBLER_API_TOKEN is a clean no-op (the splitter simply stays empty), never an error.
# title_parse re-derives the structured title_* columns (platform/format/month/hook)
# from the ticket titles the clickup ingest just wrote — pure DB pass, no network —
# so it runs immediately after clickup and before anything that buckets orphans.
# trend_mirror pulls the daily report-mirror files from Drive (Slice B) and runs
# the Slice A ingest+adapter, so it MUST run before trend_corpus/plays — the
# matcher and composer read the trend_report_items rows the adapter just fed.
# Without the GOOGLE_OAUTH_* env triple it is a clean no-op (like publer).
SOURCES = ("clickup", "title_parse", "attribute", "air_taxonomy", "sprout", "sprout_profiles",
           # AFTER sprout, and the order is load-bearing in BOTH directions.
           #
           # After: air_posts builds an in-memory index of every post_key we
           # already hold, then declines anything already present. Running it
           # BEFORE sprout would index a stale key set, so A.I.R. and Sprout
           # would both try to insert the same real post and
           # uq_posts_post_key_metric_src would reject whichever lost the race —
           # arbitrary, and different on every run.
           #
           # Before title_orphans: the cascade matches tickets against the post
           # corpus, so a candidate landed this run must be visible to it this
           # run, not next.
           "air_posts",
           "air_replica",
           "rekey_to_air",
           # Ticket-side creative runtime from Drive. Independent of the post
           # corpus (it reads content.source_drive_url, writes
           # content.drive_duration_secs), so its only ordering requirement is
           # BEFORE title_orphans — the matcher's duration signal needs both
           # halves present in the same run to fire at all.
           # Enrichment, not ingestion: fills posts.duration_secs for rows we
           # ALREADY hold. Must follow air_posts so this run's new rows are
           # reachable, and precede title_orphans so the matcher sees the filled
           # column this run. Unflagged, like the other A.I.R. enrichment passes
           # (air_meta, air_insights) — it creates nothing and overwrites nothing.
           "air_durations",
           # BEFORE drive_durations (which reads content.source_drive_url) and
           # before title_orphans/suggest_links, so a link recovered this run is
           # visible to the duration probe and the matcher in the SAME run.
           # After air_posts/air_replica so the UNLINKED test sees fresh posts.
           "drive_links",
           "drive_durations",
           "graph_weekly", "air_insights", "publer", "auto_credit", "trend_mirror",
           "transcript_sweep", "trend_corpus", "plays",
           # LAST on purpose: the text-tier orphan cascade re-matches unlinked
           # tickets against the post corpus, so it must see this run's fresh
           # ClickUp tickets AND fresh Sprout posts, not last run's.
           "title_orphans", "suggest_links")

# What the DASHBOARD'S "Sync now" button asks for (operator, 2026-09-24).
#
# It used to ask for all of SOURCES, so one click reached out to Sprout, Publer,
# the Meta Graph and Google Drive. The direction is that Pulse sits DOWNSTREAM
# of A.I.R.: any manual one-off pull from a platform happens IN A.I.R., where the
# post dataset lives and where a hand-run sync is a deliberate act on the master
# copy. A dashboard button that fans out to five vendors on behalf of whoever
# clicked it is the opposite of that.
#
# So the button now pulls Pulse's own two upstreams and re-derives locally:
#   clickup / title_parse / attribute  — the ticket side, which is Pulse's own
#                                        job and nobody else's
#   air_replica / air_durations / air_insights — A.I.R.'s current state, read-only
#   rekey_to_air / suggest_links       — pure local derivations over what arrived
#
# Deliberately absent: sprout, sprout_profiles, publer, graph_weekly, air_meta,
# and the Drive sweeps. The scheduled daily tick still runs its own list; this
# constant governs the human-clicked path only. The CLI (`python -m web.syncjob
# <sources...>`) can still name any source explicitly.
REFRESH_SOURCES = ("clickup", "title_parse", "attribute", "air_taxonomy",
                   "air_replica", "air_durations", "air_insights",
                   "rekey_to_air", "suggest_links")
# NOTE: drive_durations is deliberately NOT here. It probes Google Drive, and the
# button must never reach a vendor on a user's behalf — tests/web/test_sync.py
# enforces that and caught the first attempt at this change. It goes on the daily
# tick instead.

_lock = threading.Lock()
_state: dict = {"state": "idle"}
_loaded = False


def _now() -> float:
    return time.time()


def _iso(ts: Optional[float] = None) -> str:
    return datetime.fromtimestamp(ts if ts is not None else _now(),
                                  tz=timezone.utc).isoformat(timespec="seconds")


def _state_path() -> Path:
    import os  # noqa: PLC0415

    override = os.environ.get("SYNC_STATE_PATH")
    if override:
        return Path(override)
    db_dir = db.get_db_path().parent
    if str(db_dir) == "/data":
        return db_dir / "sync_state.json"  # the volume — survives redeploys
    p = Path(__file__).resolve().parent.parent / "var"
    p.mkdir(parents=True, exist_ok=True)
    return p / "sync_state.json"


def _persist() -> None:
    try:
        _state_path().write_text(json.dumps(_state, indent=1))
    except OSError as exc:
        print(f"[sync] state persist failed: {exc}", file=sys.stderr)


def _load_once() -> None:
    """First touch per process: pick up the checkpoint, and turn a stale
    'running' (a previous container died mid-job) into an honest failure."""
    global _loaded, _state
    if _loaded:
        return
    _loaded = True
    try:
        if _state_path().is_file():
            _state = json.loads(_state_path().read_text())
    except (OSError, json.JSONDecodeError):
        _state = {"state": "idle"}
    if _state.get("state") == "running":
        _state = {**_state, "state": "failed",
                  "error": "interrupted — the server restarted mid-sync",
                  "finished_at": _iso()}
        _persist()


# ---- the actual source runners (patchable in tests) ----
def _run_clickup() -> None:
    from ingest import clickup  # noqa: PLC0415 — heavy import, job-time only

    st: dict = {}
    rc = clickup.run(limit=None, dry_run=False, list_filter=None, skip_drive_resolve=True,
                     stats_out=st)
    if rc != 0:
        raise RuntimeError(f"clickup ingest exited {rc}")
    # UNITS = tickets seen. ClickUp is Pulse's OWN upstream — nobody else
    # supplies tickets — so a run that sees zero is broken, not quiet: a revoked
    # token, a renamed list, a changed folder id. That is the failure the ledger
    # could not see, and the shape of the one that already happened (the sync
    # reported ok: True nightly while resolving zero Drive links for months).
    return int(st.get("tickets_seen") or 0)


def _run_title_parse() -> None:
    from ingest import title_parse  # noqa: PLC0415

    rc = title_parse.run(dry_run=False)
    if rc != 0:
        raise RuntimeError(f"title_parse exited {rc}")


def _run_transcript_sweep() -> None:
    # Weekly Drive drop -> validated shard on the volume index dir. Ordered
    # BEFORE trend_corpus/plays in SOURCES so a landed shard re-cascades in the
    # same sync (the fingerprint moved; the matcher rebuilds on first use).
    from ingest import drive_folder, transcript_sweep  # noqa: PLC0415

    if not drive_folder.configured():
        print("[sync] transcript_sweep: GOOGLE_OAUTH_* not set — skipping (clean no-op)")
        return
    out = transcript_sweep.sweep()
    if out["alerts"]:
        # Upstream weather, not sync-machinery failure — same policy as
        # trend_mirror: the alert() seam and the coverage_through stamps carry
        # the signal; the refused-version memo prevents an instant-retry
        # flip-flop, so painting the whole sync failed would only confuse.
        print(f"[sync] transcript_sweep: {len(out['alerts'])} alert(s): "
              f"{', '.join(out['alerts'])} — see ALERT lines; the coverage "
              "stamp on receipts is the user-facing signal.")


def _run_trend_corpus() -> None:
    # DOWNSTREAM-DARK + audit-gated: off unless TREND_CORPUS_MATCH_ENABLED is set, so it
    # does not silently start matching on deploy before the precision audit clears. When
    # enabled it writes only the trend_corpus_matches table (no consumer yet).
    from ingest import trend_corpus  # noqa: PLC0415

    if not trend_corpus.enabled():
        return
    rc = trend_corpus.run(dry_run=False)
    if rc != 0:
        raise RuntimeError(f"trend_corpus exited {rc}")


def _run_plays() -> None:
    # The first consumer of trend_corpus_matches — composes plays right after the
    # matcher runs. Same gate (plays are a pure derivation of matches); when the
    # flag is off or no matches exist it is a clean no-op.
    from ingest import plays  # noqa: PLC0415

    if not plays.enabled():
        return
    rc = plays.run(dry_run=False)
    if rc != 0:
        raise RuntimeError(f"plays exited {rc}")


def _run_attribute() -> None:
    from ingest import attribute  # noqa: PLC0415

    # Default (assignee-only) pass: no per-ticket comment fetches, no Drive calls —
    # hosted-safe and fast, exactly the semantics the dashboard's write-through mirror
    # applies at ticket creation. The W27 numbers-QA found editor credits stale wherever
    # this only ran manually, so it now refreshes every sync.
    rc = attribute.run(limit=None, dry_run=False, list_filter=None,
                       resolve_asset_fallback=False)
    if rc != 0:
        raise RuntimeError(f"attribute exited {rc}")


def _run_sprout() -> None:
    from ingest import sprout  # noqa: PLC0415

    st: dict = {}
    rc = sprout.run(stats_out=st)
    if rc != 0:
        raise RuntimeError(f"sprout ingest exited {rc}")
    # UNITS = posts seen across profiles. Zero means the capture stopped —
    # expired token, emptied profile list — not a quiet day.
    return int(st.get("posts_seen") or 0)


def _run_sprout_profiles() -> None:
    from ingest import sprout_profiles  # noqa: PLC0415

    rc = sprout_profiles.run()
    if rc != 0:
        raise RuntimeError(f"sprout_profiles ingest exited {rc}")


def _run_graph_weekly() -> None:
    from ingest import graph_weekly  # noqa: PLC0415

    rc = graph_weekly.run()  # honest no-op (rc=0) without META_SYSTEM_USER_TOKEN
    if rc != 0:
        raise RuntimeError(f"graph_weekly exited {rc}")



def _run_air_insights() -> None:
    from ingest import air_insights  # noqa: PLC0415

    rc = air_insights.run()  # honest no-op (rc=0) without AIR_DATABASE_URL
    if rc != 0:
        raise RuntimeError(f"air_insights ingest exited {rc}")




# Publer lookback. The feed is a SCHEDULING view, so a rolling window is the
# right shape; PUBLER_SINCE pins an explicit date for a backfill, and
# PUBLER_ACCOUNTS narrows to specific account ids (empty = all of them).
PUBLER_LOOKBACK_DAYS = int(os.environ.get("PUBLER_LOOKBACK_DAYS") or 45)


def _publer_since() -> str:
    raw = (os.environ.get("PUBLER_SINCE") or "").strip()
    if raw:
        return raw
    return (datetime.now(timezone.utc).date()
            - timedelta(days=PUBLER_LOOKBACK_DAYS)).isoformat()


def _publer_accounts():
    ids = [x.strip() for x in (os.environ.get("PUBLER_ACCOUNTS") or "").split(",") if x.strip()]
    return ids or None


def _run_publer() -> int:
    """Per-post scheduling seats — the shared-channel splitter's feed.

    🔴 THIS PHASE RAISED NameError ON EVERY RUN until 2026-10-03. It called
    `publer.sync(PUBLER_SINCE, PUBLER_ACCOUNTS)` and NEITHER NAME WAS EVER
    DEFINED anywhere in the repo. publer_seats (10 rows) and post_attribution
    (1,530 rows) show it worked once, so this was a regression that then sat
    there: the sync printed a traceback to stderr and carried on, and nothing
    read stderr.

    The job ledger (web/job_health) found it within a day of existing — the
    canary went red on `job_health: not OK: publer` and the ledger row carried
    the NameError verbatim. That is precisely the failure class the ledger was
    built for, caught on its first real outing.
    """
    if not os.environ.get("PUBLER_API_TOKEN"):
        print("[sync] publer: PUBLER_API_TOKEN not set — skipping (clean no-op)")
        return 0
    from ingest import publer  # noqa: PLC0415

    summary = publer.sync(_publer_since(), _publer_accounts()) or {}
    print(f"[sync] publer: {summary}")
    return int(summary.get("fetched") or 0)


def _run_auto_credit() -> None:
    from ingest import auto_credit  # noqa: PLC0415

    rc = auto_credit.run()
    if rc != 0:
        raise RuntimeError(f"auto_credit exited {rc}")


def _run_trend_mirror() -> None:
    from ingest import drive_folder, trend_pull  # noqa: PLC0415

    if not drive_folder.configured():
        print("[sync] trend_mirror: GOOGLE_OAUTH_* not set — skipping (clean no-op)")
        return
    out = trend_pull.pull()
    if out["alerts"]:
        # Upstream weather, not sync-machinery failure: the alert() seam and
        # the /trends staleness banner carry the signal. Raising here would
        # paint the WHOLE sync failed for a condition the other 13 sources
        # don't share (and the refused-file memo would make an instant retry
        # read 'done' — a confusing flip-flop for the same upstream state).
        print(f"[sync] trend_mirror: {len(out['alerts'])} alert(s): "
              f"{', '.join(out['alerts'])} — see ALERT lines; the /trends "
              "staleness banner is the user-facing signal.")


def _run_air_durations() -> None:
    """Fill posts.duration_secs from A.I.R. for posts we already hold.

    air_posts only INSERTS rows whose post_key is new — 17,711 of 88,604 in the
    2025-01-01 preview. The other 57,262 arrive from Sprout first, and A.I.R.
    knows many of their runtimes. Without this pass the duration signal covered
    only A.I.R.-originated candidates, so a ticket with a perfectly good Drive
    duration scored no bonus purely because its match happened to come from
    Sprout.

    Matches on post_key (the dedup index's own canonical id), fills only NULLs,
    never overwrites. A clean no-op without AIR_DATABASE_URL.
    """
    from ingest import air_durations  # noqa: PLC0415 — optional psycopg2 path

    stats = air_durations.run()
    if stats.get("skipped"):
        print(f"[sync] air_durations skipped: {stats['skipped']}")
        return
    print(f"[sync] air_durations: filled {stats['updated']} of "
          f"{stats['matched']} matched ({stats['already_had']} already had one)")


def _run_drive_links() -> None:
    """Resolve the Drive link for in-scope tickets that are still missing one.

    WHY THIS IS A PHASE AND NOT A FLAG FLIP. _run_clickup() passes
    skip_drive_resolve=True, and the honest fix looks like removing it — but
    resolve_drive_link() makes up to 2 EXTRA ClickUp calls per ticket, and the
    bulk pass streams thousands of tickets of which ~95% already have a link.
    Flipping the flag would pay that cost on every ticket every night to fix a
    minority. This phase pays it only on rows that are actually missing a link.

    THE POPULATION IS THE MATCHER'S OWN (operator, 2026-10-01): `complete` and
    `ready to post`, UNLINKED only, taken from matchable_orphan_where() rather
    than restated here. A ticket a human already linked is finished work and is
    never probed.

    Bounded like drive_durations: MAX_PER_RUN newest-first, so a backlog drains
    over several syncs instead of in one burst, and new tickets always get the
    budget first. No CLICKUP_API_TOKEN is a clean no-op, like publer.
    """
    from ingest import drive_link_backfill  # noqa: PLC0415

    if not os.environ.get("CLICKUP_API_TOKEN"):
        print("[sync] drive_links: no CLICKUP_API_TOKEN — skipping (no-op).")
        return 0
    cap = int(os.environ.get("DRIVE_LINK_RESOLVE_MAX_PER_RUN") or 200)
    stats = drive_link_backfill.run(
        scope="corpus", chunk_size=25, limit=cap, resume=False,
        checkpoint=str(Path(os.environ.get("DATA_DIR") or "/data")
                       / "drive_link_sync_progress.json"))
    print(f"[sync] drive_links: {stats.get('targets', 0)} missing a link (cap {cap}), "
          f"resolved {stats.get('resolved', 0)}, wrote {stats.get('written', 0)}, "
          f"none found {stats.get('no_link', 0)}, errors {stats.get('errors', 0)}; "
          f"from {stats.get('by_source')}")
    return int(stats.get("written") or 0)


def _run_drive_durations() -> None:
    """Probe Drive for the TICKET-side video duration (ingest/drive_durations.py).

    Bounded by construction — MAX_PER_RUN files, a per-request delay, and a
    recheck window — so a 900-ticket backlog drains over several syncs instead of
    hammering a per-user-quota API in one pass. Gated by DRIVE_DURATIONS_ENABLED;
    a missing flag, or an unconfigured Drive, is a clean no-op rather than a
    failed source.
    """
    from ingest import drive_durations  # noqa: PLC0415 — optional Drive path

    if not drive_durations.enabled():
        print("[sync] drive_durations: DRIVE_DURATIONS_ENABLED not set — skipping (no-op).")
        return
    stats = drive_durations.run()
    if stats.get("skipped"):
        print(f"[sync] drive_durations skipped: {stats['skipped']}")
        return
    print(f"[sync] drive_durations: probed {stats['probed']}, "
          f"{stats['with_duration']} with a duration, {stats['errors']} errors; "
          f"notes {stats.get('by_note')}")


def _run_air_posts() -> None:
    """Land A.I.R.-only posts as matcher CANDIDATES (not as metric rows).

    WHY THIS IS SAFE TO RUN ON EVERY SYNC
    -------------------------------------
    Four independent properties, each verified rather than assumed:

    1. NO DUPLICATE POSTS. `uq_posts_post_key_metric_src` is a unique index over
       posts.post_key scoped to source IN ('sprout','air'). It is live in
       production with index_blocked_by: 0. A post Sprout already holds cannot
       fork into a second row — the database refuses it even if this ingest's
       in-memory check somehow misses.

    2. NO DOUBLE-COUNTED METRICS. These rows carry NO post_metrics. Every
       metric-bearing surface in web/api.py reaches posts through
       `JOIN lm ON lm.post_id = p.post_id` — an INNER join to the latest-metrics
       CTE — so a row with no metrics is not merely uncounted, it is not
       selected. Checked at api.py:673, 734, 1543, 1557, 1816, 1888. The two
       posts-readers that do NOT inner-join are scoped past these rows anyway:
       :386 correlates on a specific content_id (A.I.R. shells carry their own
       synthetic `air:<plat>:<id>`, never a ticket's) and :1455 filters
       `p.source = 'sprout'` explicitly.

    3. NO TICKET-PIPELINE CONTAMINATION. The companion content shells are written
       `pipeline='alt'` (db/schema.sql:46-48), which is what keeps them out of
       orphan candidates, needs-asset and review. An earlier cut wrote 'main' and
       put 29,083 caption shells into the ticket pipeline.

    4. IT REFUSES ITSELF ON DRIFT. `air_posts.run()` pre-flights the brand->tier
       mapping and returns without writing when zero in-portfolio rows would tier
       'main' — the failure mode PR #89 shipped, where a wrong constant produced
       a plausible-looking run.

    Gated by AIR_POSTS_ENABLED. Unset -> clean no-op, so wiring it here does not
    turn it on; the flag does.
    """
    from ingest import air_posts  # noqa: PLC0415 — optional psycopg2 path

    if not air_posts.enabled():
        print("[sync] air_posts: AIR_POSTS_ENABLED not set — skipping (no-op).")
        return
    stats = air_posts.run()
    if stats.get("skipped"):
        # A refusal is not a crash: the sync continues with the corpus it has.
        # But it must be LOUD, because the visible symptom of the drift it
        # guards against is "everything looks fine".
        print(f"[sync] air_posts REFUSED: {stats['skipped']}")
        return
    print(f"[sync] air_posts: inserted {stats.get('inserted', 0)}, "
          f"already held {stats.get('already_held', 0)}, "
          f"out of portfolio {stats.get('out_of_portfolio', 0)}")


def _run_air_taxonomy() -> None:
    """Re-read A.I.R.'s Portfolio->Brand->Handle matrix (web/air_taxonomy).

    The dashboard's tiers ARE A.I.R.'s brands, and it reads them live rather than
    restating them. This run is not what makes that work — every request already
    falls back through the cache — it is what keeps the volume's last-good file
    CURRENT, so a container that cold-starts while A.I.R. is down renders today's
    taxonomy instead of last week's. Cheap, and it fails soft: a taxonomy that
    cannot be refreshed is never worth failing a sync over.
    """
    from web import air_taxonomy  # noqa: PLC0415 — requests dep, run-time only

    st = air_taxonomy.refresh()
    if st.get("error"):
        print(f"[sync] air_taxonomy: {st['error']} — serving {st['source']}.", file=sys.stderr)
    for msg in st.get("drift") or []:
        print(f"[sync] air_taxonomy DRIFT: {msg}", file=sys.stderr)


def _run_air_replica() -> None:
    """The ONE A.I.R.-derived writer of posts + post_metrics (ingest/air_replica): every
    FounderHQ-portfolio post on every platform A.I.R. tracks, A.I.R.'s current metrics and
    its daily lifetime views. Gate 2 of the clean-up: runs BESIDE the Sprout/Kliper writers
    (never fighting the one-metric-row-per-key index) until the parity report clears the
    cut-over. Off unless AIR_REPLICA_ENABLED is truthy; the run says so."""
    from ingest import air_replica  # noqa: PLC0415 — psycopg2 path, run-time only

    st = air_replica.run()
    if st.get("skipped"):
        print(f"[sync] air_replica: {st['skipped']} — skipped (nothing written).", file=sys.stderr)
        return 0
    # A.I.R. posts READ is the honest unit here: it is what this phase consumed,
    # and it is zero only if the replica genuinely saw nothing.
    return int(st.get("air_posts_read") or 0)


def _run_rekey_to_air() -> None:
    """Gate 3 (ingest/rekey_to_air): Sprout-held post keys become A.I.R. identities and every
    reference follows, so Gate 4 can delete the Sprout writer without losing a key or a metric.
    One-shot and idempotent; off unless AIR_REKEY_ENABLED is truthy (the run plans and says so)."""
    from ingest import rekey_to_air  # noqa: PLC0415

    st = rekey_to_air.run()
    if st.get("skipped"):
        print(f"[sync] rekey_to_air: {st['skipped']} — planned only.", file=sys.stderr)


def _run_title_orphans() -> None:
    """Re-run the TEXT-tier orphan cascade into match_proposals.

    WHY THIS IS A SYNC SOURCE NOW
    -----------------------------
    The cascade was a manual script, and it shows: production's queue was
    generated 2026-06-10 and had not been re-run for 72 days. In that window it
    had produced 1,934 cases, 586 matches, and 545 HUMAN ACCEPTS — the
    human-in-the-loop loop works and is used. It just went stale, because
    nothing ran it. Every ticket that reached `complete` after 2026-06-10 has
    never been offered to a reviewer.

    So the fix is not matcher work. It is making the job run.

    ONLY THE TEXT TIER. `scripts/run_orphans.py` (the visual IG cascade)
    DROP-rebuilds match_proposals, which would destroy every accept stamp in the
    table — its own docstring calls that "the one hazard". It must NEVER be
    wired here. `run_title_orphans` is safe by construction: every DELETE it
    issues carries `AND accepted_at IS NULL`, and it re-checks stamps inside the
    same transaction, so an accepted case survives even if a human accepts it
    mid-run.

    no_backup=True. The script's own backup makes a WAL-safe copy of the
    database beside itself; the volume holds 5.4 GB and filling it takes the app
    down. Off-site backup is `ingest/backup_r2.py`'s job, and it snapshots to
    container temp with a free-space check precisely so this never happens.

    OFF BY DEFAULT: TITLE_ORPHANS_ENABLED must be truthy. A no-op says so rather
    than reporting a silent success.
    """
    import os  # noqa: PLC0415

    if (os.environ.get("TITLE_ORPHANS_ENABLED") or "").strip().lower() not in (
            "1", "true", "yes", "on"):
        print("[sync] title_orphans: TITLE_ORPHANS_ENABLED is not set — skipped "
              "(no proposals written).", file=sys.stderr)
        return
    from scripts.run_title_orphans import run as _run  # noqa: PLC0415 — heavy matcher stack

    rc = _run(apply=True, no_backup=True)
    if rc != 0:
        raise RuntimeError(f"title_orphans exited {rc}")


def _run_suggest_links() -> None:
    """Score `complete` tickets with no Live Link against live posts and write the
    proposals to link_suggestions (matcher/suggest_links). Runs AFTER title_orphans:
    it must see this run's fresh tickets and A.I.R. candidates, and only the tickets
    the cascade could not claim.

    The scoring is A.I.R.'s served matcher (matcher/air_client). A run that cannot
    reach it RAISES — the sync marks the source failed rather than writing an empty
    proposal set that would read as "nothing matched".

    OFF BY DEFAULT: SUGGEST_LINKS_ENABLED must be truthy; the runner says so instead
    of reporting a silent success. Never writes to ClickUp — an affirm in the Review
    Queue is the only write, through the same path /api/review/accept uses.
    """
    from matcher import suggest_links as SL  # noqa: PLC0415 — heavy path, run-time only

    # Same opt-in switch as the CLI: SUGGEST_LINKS_SCOPE=asset_expected adds
    # `ready to post`. Default stays `complete` — the pilot population.
    stats = SL.run(dry_run=False, statuses=SL.scope_from_name())
    if stats.get("skipped"):
        print(f"[sync] suggest_links: {stats['skipped']} — skipped (no proposals written).",
              file=sys.stderr)
        return 0
    print(f"[sync] suggest_links: {stats['tickets']} tickets, {stats['suggested']} suggested, "
          f"{stats['review']} review, {stats['written']} written, {stats['superseded']} superseded "
          f"(A.I.R. model {stats['air_model_version']}, tau {stats['tau']})")
    return int(stats.get("tickets") or 0)


RUNNERS: Dict[str, Callable[[], None]] = {
    "clickup": _run_clickup,
    "title_parse": _run_title_parse,
    "attribute": _run_attribute,
    "sprout": _run_sprout,
    "sprout_profiles": _run_sprout_profiles,
    "air_posts": _run_air_posts,
    "air_taxonomy": _run_air_taxonomy,
    "air_replica": _run_air_replica,
    "rekey_to_air": _run_rekey_to_air,
    "air_durations": _run_air_durations,
    "drive_links": _run_drive_links,
    "drive_durations": _run_drive_durations,
    "graph_weekly": _run_graph_weekly,
    "air_insights": _run_air_insights,
    "publer": _run_publer,
    "auto_credit": _run_auto_credit,
    "trend_mirror": _run_trend_mirror,
    "transcript_sweep": _run_transcript_sweep,
    "trend_corpus": _run_trend_corpus,
    "plays": _run_plays,
    "title_orphans": _run_title_orphans,
    "suggest_links": _run_suggest_links,
}


def _record_run(job: str, started: float, ok: bool, units, seconds: float,
                error: Optional[str], triggered_by: str) -> None:
    """Append one row of what this phase ACTUALLY DID.

    `units` is the whole point. The old summary said {"ok": true} and nothing
    else, so a phase that accomplished nothing read identically to one that
    worked — which is how Drive-link resolution stayed switched off for months
    and the matcher's visual signal stayed dark for five weeks. A runner that
    returns an int reports its work; one that returns None records NULL, which
    web/job_health reports honestly as "not instrumented" rather than as zero.

    Never fatal: a ledger that breaks the sync would be worse than no ledger.
    """
    try:
        conn = db.get_connection()
        try:
            conn.execute(
                "INSERT INTO job_runs(job, started_at, finished_at, ok, units, seconds, "
                "error, triggered_by) VALUES (?,?,?,?,?,?,?,?)",
                (job, _iso(started), _iso(), 1 if ok else 0,
                 int(units) if isinstance(units, (int, float)) and not isinstance(units, bool) else None,
                 round(seconds, 2), error, triggered_by))
            conn.commit()
        finally:
            conn.close()
    except Exception as exc:  # noqa: BLE001
        print(f"[sync] job ledger write failed for {job}: {exc!r}", file=sys.stderr)


def run_sync(sources: Sequence[str] = SOURCES, triggered_by: str = "cli") -> dict:
    """The synchronous job: run each source, record per-source outcome, update
    the shared state. Returns the final state dict. Cron/CLI call this
    directly; the API calls it on a background thread via request_sync()."""
    global _state
    summary: dict = {}
    started = _now()
    for src in sources:
        t0 = _now()
        try:
            units = RUNNERS[src]()
            summary[src] = {"ok": True, "seconds": round(_now() - t0), "units": units}
            _record_run(src, t0, True, units, _now() - t0, None, triggered_by)
        except Exception as exc:  # noqa: BLE001 — the job must report, not die
            err = f"{type(exc).__name__}: {exc}"
            summary[src] = {"ok": False, "seconds": round(_now() - t0), "error": err}
            _record_run(src, t0, False, None, _now() - t0, err, triggered_by)
            print(f"[sync] {src} failed:\n{traceback.format_exc()}", file=sys.stderr)
        with _lock:
            if _state.get("state") == "running":
                _state["summary"] = dict(summary)
                _persist()
    invalidate_freshness()   # a sync is the only thing that moves these stamps
    failed = [s for s, r in summary.items() if not r["ok"]]
    with _lock:
        _state = {
            "state": "failed" if failed else "done",
            "sources": list(sources),
            "started_by": triggered_by,
            "started_at": _iso(started),
            "finished_at": _iso(),
            "elapsed_s": round(_now() - started),
            "summary": summary,
            "error": ("; ".join(f"{s}: {summary[s]['error']}" for s in failed) or None),
        }
        _persist()
    return dict(_state)


def status() -> dict:
    """Current job state, with live elapsed/cooldown numbers computed in."""
    _load_once()
    with _lock:
        out = dict(_state)
    if out.get("state") == "running" and out.get("started_at"):
        started = datetime.fromisoformat(out["started_at"]).timestamp()
        out["elapsed_s"] = round(_now() - started)
    if out.get("state") == "done" and out.get("finished_at"):
        finished = datetime.fromisoformat(out["finished_at"]).timestamp()
        remaining = COOLDOWN_S - (_now() - finished)
        if remaining > 0:
            out["cooldown_remaining_s"] = round(remaining)
    return out


def request_sync(sources: Optional[Sequence[str]] = None,
                 triggered_by: str = "unknown") -> dict:
    """The button's path: start the job on a daemon thread unless one is
    running (join it) or the cooldown is active (report it)."""
    global _state
    _load_once()
    # An unrecognised name falls back to REFRESH_SOURCES, not to every source: a
    # typo must never be the thing that fans a click out to five vendor APIs.
    wanted = tuple(s for s in (sources or REFRESH_SOURCES) if s in SOURCES) or REFRESH_SOURCES
    with _lock:
        if _state.get("state") == "running":
            return {**_state, "joined": True}
        if _state.get("state") == "done" and _state.get("finished_at"):
            finished = datetime.fromisoformat(_state["finished_at"]).timestamp()
            remaining = COOLDOWN_S - (_now() - finished)
            if remaining > 0:
                return {**_state, "state": "cooldown",
                        "cooldown_remaining_s": round(remaining)}
        _state = {"state": "running", "sources": list(wanted),
                  "started_by": triggered_by, "started_at": _iso(),
                  "summary": {}}
        _persist()
        # Snapshot BEFORE the thread starts: a successful start always reports
        # "running", even if the job outraces the response (instant in tests).
        # The live truth is one status() poll away.
        snapshot = dict(_state)
    threading.Thread(target=run_sync, args=(wanted, triggered_by),
                     daemon=True, name="sync-job").start()
    return snapshot


_FRESH_CACHE: dict = {"at": 0.0, "value": None}
# The stamps move ONLY when a sync writes, and the sync runs once a day. The
# dashboard polls /api/sync/status ~9x a minute, forever.
FRESHNESS_TTL_S = 60.0


def invalidate_freshness() -> None:
    """Drop the cache so the next poll recomputes. Called when a sync finishes —
    the one moment the stamps can actually have moved."""
    _FRESH_CACHE["at"] = 0.0
    _FRESH_CACHE["value"] = None


def freshness(force: bool = False) -> dict:
    """Real per-source data timestamps for the sidebar stamps.

    CACHED, because this was 99.6% of the dashboard's entire request load.
    Measured 2026-10-03: status() is 1.2ms and freshness() was 316.9ms, of which
    218ms was a single MAX(captured_at) over post_metrics — 7.67M rows, with no
    index that can serve a MAX (idx_metrics_src_post_cap leads on
    (source_system, post_id), so SQLite walks every post for that source). The
    dashboard polled it 199 times in 22 minutes, which was 199 full scans of a
    7.67M-row table to redraw a stamp that changes once a day.

    `air_meta` is gone: it was Path A, superseded by air_replica, and its stamp
    was actively misleading — 793 HOURS old on 2026-09-26 and read as a broken
    feed, when the feed had simply been replaced. `air` is the A.I.R. spine now.
    """
    now = _now()
    if not force and _FRESH_CACHE["value"] is not None \
            and (now - _FRESH_CACHE["at"]) < FRESHNESS_TTL_S:
        return dict(_FRESH_CACHE["value"])
    out = {"clickup": None, "sprout": None, "air": None}
    try:
        conn = db.get_connection()
        try:
            r = conn.execute(
                "SELECT MAX(ingested_at) FROM posts WHERE source = 'clickup'").fetchone()
            out["clickup"] = r[0]
            r = conn.execute(
                "SELECT MAX(captured_at) FROM post_metrics WHERE source_system = 'sprout'").fetchone()
            out["sprout"] = r[0]
            r = conn.execute(
                "SELECT MAX(captured_at) FROM post_metrics WHERE source_system = 'air'").fetchone()
            out["air"] = r[0]
        finally:
            conn.close()
        _FRESH_CACHE.update(at=now, value=dict(out))
    except Exception as exc:  # noqa: BLE001 — stamps are decoration, never a 500
        print(f"[sync] freshness failed: {exc!r}", file=sys.stderr)
    return out


def data_version() -> str:
    """Cache-busting token for derived read caches (e.g. /api/movers).

    Backed by the sync checkpoint file's mtime. `run_sync` rewrites that file on every sync
    start / per-source checkpoint / completion, and post_metrics is ONLY ever written by the
    sync path — so the mtime changes whenever the data movers depends on could change. This
    holds even under day-anchored `captured_at` + in-place ON CONFLICT updates (where
    MAX(captured_at) would NOT move), because the mtime is wall-clock per run. The file lives
    on the shared /data volume, so the token is consistent across workers and the cron process
    and survives redeploys. Read FRESH from disk (not the per-process-stale in-memory _state).
    Returns "0" when no sync has run on this deployment yet."""
    import os  # noqa: PLC0415

    try:
        return str(os.stat(_state_path()).st_mtime_ns)
    except OSError:
        return "0"


if __name__ == "__main__":
    # Cron/CLI path: run synchronously, print the summary, exit nonzero on failure.
    srcs = tuple(a for a in sys.argv[1:] if a in SOURCES) or SOURCES
    _load_once()
    with _lock:
        _state = {"state": "running", "sources": list(srcs), "started_by": "cli",
                  "started_at": _iso(), "summary": {}}
        _persist()
    final = run_sync(srcs, triggered_by="cli")
    print(json.dumps(final, indent=1))
    raise SystemExit(0 if final["state"] == "done" else 1)

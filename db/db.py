"""SQLite connection + schema bootstrap for the attribution dashboard.

This module is the single entry point for opening the local store and for
(re-)applying the schema. It is deliberately small: the rest of the pipeline
imports `get_connection()` and trusts `init_db()` to have run.

Read-only against every external system — the only thing we ever write to is
this local SQLite file.
"""

from __future__ import annotations

import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional
from zoneinfo import ZoneInfo

from dotenv import load_dotenv

# Load .env if one exists. We never write it; this only makes ATTRIBUTION_DB_PATH
# overridable per-environment without hardcoding a path.
load_dotenv()

PROJECT_ROOT = Path(__file__).resolve().parent.parent
SCHEMA_PATH = PROJECT_ROOT / "db" / "schema.sql"
DEFAULT_DB_PATH = PROJECT_ROOT / "attribution.db"

# --------------------------------------------------------------------------- #
# THE WEEK-CONVENTION DAY FUNCTION — single-sourced (team decision 2026-07-21,
# council-approved). Every Sun–Sat week-scoped surface (deck counts/cadence/
# format split, performer pools, trial classification, 10-week Posts, Weekly
# Posting board, drivers' stability windows) derives a post's day from HERE, so
# no surface can disagree. Registered as the SQL function `week_day(published_at)`
# on every connection both factories hand out (db.get_connection + web.api.db_conn).
#
#   v2 (default) — America/New_York calendar days, DST-aware via zoneinfo (never a
#        fixed offset): the team plans, posts, and reads the week in ET.
#   v1 — the pre-2026-07-21 UTC date prefix, reproducible for historical audit
#        reference (the W27=29 / W28=44 trial audits derive under v1) by setting
#        WEEK_CONVENTION=1.
#
# Deliberately UNCHANGED by this convention (owned debt, logged in
# docs/WEEKLY-DECK.md): the generic non-week date filters (Overview "Last 30
# days", movers, /api/split) still bucket by UTC date prefix.
# web/deck_sentinels.py RESTATES this function (never imports it) — the twins
# move in the same commit or generation refuses; that is the guard working.
WEEK_CONVENTION_DEFAULT = "2"
WEEK_TZ = ZoneInfo("America/New_York")


def week_convention_version() -> str:
    """'2' (ET weeks) unless WEEK_CONVENTION=1 pins the historical UTC behavior."""
    return "1" if (os.environ.get("WEEK_CONVENTION") or "").strip() == "1" \
        else WEEK_CONVENTION_DEFAULT


def week_convention_label() -> str:
    """The human-facing stamp ('week_convention: ET (v2)') for deck + preview copy."""
    return ("week_convention: ET (v2)" if week_convention_version() == "2"
            else "week_convention: UTC (v1)")


def week_day(published_at: Optional[str]) -> Optional[str]:
    """The week-membership calendar day of an ISO timestamp under the active
    convention (v2: America/New_York; v1: the UTC date prefix). Naive stamps are
    UTC; an unparseable stamp keeps its date prefix rather than raising (a bad
    row must degrade, never take a query down)."""
    if not published_at:
        return None
    if week_convention_version() == "1":
        return published_at[:10] or None
    try:
        dt = datetime.fromisoformat(published_at.strip().replace("Z", "+00:00"))
    except ValueError:
        return published_at[:10] or None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(WEEK_TZ).date().isoformat()


def register_week_day(conn: sqlite3.Connection) -> None:
    """Make `week_day(...)` callable from SQL on this connection. deterministic=True
    is safe: for a fixed WEEK_CONVENTION the mapping is pure (the env var is
    process-stable; tests that flip it open fresh connections)."""
    conn.create_function("week_day", 1, week_day, deterministic=True)


def get_db_path() -> Path:
    """Resolve the database path, allowing an env override."""
    override = os.environ.get("ATTRIBUTION_DB_PATH")
    return Path(override).expanduser() if override else DEFAULT_DB_PATH


def volume_path(env_var: str, hosted: str, local: Path) -> Path:
    """THE volume-path resolution rule, in one place: env override wins; on a
    host with the persistent Railway volume mounted (/data — survives
    redeploys, unlike the container's own filesystem) use /data/<hosted>
    (an empty `hosted` resolves to bare /data — pathlib drops empty segments);
    otherwise the local repo path. Every drop dir / cache dir / index file
    that must survive a redeploy resolves through here — a change to the
    hosted-volume convention lands once, not in five hand-kept copies."""
    override = (os.environ.get(env_var) or "").strip()
    if override:
        return Path(override).expanduser()
    if Path("/data").is_dir():
        return Path("/data") / hosted
    return local


def get_connection(db_path: Path | str | None = None) -> sqlite3.Connection:
    """Open a connection with sane defaults for this app.

    - foreign_keys = ON so the credits/posts/metrics FKs are actually enforced.
    - row_factory = sqlite3.Row so callers get name-addressable rows.
    """
    path = Path(db_path) if db_path is not None else get_db_path()
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON;")
    # Writers queue briefly instead of throwing SQLITE_BUSY — matters now that
    # the hosted on-demand sync and write-through mirrors can write
    # concurrently (the DB is WAL, so readers are never blocked either way).
    conn.execute("PRAGMA busy_timeout = 5000;")
    register_week_day(conn)
    return conn


def init_db(
    db_path: Path | str | None = None,
    schema_path: Path | str | None = None,
) -> Path:
    """Apply the schema. Idempotent — safe to re-run.

    Every CREATE in schema.sql uses IF NOT EXISTS, so re-running this against an
    existing database is a no-op rather than an error. Returns the db path.
    """
    path = Path(db_path) if db_path is not None else get_db_path()
    schema = Path(schema_path) if schema_path is not None else SCHEMA_PATH

    if not schema.exists():
        raise FileNotFoundError(f"Schema file not found: {schema}")

    sql = schema.read_text(encoding="utf-8")
    conn = get_connection(path)
    try:
        conn.executescript(sql)
        if _apply_migrations(conn):
            # a stale view definition was dropped — re-run the schema so the
            # CREATE VIEW IF NOT EXISTS statements recreate it with the new SQL
            conn.executescript(sql)
        conn.commit()
        # WAL: the scheduled daily Sprout snapshot writes while the web API reads.
        # WAL lets readers keep reading during the write instead of blocking on the
        # rollback journal's write lock. journal_mode is a persistent file-level
        # property, so setting it once here (idempotent — a no-op if already WAL)
        # keeps the database in WAL mode for every later connection.
        conn.execute("PRAGMA journal_mode=WAL;")
    finally:
        conn.close()
    return path


# Additive, idempotent migrations for databases created before a column existed.
# CREATE ... IF NOT EXISTS never alters an existing table, so columns added to
# schema.sql after first init are backfilled here.
_MIGRATIONS = [
    # posts.post_key — the permalink reduced to a canonical, platform-qualified id
    # (web/post_key.py). Persisted rather than recomputed per query so the DEDUP
    # CONSTRAINT below can be enforced by the database instead of by every writer
    # remembering to check. Added 2026-08-20 ahead of promoting A.I.R. to a post
    # source: A.I.R. rows cannot know Sprout's guid, so post_id-only conflict
    # resolution would fork one real post into two rows, and LATEST_METRICS_CTE
    # groups by post_id — every aggregate would silently double-count.
    ("posts", "post_key", "TEXT"),
    # The canonical Facebook URL an opaque Live Link redirects to
    # (ingest/fb_link_resolve.py). The editor's own `permalink` is NEVER
    # overwritten — it keeps whatever they pasted, so a resolution is auditable
    # and reversible. A set value here is also the PROVENANCE marker: it is the
    # only way a post_key can arrive on a `source='clickup'` row whose pasted URL
    # abstains, so canonical-set means "keyed by the resolver, not by the URL".
    ("posts", "permalink_canonical", "TEXT"),
    # The TICKET's creative runtime, probed from Drive (ingest/drive_durations.py
    # -> drive.resolve_file_meta -> videoMediaMetadata.durationMillis). Seconds as
    # a REAL. This is the ticket half of the matcher's duration signal: A.I.R.
    # carries the live post's duration, and clip length is close to an identity —
    # A.I.R. weights a +/-2s agreement at 0.10 for FounderHQ (link_posts.py:204).
    # A ticket has no other way to supply it: the hook is text and the format is
    # a label, but the runtime is physical.
    #
    # NULL means NO EVIDENCE, never zero. Drive populates the field only after its
    # own media processing and only for recognised video mime types, so absent is
    # the common case; duration_bonus returns 0.0 for a missing side, so the signal
    # can only ever ADD confidence, never subtract it.
    # The LIVE POST's runtime, seconds, carried from A.I.R.'s
    # post_performance.duration_seconds (ingest/air_posts.py). The other half of
    # content.drive_duration_secs below: the duration signal needs BOTH sides and
    # scores 0.0 whenever either is missing, so until this column existed the
    # ticket-side probe could never fire. air_posts already READ the A.I.R. column
    # (_OPTIONAL) and then dropped it on the floor, because `posts` had nowhere to
    # put it.
    #
    # A.I.R. stores 0 for "never populated" and -1 for "probe attempted and
    # failed" (backfill_fb_video_duration.py:580). Both are written here as NULL —
    # a sentinel that survives into the scorer would read as a real zero-second
    # clip, and two zero-second clips look like a perfect length match.
    ("posts", "duration_secs", "REAL"),
    # A.I.R.'s structured text signals + its dead-URL mark. See db/schema.sql
    # for why each one exists; all five are ADDITIVE and nullable, so a database
    # that predates them reads NULL and degrades to exactly today's behaviour.
    ("posts", "hashtags", "TEXT"),
    ("posts", "mentions", "TEXT"),
    ("posts", "tags", "TEXT"),
    ("posts", "caption_description", "TEXT"),
    ("posts", "url_dead", "INTEGER"),
    # A suggestion whose WINNER did not clearly beat its own runner-up. Distinct
    # from `contested` (one post wanted by two tickets); this is one ticket with
    # two candidates it cannot separate. Caption containment SATURATES — a hook
    # fully contained in two different captions scores 1.0 against both — so the
    # sort's tiebreak (post_id, alphabetical) would otherwise pick one silently.
    ("link_suggestions", "ambiguous", "INTEGER NOT NULL DEFAULT 0"),
    ("link_suggestions", "runner_up_score", "REAL"),
    ("link_suggestions", "runner_up_post_id", "TEXT"),
    ("content", "drive_duration_secs", "REAL"),
    # When that probe last ran, so the backfill can resume and skip rather than
    # re-hitting Drive for every ticket on every pass. Set even when the probe
    # found nothing — otherwise a ticket with no video is retried forever.
    ("content", "drive_probed_at", "TEXT"),
    # WHY the probe found nothing (web/duration.MISS_REASONS). `drive_probed_at`
    # records THAT a probe happened; without a reason beside it a miss produced by
    # broken code is indistinguishable from a genuine one, and that is not
    # hypothetical: 393 tickets were stamped in a single run on 2026-08-24 by a
    # version that read only `source_drive_url` and could not resolve a folder
    # link, so 375 rows carried a wrong "probed, nothing there" that took 30 live
    # re-probes to tell apart from honest "this asset is a JPEG" misses. With this
    # column it is a GROUP BY. An HTTP error writes NOTHING here and leaves
    # drive_probed_at NULL, so a transient Drive failure retries instead of being
    # recorded as a miss and excluded for RECHECK_DAYS.
    ("content", "drive_probe_note", "TEXT"),
    # ClickUp's own task tags, as a JSON array of tag NAMES. The ticket half of
    # the hashtag signal: A.I.R.'s structured_tags (served via matcher/air_client) scores the OVERLAP
    # of two tag sets, so a rich post-side set was worth nothing while this side
    # was empty by construction. ClickUp returns `tags` on every task object we
    # already fetch — we were receiving and discarding it.
    ("content", "clickup_tags", "TEXT"),
    # A.I.R.'s own taxonomy, carried onto the row (ingest/air_posts.py):
    # portfolio -> brand -> handle. Stored rather than collapsed into
    # handle_type because the binary answers "is this the flagship" and loses
    # "which FounderHQ property is it" — and the matcher wants to scope candidates
    # to a portfolio, which a boolean cannot express.
    ("posts", "brand", "TEXT"),
    ("posts", "portfolio", "TEXT"),
    ("content", "sub_type", "TEXT"),
    ("content", "permalink_missing", "INTEGER DEFAULT 0"),
    ("content", "drive_link_source", "TEXT"),  # 'field' | 'description' | 'comment' | NULL
    ("content", "parent_event", "TEXT"),       # Parent Events ticket (subtask grouping)
    ("content", "clickup_status", "TEXT"),     # per-ticket ClickUp pipeline status (standby|in progress|ready to post|complete)
    # Events v1 (clickup.py): the walked-parent-chain event join key + the clip-origin signal.
    ("content", "top_level_parent", "TEXT"),   # TASK ID of the topmost ancestor (NULL = top-level ticket)
    ("content", "created_by", "TEXT"),         # ClickUp ticket creator (email, else username)
    # Backfilled by ingest/backfill_content.py (one-time, COALESCE-safe).
    ("content", "platform", "TEXT"),               # ClickUp Platform dropdown (field 2d8d8722-…), normalized lower
    ("content", "date_done", "TEXT"),              # day-precise YYYY-MM-DD of the ticket's ClickUp date_done
    ("content", "asset_type", "TEXT"),             # folder-resolved primary asset: 'static' | 'video' | 'carousel'
    ("content", "primary_asset_file_id", "TEXT"),  # Drive file id of the primary asset
    # Derived from the title by ingest/title_parse.py (pure re-parse every sync).
    ("content", "title_platform", "TEXT"),  # canonical platform from the [IG]/[FB]/bare title tag
    ("content", "title_format", "TEXT"),    # 'reel' | 'carousel' | 'bsu' | 'text' | NULL
    ("content", "title_month", "TEXT"),     # 'YYYY-MM' from the title's month/date marker
    ("content", "title_hook", "TEXT"),      # hook text (tag/month stripped) — caption-match key
    # Second Chances provenance (naming/provenance slice, 2026-08-09). Two axes:
    # WHERE the marker came from (sc_origin) and WHETHER it resolves (sc_of_post_id).
    ("content", "sc_of_raw", "TEXT"),      # verbatim "Second Chance Of" field value; NULL = field absent/empty
    ("content", "sc_of_post_id", "TEXT"),  # resolved posts.post_id (post-pass, recomputed every sync); NULL = unresolved — the explicit unlinked-provenance state when sc_of_raw is set
    ("content", "sc_origin", "TEXT"),      # 'field' (via-Pulse: the draft path / a hand-filled field) | 'detected' (title/description pattern, organic) | NULL
    ("content", "sc_src_task", "TEXT"),    # the ClickUp task id that SET the current sc_origin — the sibling/self-heal discriminator (clickup_task_id itself is last-writer-wins on shared rows)
    ("posts", "status", "TEXT"),
    ("posts", "kliper_approved_by", "INTEGER"),  # Kliper approved_by_user (raw id; no resolver yet)
    ("posts", "metrics_source", "TEXT"),         # provider for metrics later: 'sprout' | 'publer'
    ("posts", "post_format", "TEXT"),            # network post_type/format from Sprout analytics
    # Sprout's own format class, captured verbatim. Vocabulary is OPEN (seen so far:
    # TEXT|PHOTO|VIDEO|LINK|ALBUM|POLL|DOCUMENT) — consumers must tolerate a new value.
    # Varies where post_format does not (all LinkedIn rows share one post_format).
    # Unrelated to x_text_tweets.content_category (X scrape classifier). See schema.sql.
    ("posts", "content_category", "TEXT"),
    # How a post's Live Link/permalink was found: 'field' (ClickUp Live Link field, high
    # confidence) | 'comment' (scraped from a comment, low confidence) | NULL (legacy/other).
    ("posts", "permalink_source", "TEXT"),
    # Resolved publish state (decoupled from raw status): 'published' | 'scheduled' | NULL.
    # Lets the View B pipeline grid separate scheduled rows from published-but-unmatched
    # ones — both lack metrics, so only this explicit marker keeps them distinct.
    ("posts", "post_state", "TEXT"),
    ("post_metrics", "engagements", "INTEGER"),  # total engagements (Sprout lifetime.engagements)
    # post_daily_views honesty (2026-07-10): what the daily value IS per platform, since the
    # feed does NOT inherit the air_meta guard (FB "views" ≈ impressions on non-video, plays
    # on video). ingest/air_insights.py sets it per row and relabels existing rows on run.
    ("post_daily_views", "metric_kind", "TEXT"),
    # 'assignee' (high conf) | 'asset_provider_fallback' (low conf). Existing rows
    # default to 'assignee' — every credit written before this column was a real assignee.
    ("credits", "attribution_method", "TEXT DEFAULT 'assignee'"),
    # 1 = a non-human AUTOMATED credit entity (Larry, Perplexity Computers) — ranks
    # inline with humans on the leaderboard but renders a visible "automated" tag.
    # Humans default 0; only ingest/auto_credit.py ever sets it to 1.
    ("people", "is_automated", "INTEGER DEFAULT 0"),
    # Account-level daily activity for the deck's account-basis figures (W27 numbers-QA
    # item 9): profile 'impressions' (== account views incl. Stories on IG) + 'engagements'.
    ("profile_metrics", "impressions", "INTEGER"),
    ("profile_metrics", "engagements", "INTEGER"),
    # Graph total_interactions — the verified source of the team's "Content Interactions"
    # (digit-matches W24-W26; the Sprout engagements sum undercounts ~20% on settled weeks).
    ("profile_weekly_insights", "total_interactions", "INTEGER"),
]


# Indexes on MIGRATED columns cannot live in schema.sql: executescript(schema) runs
# BEFORE _apply_migrations, so on a pre-migration DB a schema.sql index referencing a
# not-yet-added column would fail the whole boot. Created here, AFTER the ALTERs,
# idempotently — fresh DBs (whose CREATE TABLE already has the column) take the same path.
_POST_MIGRATION_INDEXES = [
    # The events rollup joins content.top_level_parent = parent_events.task_id.
    "CREATE INDEX IF NOT EXISTS idx_content_top_parent ON content(top_level_parent);",
    # /api/movers windows post_metrics by (source_system, post_id) ordered by
    # captured_at. With only idx_metrics_post(post_id) that was a full scan plus a
    # sort of 6.6M rows — measured 13.4s on production for a 4KB answer. This
    # index matches the access pattern exactly and COVERS `views`, so the window
    # functions read it in order and never touch the table.
    "CREATE INDEX IF NOT EXISTS idx_metrics_src_post_cap "
    "ON post_metrics(source_system, post_id, captured_at, views);",
    # api._shadow_row_clause looks up "does another row hold this permalink's
    # key" on every filtered read. Without an index that is a table scan per row.
    "CREATE INDEX IF NOT EXISTS idx_posts_permalink ON posts(permalink);",
    # EVERY ticket-scope predicate starts with origin/pipeline/clickup_status —
    # matchable_orphan_where, confirmed_pairs_where and the review subheader's
    # six counts all do. `content` has 188,932 rows and only 2,218 of them are
    # complete clickup/main tickets, but with no index on those columns SQLite
    # answered with SCAN content: a full table read off a 2.9 GB database.
    #
    # Measured 2026-10-05: /api/suggestions/counts took 17.8s COLD and 231ms
    # warm — the whole difference was reading that table from disk. With this
    # index the plan becomes SEARCH content USING INDEX and the query touches
    # 2,218 rows instead of 188,932. Costs 3.4 MB and 126ms to build.
    # ⚠️ AND IT BELONGS HERE, NOT IN schema.sql. clickup_status is added by an
    # ALTER above, so a CREATE INDEX on it inside schema.sql fails on any
    # database whose content table predates the column — which is exactly the
    # hazard the comment at the top of this list describes. Putting it in
    # schema.sql broke tests/ingest/test_clickup_events with
    # "no such column: clickup_status".
    "CREATE INDEX IF NOT EXISTS idx_content_scope "
    "ON content(origin, pipeline, clickup_status);",
]

# View REDEFINITIONS: CREATE VIEW IF NOT EXISTS never updates an existing view, so a
# changed definition needs a detect-drop-recreate pass. Each entry is
# (view_name, marker) — if the live view's SQL lacks the marker substring, it is
# stale and gets dropped; init_db then re-runs the schema script to recreate it.
# (2026-07-09: multi-source safety — velocity is sprout-scoped, and the two SUM/detail
# views read the per-post-collapsed v_post_metrics_current instead of
# v_post_metrics_latest, which fans out one row per source_system.)
_VIEW_MARKERS = [
    ("v_post_metrics_velocity", "source_system = 'sprout'"),
    ("v_post_performance", "v_post_metrics_current"),
    ("v_content_totals", "v_post_metrics_current"),
]


def _backfill_post_key(conn: sqlite3.Connection) -> None:
    """Populate posts.post_key and enforce one row per real post, per metric source.

    SCOPE MATTERS, IN TWO WAYS.

    (1) A ClickUp row and a Sprout row for the same URL share a key ON PURPOSE —
    that pairing IS the editor-coverage join (api._editor_match_cte). So uniqueness
    is scoped to the METRIC-BEARING sources only: `sprout` and `air` both carry
    post_metrics, so two of them under one key is a genuine double-count.
    ClickUp/kliper/publer link rows are untouched.

    (2) Sprout reports one X status under MORE THAN ONE post_format. Measured on
    production 2026-08-21, the single collision blocking this index was:
        x:2299999999999999005  ->  x:t:<id>  (TWEET)  +  x:rc:<id> (RETWEET_COMMENT)
    same handle, same permalink, same native_post_id, same published_at, both with
    13 metric rows. That is not corruption — the ingest namespaces the post_id by
    format on purpose, and api.EXCLUDED_FORMATS already keeps TWITTER_REPLY and
    RETWEET_COMMENT out of every default aggregate, so the pair never
    double-counts anything displayed. Excluding those formats here keeps a
    legitimate pattern legal instead of forbidding it.

    REJECTED ALTERNATIVE: scoping the index to (post_key, post_format) would also
    let that pair coexist — and would silently defeat the entire purpose. A.I.R.
    stores its own `air_post_type` vocabulary, NOT Sprout's post_format, so an
    A.I.R. duplicate of a Sprout post would carry a different format string and
    sail straight through a (post_key, post_format) constraint. The one duplicate
    class this index exists to stop is exactly the one that scope would miss.

    FAILS OPEN. If the live table already holds colliding keys the unique index
    cannot be created; rather than failing the deploy (entrypoint runs under `set -e`)
    we print the collisions loudly and fall back to a plain index. A visible warning
    beats a container that will not boot, and the collisions are then fixable in
    daylight rather than at 3am.
    """
    from web.post_key import post_key  # noqa: PLC0415 — namespace pkg; no web-app import
    conn.create_function("post_key", 1, post_key, deterministic=True)
    # THE KEY-HOLDER RULE APPLIES HERE TOO (2026-09-25). This backfill used to
    # re-derive a key for EVERY keyless row with a permalink — which quietly
    # undid the one thing ingest/sprout._upsert_post does to stay legal. That
    # writer defers to whoever already holds a key by storing its own row WITHOUT
    # one; this UPDATE then handed the key straight back on the next boot and the
    # unique index rejected it. Live symptom: `sprout` succeeded and then
    # `sprout_profiles` and `graph_weekly` both died on
    # `UNIQUE constraint failed: posts.post_key`, because those two call init_db()
    # and this runs inside it.
    #
    # Two writers disagreeing about one rule is the bug. The rule is now stated
    # once and enforced in both: a keyless row is only keyed if NO metric-bearing
    # row already holds that key.
    conn.execute(
        "UPDATE posts SET post_key = post_key(permalink) "
        "WHERE post_key IS NULL AND permalink IS NOT NULL "
        "  AND NOT EXISTS ("
        "    SELECT 1 FROM posts o"
        "     WHERE o.post_key = post_key(posts.permalink)"
        "       AND o.post_id <> posts.post_id"
        "       AND o.source IN ('sprout','air')"
        "       AND (o.post_format IS NULL"
        "            OR o.post_format NOT IN ('TWITTER_REPLY','RETWEET_COMMENT')))"
    )
    dupes = conn.execute(
        "SELECT post_key, COUNT(*) AS n FROM posts "
        "WHERE post_key IS NOT NULL AND source IN ('sprout','air') "
        "AND (post_format IS NULL OR post_format NOT IN ('TWITTER_REPLY','RETWEET_COMMENT')) "
        "GROUP BY post_key HAVING n > 1 ORDER BY n DESC LIMIT 20"
    ).fetchall()
    if dupes:
        total = conn.execute(
            "SELECT COUNT(*) FROM (SELECT post_key FROM posts "
            "WHERE post_key IS NOT NULL AND source IN ('sprout','air') "
            "AND (post_format IS NULL OR post_format NOT IN ('TWITTER_REPLY','RETWEET_COMMENT')) "
            "GROUP BY post_key HAVING COUNT(*) > 1)"
        ).fetchone()[0]
        print(f"  [post_key] WARNING: {total} duplicate key(s) across metric sources — "
              f"unique index NOT created. Sample: "
              + ", ".join(f"{r['post_key']}x{r['n']}" for r in dupes[:5]))
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_posts_post_key ON posts(post_key);"
        )
        return
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_posts_post_key_metric_src "
        "ON posts(post_key) WHERE post_key IS NOT NULL AND source IN ('sprout','air') "
        "AND (post_format IS NULL OR post_format NOT IN ('TWITTER_REPLY','RETWEET_COMMENT'));"
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_posts_post_key ON posts(post_key);")


def _apply_migrations(conn: sqlite3.Connection) -> bool:
    """Apply additive migrations. Returns True when a stale view was dropped and the
    schema script must run again to recreate it."""
    for table, column, decl in _MIGRATIONS:
        cols = {row["name"] for row in conn.execute(f"PRAGMA table_info({table})")}
        if column not in cols:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {decl};")
    _backfill_post_key(conn)
    for stmt in _POST_MIGRATION_INDEXES:
        conn.execute(stmt)
    dropped = False
    for view, marker in _VIEW_MARKERS:
        row = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'view' AND name = ?", (view,)
        ).fetchone()
        if row and marker not in (row["sql"] or ""):
            conn.execute(f"DROP VIEW IF EXISTS {view};")
            dropped = True
    return dropped


def list_tables_and_views(db_path: Path | str | None = None) -> list[sqlite3.Row]:
    """Return every table and view in the database, ordered by type then name."""
    conn = get_connection(db_path)
    try:
        rows = conn.execute(
            """
            SELECT type, name
            FROM sqlite_master
            WHERE type IN ('table', 'view')
              AND name NOT LIKE 'sqlite_%'
            ORDER BY type, name;
            """
        ).fetchall()
    finally:
        conn.close()
    return rows


def main() -> None:
    """Init the DB then print every table and view so it can be eyeballed."""
    path = init_db()
    print(f"Initialized database at: {path}")

    rows = list_tables_and_views(path)
    tables = [r["name"] for r in rows if r["type"] == "table"]
    views = [r["name"] for r in rows if r["type"] == "view"]

    print(f"\nTables ({len(tables)}):")
    for name in tables:
        print(f"  - {name}")

    print(f"\nViews ({len(views)}):")
    for name in views:
        print(f"  - {name}")


if __name__ == "__main__":
    main()

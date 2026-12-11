-- ============================================================================
-- Content attribution + performance store (SQLite)
-- ----------------------------------------------------------------------------
-- Two pipelines converge here: A = alt handles (via Kliper), B = Founder's main
-- (via ClickUp). One writer (the daily sync); many readers (the web dashboard).
-- All cross-source matching happens in the sync BEFORE insert, so this DB only
-- ever stores clean rows.
--
-- Grain of the dashboard = one PLATFORM-PUBLISH ("post").
-- Credit is many-to-many: a piece of content can credit an editor AND a
-- repurposer, and both are counted in the leaderboard.
--
-- NOTE: This is the working schema (db/schema.sql). It is a copy of the
-- delivered attribution_db_sqlite.sql with the brief's "DB tweak" applied:
--   * post_metrics PRIMARY KEY is (post_id, captured_at, source_system) so two
--     sources can report the same post at the same timestamp.
-- The precedence-aware rewrite of v_post_metrics_latest noted in the brief is
-- deferred to the metrics step (it needs per-platform source priority).
-- ============================================================================

PRAGMA foreign_keys = ON;

-- people: anyone who can be credited (editors, repurposers, posters).
CREATE TABLE IF NOT EXISTS people (
  person_id    TEXT PRIMARY KEY,      -- Drive email when known, else a stable slug
  display_name TEXT,                  -- e.g. "Julia Castro"
  drive_email  TEXT,
  active       INTEGER DEFAULT 1,     -- 0/1
  first_seen   TEXT,                  -- ISO8601
  is_automated INTEGER DEFAULT 0      -- 1 = non-human automated credit entity (Larry, Perplexity Computers)
);

-- content: one row per source asset / creative. Belongs to one pipeline.
CREATE TABLE IF NOT EXISTS content (
  content_id           TEXT PRIMARY KEY,  -- source Drive file id, or Kliper clip-group id
  title                TEXT,
  sub_type             TEXT,              -- ClickUp "Asset Type" dropdown label
  permalink_missing    INTEGER DEFAULT 0, -- 1 = ingested asset has no Live Link yet ("needs link")
  drive_link_source    TEXT,              -- source_drive_url origin: 'field' | 'description' | 'comment' | NULL
  parent_event         TEXT,              -- immediate parent ticket, resolved to its NAME when known (else raw task id)
  top_level_parent     TEXT,              -- TASK ID of the topmost ancestor (walked parent chain, post-pass in
                                          -- clickup.py) — the parent_events join key; a stub-nested clip
                                          -- (event -> [Podcast] stub -> clip) resolves to its EVENT in one hop.
                                          -- NULL on top-level tickets.
  clickup_status       TEXT,              -- per-ticket ClickUp pipeline status: standby|in progress|ready to post|complete
  pipeline             TEXT,              -- 'alt' | 'main' | 'event' ('event' = platform-less Parent-Events clip:
                                          -- source material, NOT a platform publish — that value keeps these rows
                                          -- out of every main-pipeline surface: orphan candidates, needs-asset, review)
  origin               TEXT,              -- 'kliper' | 'clickup'
  created_by           TEXT,              -- ClickUp ticket creator (email, else username) — the clip-origin signal
                                          -- (ClickBot vs Larry vs human) for the events rollup
  source_drive_file_id TEXT,
  source_drive_url     TEXT,              -- the repurposing link
  drive_duration_secs  REAL,              -- ticket creative runtime, seconds (Drive videoMediaMetadata). NULL = no evidence, NOT zero
  drive_probed_at      TEXT,              -- when the Drive probe last ran (set even on a miss, so a non-video is not retried forever)
  -- ClickUp task tags, JSON array of NAMES. The TICKET half of the hashtag
  -- signal. structured_tags scores set OVERLAP, so until this existed the post
  -- side could be arbitrarily rich and hashtag_bonus still scored 0 on every
  -- ticket->post pair. Empty array and NULL both read as "no tags"; neither is
  -- evidence of anything.
  clickup_tags         TEXT,
  clickup_task_id      TEXT,
  clickup_url          TEXT,
  went_live_at         TEXT,              -- ClickUp completed / first publish (ISO8601)
  created_at           TEXT,
  -- Backfilled by ingest/backfill_content.py (one-time, COALESCE-safe; NOT written by the
  -- normal clickup ingest). Powers platform-aware, date-windowed candidate inventory.
  platform              TEXT,             -- ClickUp Platform dropdown (field 2d8d8722-…), normalized lower
  date_done             TEXT,             -- day-precise (YYYY-MM-DD) of the ticket's ClickUp date_done
  asset_type            TEXT,             -- folder-resolved primary asset: 'static' | 'video' | 'carousel'
  primary_asset_file_id TEXT,             -- Drive file id of the primary asset (sole/largest mp4, else image)
  -- Derived from the title by ingest/title_parse.py (pure re-parse every sync;
  -- main-pipeline clickup rows only). platform (the dropdown) stays authoritative —
  -- readers COALESCE(platform, title_platform).
  title_platform        TEXT,             -- canonical platform from the [IG]/[FB]/bare title tag
  title_format          TEXT,             -- 'reel' | 'carousel' | 'bsu' | 'text' | NULL (tag region only)
  title_month           TEXT,             -- 'YYYY-MM' from the title's month/date marker
  title_hook            TEXT,             -- hook text (tag + month suffix stripped) — caption-match key
  -- Second Chances provenance (naming/provenance slice, 2026-08-09; migrated
  -- additively by db.py). Two axes: WHERE the marker came from (sc_origin)
  -- and WHETHER it resolves (sc_of_post_id).
  sc_of_raw             TEXT,             -- verbatim "Second Chance Of" field value; NULL = absent/empty
  sc_of_post_id         TEXT,             -- resolved posts.post_id (post-pass, recomputed every sync); NULL with sc_of_raw set = the explicit unlinked-provenance state
  sc_origin             TEXT,             -- 'field' (via-Pulse) | 'detected' (title/description pattern, organic) | NULL
  sc_src_task           TEXT              -- the task id that SET sc_origin (sibling/self-heal discriminator)
);

-- credits: the split-credit bridge. THE table that makes the leaderboard work.
CREATE TABLE IF NOT EXISTS credits (
  content_id TEXT NOT NULL,
  person_id  TEXT NOT NULL,
  role       TEXT NOT NULL,              -- 'editor' | 'repurposer'
  source     TEXT,                       -- 'kliper' | 'clickup' (where the credit came from)
  attribution_method TEXT DEFAULT 'assignee',  -- 'assignee' (high conf) | 'asset_provider_fallback' (low conf)
  PRIMARY KEY (content_id, person_id, role),
  FOREIGN KEY (content_id) REFERENCES content(content_id),
  FOREIGN KEY (person_id)  REFERENCES people(person_id)
);

-- ⚠️⚠️ RETIRED 2026-09-26 — NOTHING READS THIS TABLE. DO NOT BUILD ON IT.
-- It held a weekly scrape-derived TEXT/VIDEO classification of @founderhq X posts,
-- because the text-vs-video signal is absent from Sprout's X export. A.I.R. HAS IT
-- NATIVELY: its X rows carry post_type text|video|image and post_category POST|COMMENT
-- (measured 2026-09-26: 4,507 text posts all-time, 941 in 90 days). Pulse was
-- receiving that and discarding it — _FORMAT_DEFAULT collapsed every X post to
-- 'TWEET' — so a scrape existed to recover a signal we already had.
-- ingest/air_replica now preserves it in posts.content_category, and auto_credit
-- Rule 2 reads that. The ingest, the sweep, the scheduler, the upload endpoint and
-- the Data Sync card are all deleted.
-- The TABLE is kept, unread, because dropping it would discard historical rows for
-- no benefit; schema and production stay in step. Delete it in a deliberate data
-- migration if the history is ever confirmed worthless.
CREATE TABLE IF NOT EXISTS x_text_tweets (
  status_id        TEXT PRIMARY KEY,  -- X status id (from .../status/<id>); joins posts.native_post_id
  content_category TEXT,              -- 'TEXT' | 'VIDEO' (the scrape classifier)
  x_url            TEXT,              -- the source X URL (provenance)
  source_file      TEXT,              -- the weekly CSV file this row came from (provenance)
  ingested_at      TEXT               -- ISO8601 when last upserted
);

-- posts: one row per platform-publish. Holds every join key we collect.
CREATE TABLE IF NOT EXISTS posts (
  post_id        TEXT PRIMARY KEY,       -- platform + native_post_id, else hashed permalink
  content_id     TEXT,
  platform       TEXT,                   -- tiktok|youtube|x|linkedin|facebook|threads|instagram|snapchat|substack|bluesky
  handle         TEXT,                   -- profile/handle posted to
  handle_type    TEXT,                   -- 'alt' | 'main'  (powers the Alt vs Main split)
  post_format    TEXT,                   -- network post_type/format: FACEBOOK_REEL, carousel, YOUTUBE_VIDEO, ...
  -- Sprout's own format class for the post, captured verbatim from the analytics
  -- record (ingest/sprout.py). Distinct from post_format, which is the NETWORK's
  -- post_type and is single-valued on some networks (every LinkedIn row is
  -- 'LINKEDIN_PERSONAL_POST' — zero information); content_category actually varies.
  -- Vocabulary is OPEN — do not treat the list below as closed. Observed so far
  -- (2026-07-27, 144 profiles across all 7 networks + the LinkedIn history backfill):
  --   TEXT | PHOTO | VIDEO | LINK | ALBUM | POLL | DOCUMENT
  -- ALBUM, POLL and DOCUMENT each turned up only after a wider pull than the one that
  -- established the first five, which is why values are stored AS SERVED — no allowlist,
  -- no normalisation — so a value Sprout adds later lands instead of being dropped.
  -- A consumer must therefore handle an unrecognised value, not assume the set above.
  --
  -- ⚠️ NO LONGER CAPTURE-ONLY (2026-09-26). ingest/air_replica writes A.I.R.'s own
  -- post_type here (text->TEXT, video->VIDEO, image->PHOTO, carousel->ALBUM; an
  -- unmapped type is carried through UPPERCASED rather than dropped), and
  -- auto_credit Rule 2 reads it to credit @founderhq TEXT-only originals. That
  -- replaced a weekly scrape CSV — see the retired x_text_tweets table above.
  -- So this column now carries TWO compatible vocabularies for the same idea:
  -- Sprout's, as served, on Sprout rows; A.I.R.'s, mapped, on A.I.R. rows.
  content_category TEXT,
  status         TEXT,                   -- source ticket status (e.g. ClickUp status name)
  -- Resolved publish state, decoupled from the raw `status` string so a scheduled
  -- row can NEVER be confused with a published-but-unmatched one. Output of the
  -- pluggable resolver (ClickUp status now; a Publer state field later):
  --   'published' (it's out) | 'scheduled' (queued, not yet out) | NULL (legacy/other).
  post_state     TEXT,
  permalink      TEXT,                   -- universal join key
  -- permalink reduced to a canonical platform-qualified id (web/post_key.py).
  -- Persisted so the dedup constraint is enforced by the DB, not by every writer:
  -- uq_posts_post_key_metric_src (db/db.py) makes two metric-bearing rows for one
  -- real post impossible. NULL where post_key abstains — NULLs never collide.
  post_key       TEXT,
  duration_secs        REAL,              -- live post runtime, seconds (A.I.R. duration_seconds). NULL = no evidence; A.I.R.'s 0/-1 sentinels are normalised to NULL
  -- A.I.R.'s STRUCTURED TEXT SIGNALS, carried verbatim as the JSON arrays it
  -- stores (db_adapter.py:1528/1545/1546). matcher/air_scoring.structured_tags
  -- takes all three plus the caption and returns their UNION — it is a strict
  -- superset, so a missing column can only ever lower recall, never mislead.
  -- Pulse transcribed that four-argument function and then called it with one
  -- argument for three PRs; these columns are the other three.
  hashtags             TEXT,              -- JSON array, A.I.R. derive_post_signals.py (parsed from caption)
  mentions             TEXT,              -- JSON array; scored only when a caller opts in (A.I.R. default: excluded)
  tags                 TEXT,              -- JSON array of YouTube CREATOR tags — the YT<->everything-else bridge, since YT titles rarely carry '#'
  -- YouTube's substance lives in the description, not the title. A.I.R. appends
  -- it to the text it tokenises (crosspost_portfolio_sweep.py `_enrich`), which
  -- makes this a BODY-TOKEN signal, not a bonus — the only field here that can
  -- move a base score rather than corroborate one.
  caption_description  TEXT,
  -- A.I.R. marks a permalink it has found to be dead. Our ONE external write is
  -- putting a URL into a ClickUp Live Link field, so proposing a dead post is
  -- the worst error this system can make; A.I.R. filters these out of its own
  -- candidate fetch and now so do we (ingest/title_candidates.candidates_for).
  url_dead             INTEGER,           -- 1 = A.I.R. observed this permalink dead. NULL = never checked, which is NOT the same as alive
  -- Canonical FB url an opaque Live Link redirects to (ingest/fb_link_resolve.py).
  -- `permalink` keeps the editor's original; this is what post_key was derived
  -- from when the pasted form abstained.
  permalink_canonical TEXT,
  -- A.I.R.'s portfolio -> brand taxonomy for the post's handle
  -- (ingest/air_posts.py). NULL for Sprout rows, which carry no brand.
  brand          TEXT,
  portfolio      TEXT,
  permalink_source TEXT,                 -- how the Live Link was found: 'field' | 'comment' | NULL
  native_post_id TEXT,
  sprout_post_id TEXT,                   -- from the Kliper patch (alt pipeline)
  publer_post_id TEXT,
  kliper_clip_id TEXT,                   -- bridge back to the source asset
  kliper_approved_by INTEGER,            -- Kliper approved_by_user (raw id; no users endpoint yet)
  metrics_source TEXT,                   -- provider that will report metrics: 'sprout' | 'publer'
  source         TEXT,                   -- 'kliper' | 'clickup' | 'mobile' | 'export'
  published_at   TEXT,
  ingested_at    TEXT,
  FOREIGN KEY (content_id) REFERENCES content(content_id)
);

-- post_metrics: append-only snapshots so you get growth, not just a frozen number.
-- DB tweak: PK includes source_system so two sources can report the same post at
-- the same captured_at without colliding.
CREATE TABLE IF NOT EXISTS post_metrics (
  post_id            TEXT NOT NULL,
  captured_at        TEXT NOT NULL,      -- ISO8601
  source_system      TEXT NOT NULL,      -- 'sprout'|'publer'|'youtube'|'export'|'manual'
  impressions        INTEGER,
  views              INTEGER,
  reach              INTEGER,
  likes              INTEGER,
  comments           INTEGER,
  shares             INTEGER,
  saves              INTEGER,
  engagements        INTEGER,            -- total engagements (e.g. Sprout lifetime.engagements)
  watch_time_seconds INTEGER,
  engagement_rate    REAL,
  PRIMARY KEY (post_id, captured_at, source_system),
  FOREIGN KEY (post_id) REFERENCES posts(post_id)
);

-- profile_metrics: append-only DAILY follower snapshots per Sprout profile (one row per
-- profile per reporting day). Sprout /analytics/profiles returns the historical daily series
-- directly: lifetime_snapshot.followers_count = cumulative total AT that day; net_follower_growth
-- = that day's net (NULL where a network doesn't report it, e.g. YouTube). captured_at is the
-- REPORTING day, so a re-run UPSERTs that day's row and true daily history accrues (backfillable).
-- Powers the deck's slide-1 total followers + slide-8 WoW Followers % via a snapshot diff
-- (followers_count[week_end] vs [prior_week_end]) — universal, works even where net growth is null.
CREATE TABLE IF NOT EXISTS profile_metrics (
  profile_id          TEXT NOT NULL,   -- Sprout customer_profile_id
  captured_at         TEXT NOT NULL,   -- the reporting day (YYYY-MM-DD)
  source_system       TEXT NOT NULL,   -- 'sprout'
  platform            TEXT,            -- mapped network: instagram|facebook|youtube|linkedin|...
  handle              TEXT,            -- profile display name (readability)
  followers_count     INTEGER,         -- lifetime_snapshot.followers_count (cumulative at day)
  net_follower_growth INTEGER,         -- that day's net (NULL where unreported, e.g. YouTube)
  -- ACCOUNT-level daily activity (the basis of the deck's slide-8 / 10-week table since the
  -- W27 numbers-QA): impressions = the account's total daily views incl. Stories (Sprout's
  -- profile 'impressions' == its 'views' on IG — weekly sum reproduced the team's manual
  -- "Views" to 0.001%); engagements = the account's daily interactions. Weekly figures are
  -- SUMS over these at read time (Sprout's profile endpoint has no weekly granularity).
  impressions         INTEGER,
  engagements         INTEGER,
  PRIMARY KEY (profile_id, captured_at, source_system)
);

-- profile_weekly_insights: ACCOUNT-level weekly-UNIQUE metrics that no daily pull can
-- provide (uniques cannot be summed across days). Source: Meta Graph account insights via
-- META_SYSTEM_USER_TOKEN (ingest/graph_weekly.py) — hosted-style Graph path, honest no-op
-- where the token is absent. reach = Graph metric 'reach' period=week (the trailing-week
-- value whose end_time lands on the Sun–Sat week's Saturday) — verified EXACT against the
-- team's manual table (W26 = 9,062,242). accounts_engaged = Graph total_value over the
-- week's days (a SUM of daily uniques — Graph rejects period=week for this metric; labeled
-- honestly wherever surfaced). One row per profile per Sun–Sat week.
CREATE TABLE IF NOT EXISTS profile_weekly_insights (
  profile_id       TEXT NOT NULL,     -- Sprout customer_profile_id (joins MAIN_PROFILE_BY_PLATFORM)
  week_start       TEXT NOT NULL,     -- Sunday YYYY-MM-DD (team Sun–Sat convention)
  source_system    TEXT NOT NULL,     -- 'meta_graph'
  week_end         TEXT,              -- Saturday YYYY-MM-DD
  platform         TEXT,
  reach              INTEGER,         -- weekly-unique accounts reached
  accounts_engaged   INTEGER,         -- SUM of daily unique accounts engaged (see note above)
  total_interactions INTEGER,         -- Graph total_interactions range total — digit-matches the
                                      -- team's "Content Interactions" (W24-W26 within 0.03%);
                                      -- Sprout's engagements sum undercounts ~20% on settled weeks
  captured_at      TEXT,              -- ISO timestamp of the snapshot run
  PRIMARY KEY (profile_id, week_start, source_system)
);

-- pipeline_funnel: a tiny COUNTS-ONLY snapshot of the ClickUp production pipeline,
-- refreshed by the sync (clickup.py). One row per workflow status. Powers View B
-- (pipeline hygiene) with no metrics join — just "what's in the pipeline and where",
-- plus how many completed tickets carry a Live Link. Replaced wholesale each sync.
CREATE TABLE IF NOT EXISTS pipeline_funnel (
  status      TEXT PRIMARY KEY,   -- ClickUp status, lowercased (standby|in progress|ready to post|complete|…)
  ord         INTEGER NOT NULL,   -- workflow display order
  tickets     INTEGER NOT NULL,   -- in-scope tickets in this status
  with_link   INTEGER NOT NULL,   -- of those, how many carry a Live Link
  captured_at TEXT                -- ISO8601 of the sync that wrote this snapshot
);

-- parent_events: the id-keyed registry of EVENT PARENT tickets in the ClickUp
-- "Parent Events" list, detected by the `YYYY-MM-DD | Name` naming convention on
-- top-level tasks (the convention IS the detector — the `agency event` tag is dead:
-- 2/8,522 tasks; the "Video/Event Name" dropdown 0/5,563). Populated by the clickup
-- ingest from the same task stream. era='live' (name-date >= 2026-01-01, the real
-- operational events incl. pre-created future ones) is imported on every sync;
-- era='archive' (the 2007-2025 bulk import by ClickUp Professional Services, mostly
-- childless) only behind the ingest's --include-archive flag — read-and-flag, nothing
-- more. The events rollup joins content.top_level_parent = parent_events.task_id.
CREATE TABLE IF NOT EXISTS parent_events (
  task_id             TEXT PRIMARY KEY,  -- ClickUp task id of the event parent
  name                TEXT NOT NULL,     -- full raw ticket name ("2026-06-30 | Ed Mylett")
  event_name          TEXT,              -- the part after the pipe, trimmed
  event_date          TEXT,              -- YYYY-MM-DD parsed from the name
  era                 TEXT NOT NULL,     -- 'live' | 'archive'
  status              TEXT,              -- ClickUp status of the parent ticket
  clickup_url         TEXT,
  footage_link        TEXT,              -- Drive footage link: "Parent Event Link" field,
                                         -- else best description candidate (footage-labeled
                                         -- / folder preferred) — 92% coverage on live parents
  footage_link_source TEXT,              -- 'field' | 'description' | NULL
  first_seen          TEXT,              -- ISO8601 of the sync that first registered it
  last_seen           TEXT               -- ISO8601 of the latest sync that saw it
);
CREATE INDEX IF NOT EXISTS idx_parent_events_era_date ON parent_events(era, event_date);

-- channels: the editable registry of every social account Pulse knows about.
-- One row per (platform, handle) pair — ownership can differ per platform (WLTV's
-- Facebook page vs its YouTube channel), so a cross-platform "brand" is a grouping
-- label, not the ownership unit. `handle` holds the EXACT posts.handle string (the
-- Sprout profile display name) so the ownership join is a plain equality; registry
-- rows seeded from Drive docs before the account ever posted may need their handle
-- corrected in the UI once Sprout starts reporting it.
-- kind='platform' rows (handle NULL) exist because the team really does assign whole
-- platforms ("Bella owns Facebook"): they own every post on that platform that no
-- handle-level owner covers on that date (most-specific-wins).
CREATE TABLE IF NOT EXISTS channels (
  channel_id   TEXT PRIMARY KEY,            -- slug: '<platform>:<handle-slug>' | 'platform:<platform>'
  display_name TEXT NOT NULL,
  platform     TEXT,                        -- tiktok|youtube|x|linkedin|facebook|threads|instagram|snapchat|...
  handle       TEXT,                        -- exact posts.handle join string; NULL on kind='platform'
  kind         TEXT NOT NULL DEFAULT 'handle',  -- 'handle' | 'platform'
  brand        TEXT,                        -- optional grouping label ("Positive Signal")
  is_active    INTEGER NOT NULL DEFAULT 1,
  source       TEXT,                        -- 'discovered' | 'drive:<doc>' | 'ui' | 'seed:...'
  notes        TEXT,
  created_at   TEXT
);

-- channel_ownership: WHO owned a channel WHEN. effective_from/effective_to are
-- INCLUSIVE UTC calendar dates (YYYY-MM-DD — the same substr(published_at,1,10)
-- vocabulary every panel filters by); effective_to IS NULL = current owner.
-- Ownership is strictly time-bounded: posts attribute to whoever owned the channel
-- on the post's date, so reassignment CLOSES the open range (handover - 1 day) and
-- opens a new one — closed history is never rewritten and past leaderboards stay
-- correct forever. Overlapping ranges are legal (the team assigns some surfaces to
-- several people at once); every concurrent owner gets credit and the UI marks the
-- share. people-merge sweeps (ingest/attribute.py) re-point person_id here exactly
-- like credits, so the FK survives IDENTITY_ALIASES / prune_merged / suppression.
CREATE TABLE IF NOT EXISTS channel_ownership (
  ownership_id   INTEGER PRIMARY KEY AUTOINCREMENT,
  channel_id     TEXT NOT NULL,
  person_id      TEXT NOT NULL,
  effective_from TEXT NOT NULL,   -- inclusive YYYY-MM-DD
  effective_to   TEXT,            -- inclusive YYYY-MM-DD; NULL = open (current owner)
  source         TEXT,            -- 'seed:<doc>' | 'ui'
  note           TEXT,
  created_at     TEXT,
  created_by     TEXT,            -- session email audit stamp (the no-tiers accountability)
  FOREIGN KEY (channel_id) REFERENCES channels(channel_id),
  FOREIGN KEY (person_id)  REFERENCES people(person_id)
);

CREATE INDEX IF NOT EXISTS idx_posts_content    ON posts(content_id);
CREATE INDEX IF NOT EXISTS idx_posts_platform   ON posts(platform);
CREATE INDEX IF NOT EXISTS idx_posts_handletype ON posts(handle_type);
CREATE INDEX IF NOT EXISTS idx_credits_person   ON credits(person_id);
CREATE INDEX IF NOT EXISTS idx_metrics_post     ON post_metrics(post_id);
-- Ownership joins hit (platform, handle) equality then the date-range test; the
-- unique index doubles as the duplicate-registration guard for handle rows.
CREATE UNIQUE INDEX IF NOT EXISTS idx_channels_platform_handle
  ON channels(platform, handle) WHERE kind = 'handle';
CREATE INDEX IF NOT EXISTS idx_ownership_channel ON channel_ownership(channel_id, effective_from);
CREATE INDEX IF NOT EXISTS idx_ownership_person  ON channel_ownership(person_id);
-- Bridges the editor-coverage join across the content_id divergence: a credit on
-- clickup:<task_id> reaches its file-link sibling content (drive_file_id) by shared
-- clickup_task_id. Indexed so the sibling lookup in /api/editors stays cheap.
CREATE INDEX IF NOT EXISTS idx_content_clickup_task ON content(clickup_task_id);

-- ============================================================================
-- VIEWS — the web dashboard queries these.
-- ============================================================================

-- Latest metric reading per post.
-- NOTE: with the new PK a post can now hold multiple rows at the same
-- captured_at (one per source_system); the precedence-aware rewrite from the
-- brief lands in the metrics step. Until then this returns the most-recent
-- snapshot(s) per post.
CREATE VIEW IF NOT EXISTS v_post_metrics_latest AS
SELECT m.*
FROM post_metrics m
JOIN (
  SELECT post_id, MAX(captured_at) AS max_cap
  FROM post_metrics GROUP BY post_id
) last ON last.post_id = m.post_id AND last.max_cap = m.captured_at;

-- ONE current row per post, MULTI-SOURCE-SAFE (the precedence-aware rewrite the
-- brief deferred, landed 2026-07-09 when air_meta activated): each post's latest
-- snapshot PER source_system, MAX-merged per column. Unlike v_post_metrics_latest,
-- a newer 'meta' row (which carries only engagement counts / IG-video views) can
-- never evict an older Sprout row's views/impressions/reach. The web tier's
-- LATEST_METRICS_CTE inlines this same SQL (deploy-gap safety — the read API must
-- not depend on a view that only exists after the next ingest's init_db).
CREATE VIEW IF NOT EXISTS v_post_metrics_current AS
SELECT post_id,
       MAX(views)       AS views,
       MAX(impressions) AS impressions,
       MAX(reach)       AS reach,
       MAX(likes)       AS likes,
       MAX(comments)    AS comments,
       MAX(shares)      AS shares,
       MAX(saves)       AS saves,
       MAX(engagements) AS engagements,
       MAX(watch_time_seconds) AS watch_time_seconds,
       MAX(engagement_rate)    AS engagement_rate,
       MAX(captured_at) AS captured_at
FROM (
  SELECT m.* FROM post_metrics m
  JOIN (SELECT post_id, source_system, MAX(captured_at) AS mc
        FROM post_metrics GROUP BY post_id, source_system) l
    ON l.post_id = m.post_id AND l.source_system = m.source_system
   AND l.mc = m.captured_at
)
GROUP BY post_id;

-- Per-post detail + the Alt vs Main split (group by handle_type or pipeline).
-- Reads v_post_metrics_current (one row per post) — v_post_metrics_latest can
-- return one row per source_system, which would fan this view out per post.
CREATE VIEW IF NOT EXISTS v_post_performance AS
SELECT
  p.post_id, p.platform, p.handle, p.handle_type, p.permalink, p.published_at,
  c.content_id, c.title AS content_title, c.pipeline,
  c.source_drive_url, c.clickup_url,
  m.impressions, m.views, m.reach, m.likes, m.comments, m.shares, m.saves,
  m.watch_time_seconds, m.engagement_rate, m.captured_at AS metrics_as_of
FROM posts p
LEFT JOIN content c                ON c.content_id = p.content_id
LEFT JOIN v_post_metrics_current m ON m.post_id    = p.post_id;

-- Per-content totals (sum across its posts) — feeds "repurpose the winners".
-- v_post_metrics_current (one row per post): summing v_post_metrics_latest would
-- double-count any post whose latest capture day holds sprout AND meta rows.
CREATE VIEW IF NOT EXISTS v_content_totals AS
SELECT
  c.content_id, c.title, c.pipeline, c.source_drive_url, c.clickup_url,
  COUNT(p.post_id)               AS posts,
  COALESCE(SUM(m.views),0)       AS total_views,
  COALESCE(SUM(m.impressions),0) AS total_impressions
FROM content c
LEFT JOIN posts p                  ON p.content_id = c.content_id
LEFT JOIN v_post_metrics_current m ON m.post_id    = p.post_id
GROUP BY c.content_id, c.title, c.pipeline, c.source_drive_url, c.clickup_url;

-- Leaderboard: split credit, each credited person gets the content's full totals.
-- DISTINCT (person, content) so dual-role credits don't double-count.
CREATE VIEW IF NOT EXISTS v_person_leaderboard AS
SELECT
  pe.person_id, pe.display_name,
  COUNT(DISTINCT ct.content_id)         AS credited_content,
  COALESCE(SUM(ct.total_views),0)       AS total_views,
  COALESCE(SUM(ct.total_impressions),0) AS total_impressions
FROM people pe
JOIN (SELECT DISTINCT content_id, person_id FROM credits) cr ON cr.person_id = pe.person_id
JOIN v_content_totals ct ON ct.content_id = cr.content_id
GROUP BY pe.person_id, pe.display_name
ORDER BY total_views DESC;

-- ----------------------------------------------------------------------------
-- v_post_metrics_velocity — the momentum read path.
-- Δt-AWARE per-day growth between a post's two most-recent snapshots. The rate
-- divides the metric delta by the ACTUAL elapsed days between captures
-- (julianday diff), NOT an assumed 1 day. So a missed snapshot day just produces
-- a longer averaged interval (lower resolution) and never a wrong rate — gaps
-- degrade resolution, not correctness. Empty until a post has >= 2 snapshots.
-- Reads post_metrics directly (the history table) — no new table.
-- Metrics are lifetime/cumulative, so a positive delta = growth since last capture.
-- ----------------------------------------------------------------------------
CREATE VIEW IF NOT EXISTS v_post_metrics_velocity AS
WITH ranked AS (
  -- SPROUT-ONLY: velocity is "growth between consecutive snapshots of the same
  -- series". Mixing sources would pair a Sprout snapshot with an air_meta row
  -- (whose views/impressions/reach are mostly NULL by the guarded overlay) and
  -- NULL out the deltas — movers would silently lose FB/IG coverage.
  SELECT post_id, captured_at, impressions, views, reach, engagements,
         ROW_NUMBER() OVER (PARTITION BY post_id ORDER BY captured_at DESC) AS rn
  FROM post_metrics
  WHERE source_system = 'sprout'
)
SELECT
  cur.post_id,
  cur.captured_at                                    AS captured_at,
  prev.captured_at                                   AS prev_captured_at,
  ROUND(julianday(cur.captured_at) - julianday(prev.captured_at), 4) AS interval_days,
  cur.impressions - prev.impressions                 AS d_impressions,
  cur.views       - prev.views                       AS d_views,
  cur.reach       - prev.reach                        AS d_reach,
  cur.engagements - prev.engagements                 AS d_engagements,
  -- per-day rates: Δmetric / Δdays. Guarded so a zero/negative interval -> NULL
  -- rather than a divide-by-zero or a bogus rate.
  CASE WHEN julianday(cur.captured_at) > julianday(prev.captured_at)
       THEN ROUND((cur.impressions - prev.impressions) /
                  (julianday(cur.captured_at) - julianday(prev.captured_at)), 2) END AS impressions_per_day,
  CASE WHEN julianday(cur.captured_at) > julianday(prev.captured_at)
       THEN ROUND((cur.views - prev.views) /
                  (julianday(cur.captured_at) - julianday(prev.captured_at)), 2) END AS views_per_day,
  CASE WHEN julianday(cur.captured_at) > julianday(prev.captured_at)
       THEN ROUND((cur.reach - prev.reach) /
                  (julianday(cur.captured_at) - julianday(prev.captured_at)), 2) END AS reach_per_day
FROM ranked cur
JOIN ranked prev ON prev.post_id = cur.post_id AND prev.rn = cur.rn + 1
WHERE cur.rn = 1;

-- ----------------------------------------------------------------------------
-- v_orphan_candidates — Sprout-only candidate inventory for the multimodal matcher.
-- PURE DERIVE (no external calls, no stored state). For each IG "orphan" (IG-titled
-- main-pipeline content carrying a Drive link but no matched post), window the Sprout
-- posts that could be its published self:
--   * platform-aware: candidate.platform = the orphan's content.platform;
--   * a MAIN handle, classified by handle STRING ('founder pr-i-me' = @founderhq main),
--     NOT handle_type — sprout.py marks EVERY sprout post handle_type='alt', so the
--     string is the only main/alt signal;
--   * published within [date_done - 1 day, date_done + 14 days];
--   * INSTAGRAM_STORY excluded — ephemeral (24h) + structurally non-matchable; orphans
--     are feed content. (Remove that predicate to include stories.)
-- Each candidate carries permalink, native IG media id (the igmed:<id> suffix that
-- sprout.py stores as native_post_id), published_at, and post_type.
-- NOTE: the main-handle IN(...) list MUST stay in sync with ingest/candidates.MAIN_HANDLES.
-- ----------------------------------------------------------------------------
CREATE VIEW IF NOT EXISTS v_orphan_candidates AS
SELECT
  o.content_id            AS orphan_content_id,
  o.title                 AS orphan_title,
  o.platform              AS platform,
  o.date_done             AS orphan_date_done,
  o.asset_type            AS orphan_asset_type,
  o.primary_asset_file_id AS orphan_primary_asset_file_id,
  o.source_drive_url      AS orphan_drive_url,
  p.post_id               AS candidate_post_id,
  p.permalink             AS candidate_permalink,
  p.native_post_id        AS candidate_native_media_id,
  p.published_at          AS candidate_published_at,
  p.post_format           AS candidate_post_type,
  p.handle                AS candidate_handle
FROM content o
JOIN posts p
  ON p.source = 'sprout'
 AND p.platform = o.platform
 AND lower(p.handle) IN ('founder pr-i-me')
 AND p.post_format <> 'INSTAGRAM_STORY'
 AND date(p.published_at) BETWEEN date(o.date_done, '-1 days') AND date(o.date_done, '+14 days')
WHERE o.date_done IS NOT NULL
  AND o.source_drive_url LIKE '%drive.google%'
  AND (o.title LIKE '[IG%' OR o.title LIKE '%IG REEL%' OR lower(o.title) LIKE '%instagram%')
  AND NOT EXISTS (SELECT 1 FROM posts p3 WHERE p3.content_id = o.content_id);

-- ----------------------------------------------------------------------------
-- v_fb_orphan_candidates — the Facebook analogue of v_orphan_candidates.
-- For each FB "orphan" (Facebook-platform main-pipeline content with a Drive link
-- but no matched post) window the Sprout FB posts from @founderhq's MAIN FB page that
-- could be its published self:
--   * platform-aware: candidate.platform = the orphan's content.platform (= facebook);
--   * the MAIN FB page, keyed by the {page_id}_ prefix of native_post_id
--     (page 55999999003 = "Founder Prime") — NOT handle: several FB pages share the
--     "Founder Prime" handle string, so the page id is the unambiguous main-page anchor;
--   * published within [date_done - 1 day, date_done + 14 days].
-- Keying is settled (native-id): candidate_native_media_id = posts.native_post_id
-- ({page_id}_{post_id}), which matcher/fb_thumbs.FBGraphThumbnailSource fetches directly.
-- Orphans are identified by content.platform (Phase 0 set it reliably), not title markers.
-- NOTE: the page-id literal MUST stay in sync with ingest/fb_candidates.FB_MAIN_PAGE_ID.
-- ----------------------------------------------------------------------------
CREATE VIEW IF NOT EXISTS v_fb_orphan_candidates AS
SELECT
  o.content_id            AS orphan_content_id,
  o.title                 AS orphan_title,
  o.platform              AS platform,
  o.date_done             AS orphan_date_done,
  o.asset_type            AS orphan_asset_type,
  o.primary_asset_file_id AS orphan_primary_asset_file_id,
  o.source_drive_url      AS orphan_drive_url,
  p.post_id               AS candidate_post_id,
  p.permalink             AS candidate_permalink,
  p.native_post_id        AS candidate_native_media_id,
  p.published_at          AS candidate_published_at,
  p.post_format           AS candidate_post_type,
  p.handle                AS candidate_handle
FROM content o
JOIN posts p
  ON p.source = 'sprout'
 AND p.platform = o.platform
 AND instr(p.native_post_id, '_') > 0
 AND substr(p.native_post_id, 1, instr(p.native_post_id, '_') - 1) = '55999999003'
 AND date(p.published_at) BETWEEN date(o.date_done, '-1 days') AND date(o.date_done, '+14 days')
WHERE o.date_done IS NOT NULL
  AND lower(coalesce(o.platform, '')) = 'facebook'
  AND o.source_drive_url LIKE '%drive.google%'
  AND NOT EXISTS (SELECT 1 FROM posts p3 WHERE p3.content_id = o.content_id);

-- ----------------------------------------------------------------------------
-- Publer per-post scheduling provenance (the SHARED-CHANNEL SPLITTER's ground
-- truth; FVVE FB is instance one). Channel-generic: rows cover any account in
-- the Publer workspace. `source` matters for honesty — 'sync' rows are Publer's
-- history import and always carry the owner seat, so their user is MEANINGLESS
-- for attribution (the classifier must skip them).
-- ----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS publer_posts (
  publer_id      TEXT PRIMARY KEY,     -- opaque Publer id (ObjectId or legacy int)
  workspace_id   TEXT,
  account_id     TEXT NOT NULL,        -- Publer account id (e.g. FVVE FB page account)
  network        TEXT,                 -- fb_page / instagram / ...
  state          TEXT,                 -- published | published_deleted | failed | ...
  post_type      TEXT,                 -- photo / video / status / link
  source         TEXT,                 -- schedule | post_now | sync (sync user = owner seat, not real)
  scheduled_at   TEXT,                 -- ISO w/ offset; on published rows ≈ actual publish time
  post_link      TEXT,                 -- {page}_{story} for status/link; /reel/{video_id}; photo fbid
  fb_video_id    TEXT,                 -- details.fb_upload_video_id (reels)
  text           TEXT,                 -- caption
  first_comment  TEXT,                 -- scheduled first-comment text (comments[0].text), when present
  user_id        TEXT,                 -- the SCHEDULING SEAT (Publer member id)
  user_name      TEXT,
  fetched_at     TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_publer_posts_account ON publer_posts(account_id, scheduled_at);

-- Seat -> person mapping, held as DATA (never hardcoded). A seat row with
-- person_id NULL is a KNOWN seat deliberately left unmapped (e.g. the shared
-- owner seat) — its posts surface as "unmapped seat" for a human decision and
-- are NEVER silently attributed. Emails/names refresh from the API; person_id
-- is only ever set by a human (or the conservative local-part auto-map at seed).
CREATE TABLE IF NOT EXISTS publer_seats (
  user_id    TEXT PRIMARY KEY,          -- Publer member/user id
  email      TEXT,
  name       TEXT,
  person_id  TEXT,                      -- people.person_id; NULL = unmapped (surfaced)
  note       TEXT,
  updated_at TEXT,
  -- ON DELETE SET NULL: deleting a suppressed/merged person UNMAPS the seat (its
  -- posts then surface) instead of the FK blocking the delete. attribute.py's
  -- purge/prune also clear it explicitly, so this holds on tables that predate
  -- this clause too.
  FOREIGN KEY (person_id) REFERENCES people(person_id) ON DELETE SET NULL
);

-- Resolved Publer -> our-posts joins, one row per OUR post (albums are 1 Publer
-- post -> N sprout rows, all scheduled by the same seat). join_method records
-- HOW the row resolved: story_id (exact native id), permalink (reel video id),
-- timestamp (±window fallback for FB photos, whose Publer fbid never matches
-- Sprout's story id). delta_s keeps the timestamp evidence auditable.
CREATE TABLE IF NOT EXISTS publer_post_links (
  post_id     TEXT PRIMARY KEY,         -- posts.post_id
  publer_id   TEXT NOT NULL,
  join_method TEXT NOT NULL,            -- story_id | permalink | timestamp
  delta_s     REAL,                     -- timestamp joins: |publer - published| seconds
  mixed_seats INTEGER NOT NULL DEFAULT 0, -- 1 = the ±window held rows from >1 SEAT:
                                        -- the closest-Δt pick is recorded but is NOT
                                        -- defensible attribution — consumers must
                                        -- surface these, never seat-credit them.
  resolved_at TEXT NOT NULL,
  FOREIGN KEY (publer_id) REFERENCES publer_posts(publer_id)
);
CREATE INDEX IF NOT EXISTS idx_publer_links_publer ON publer_post_links(publer_id);

-- Per-post attribution — the shared-channel splitter's OUTPUT (rebuilt
-- declaratively by ingest/publer.py classify_attribution on every sync).
-- Precedence (confirmed rule shape, 2026-07-09): signature -> Perplexity;
-- else mapped Publer seat -> person; everything else records WHY it wasn't
-- attributed (unmapped_seat / ambiguous_join / sync_source / other_source) so
-- those posts SURFACE for a human instead of being silently credited. Consumers:
-- ingest/auto_credit.py (credits lens) and web/registry.py's posting board
-- (ownership-lens per-post override).
CREATE TABLE IF NOT EXISTS post_attribution (
  post_id       TEXT PRIMARY KEY,       -- posts.post_id
  content_id    TEXT,
  person_id     TEXT,                   -- NULL = not per-post-attributable (see method)
  method        TEXT NOT NULL,          -- signature | publer_seat | unmapped_seat
                                        --   | ambiguous_join | sync_source | other_source
  signature_hit INTEGER NOT NULL DEFAULT 0,
  seat_user_id  TEXT,                   -- the scheduling seat (audit trail)
  publer_id     TEXT,
  classified_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_post_attr_person ON post_attribution(person_id);

-- ---------------------------------------------------------------------------
-- A.I.R. feature store (Path A, part 2 — ingest/air_insights.py). The HONEST
-- driver-modelling feature candidates from the 2026-07-09 AIR recon, keyed by
-- OUR post_id via the same id normalization as air_meta. Deliberately skipped
-- traps: page_daily_metrics.followers_count (all-zeros on every platform) and
-- A.I.R.'s X/LinkedIn post rows (100% Sprout mirrors — zero independent signal).
-- ---------------------------------------------------------------------------

-- Per-post DAILY view trajectories (A.I.R. {fb,ig,tt,th}_post_daily_views).
-- This is a PER-DAY FLOW (delta) feed, NOT cumulative — summing it does not recover
-- lifetime. It does NOT inherit the air_meta measured-equivalence guard, so the raw
-- daily value means different things per platform: metric_kind records which, and
-- source_system is the ingest feed (A.I.R.), NOT the platform's parent company.
CREATE TABLE IF NOT EXISTS post_daily_views (
  post_id       TEXT NOT NULL,          -- posts.post_id (ours)
  metric_date   TEXT NOT NULL,          -- YYYY-MM-DD
  views         INTEGER,                -- the stored daily value; metric_kind says what it IS
  source_system TEXT NOT NULL DEFAULT 'air',  -- the feed we read (A.I.R.), all platforms
  -- What the `views` number actually is, per air_meta's measured verdicts (2026-07-09):
  --   'views'       IG video, TikTok, Threads — native/Graph view counts
  --   'impressions' FB non-video (≈Sprout impressions, 0.994) and IG non-video (static)
  --   'plays'       FB video (1.70x Sprout views — total plays, not 3s views)
  -- So FB is NEVER a Sprout-comparable "view"; cross-platform view comparison must
  -- filter on metric_kind='views'. NULL only on rows predating this column's backfill.
  metric_kind   TEXT,
  PRIMARY KEY (post_id, metric_date)
);
CREATE INDEX IF NOT EXISTS idx_post_daily_views_date ON post_daily_views(metric_date);

-- YouTube per-post traffic sources (A.I.R. post_traffic_sources, YT-only).
CREATE TABLE IF NOT EXISTS post_traffic_sources (
  post_id      TEXT NOT NULL,           -- posts.post_id (ours)
  metric_date  TEXT NOT NULL,
  source_label TEXT NOT NULL,           -- SHORTS | YT_SEARCH | SUBSCRIBER | ...
  views        INTEGER,
  PRIMARY KEY (post_id, metric_date, source_label)
);

-- TikTok impression sources (A.I.R. sprout_post_performance impression_source_*,
-- >0 only on TikTok — a column family our own Sprout ingest does not capture).
CREATE TABLE IF NOT EXISTS post_impression_sources (
  post_id      TEXT NOT NULL,           -- posts.post_id (ours)
  captured_at  TEXT NOT NULL,           -- snapshot day (lifetime values)
  source_label TEXT NOT NULL,           -- for_you | follow | hashtag | profile | sound | other
  impressions  INTEGER,
  PRIMARY KEY (post_id, captured_at, source_label)
);

-- YouTube watch time (A.I.R. sprout_post_performance.estimated_minutes_watched,
-- >0 only on YouTube — not captured by our own Sprout ingest).
CREATE TABLE IF NOT EXISTS post_watch_time (
  post_id         TEXT NOT NULL,        -- posts.post_id (ours)
  captured_at     TEXT NOT NULL,        -- snapshot day (lifetime value)
  minutes_watched REAL,
  PRIMARY KEY (post_id, captured_at)
);

-- ---------------------------------------------------------------------------
-- Daily Trend Report (external TT/X trend-watch task -> JSON drop/upload,
-- ingest/trend_report.py). The external task has NO access to Founder's material,
-- so by design it emits trends only: unmatched_trends is the PRIMARY array and
-- briefs[] may arrive empty indefinitely — both shapes are tolerated. Corpus
-- anchoring ("has Founder said something on this?") happens on OUR side, not in
-- the scheduled prompt.
-- ---------------------------------------------------------------------------

-- One row per report day. report_date is the idempotency key: a same-day
-- re-upload REPLACES that day's report row + items (supersede), other days
-- are untouched, so the store accumulates day-over-day.
CREATE TABLE IF NOT EXISTS trend_reports (
  report_date    TEXT PRIMARY KEY,     -- YYYY-MM-DD from the payload (NOT upload time)
  schema_version INTEGER NOT NULL,     -- payload schema_version (unknown versions are refused at ingest)
  quiet_day      INTEGER NOT NULL DEFAULT 0,   -- payload quiet_day (0/1)
  briefs_count   INTEGER NOT NULL DEFAULT 0,   -- briefs[] length (0 expected — see above)
  trends_count   INTEGER NOT NULL DEFAULT 0,   -- unmatched_trends[] length
  source_file    TEXT,                 -- drop-dir file this came from (provenance)
  ingested_at    TEXT                  -- ISO8601 when last (re)ingested
);

-- One row per (report day, item). A trend `id` is STABLE across days: the same
-- trend_id on consecutive report_dates is a CONTINUING trend, so momentum
-- history accumulates one row per day it charts. kind separates the primary
-- unmatched_trends ('trend') from briefs ('brief'), whose unsettled shape is
-- kept verbatim in `raw` rather than forced into columns.
CREATE TABLE IF NOT EXISTS trend_report_items (
  report_date    TEXT NOT NULL,        -- trend_reports.report_date
  trend_id       TEXT NOT NULL,        -- stable across days (the day-over-day continuity key)
  kind           TEXT NOT NULL DEFAULT 'trend',  -- 'trend' | 'brief'
  trend_name     TEXT,
  platforms      TEXT,                 -- JSON array, e.g. ["tiktok","x"]
  why_now        TEXT,
  momentum       TEXT,                 -- building|sustained|fading|spiking... (stored verbatim, not an enum)
  evidence_links TEXT,                 -- JSON array of URLs
  raw            TEXT,                 -- the item object verbatim (unknown fields survive re-serialization)
  PRIMARY KEY (report_date, trend_id, kind),
  FOREIGN KEY (report_date) REFERENCES trend_reports(report_date)
);
CREATE INDEX IF NOT EXISTS idx_trend_items_trend ON trend_report_items(trend_id, report_date);

-- Weekly-deck shoutout lines — the USER'S verbatim per-week text for the four Shoutout
-- boxes (deck slides 3 + 5), keyed (platform, week, slot) so REGENERATING a deck keeps
-- what was written. body = '' is an explicit "no shoutout on this slot" (clears the
-- line); a missing row means "no user entry" (the auto editor credit stands). Never
-- AI-generated — this table only ever holds what a person typed in the generate flow.
CREATE TABLE IF NOT EXISTS deck_shoutouts (
  platform   TEXT NOT NULL,            -- instagram|facebook|youtube|linkedin
  week       TEXT NOT NULL,            -- Sun–Sat team week label, e.g. '2026-W28'
  slot       TEXT NOT NULL,            -- static_top1|static_top2|video_top1|video_top2
  body       TEXT NOT NULL,            -- the verbatim line ('' = explicitly cleared)
  updated_by TEXT,                     -- session email (audit trail, like the sync button)
  updated_at TEXT NOT NULL,            -- ISO8601 UTC
  PRIMARY KEY (platform, week, slot)
);

-- ---------------------------------------------------------------------------
-- trend_corpus_matches: OUR-side lexical anchoring of a landed trend_report_item
-- to Founder's own material — "does the channel have something on this trend?".
-- Written by ingest/trend_corpus.py as an idempotent sync step, one row per
-- (report_date, trend_id) mirroring trend_report_items' grain.
--
-- EVIDENCE-STRUCTURE gated, NOT score-thresholded (BM25 is not comparable across
-- queries — a sibling-sense "Big Brother" false positive out-scored a real World
-- Cup hit). tier: 'A' = a whole piece exists (anchor in a video TITLE + passage
-- corroboration in that same video); 'B' = talked-about (>=3 distinct videos with
-- multi-word phrase-anchor passage hits + co-term sense guard); 'abstain' = the
-- default, first-class outcome. abstain_reason records WHY.
--
-- AUDIT: the human precision audit CLEARED 2026-07-14 (Tier A 14/15 = 0.93,
-- Tier B 10/11 = 0.91, record in docs/trend-corpus-audit-2026-07-14/), so the
-- matcher is eligible to surface. There is still deliberately NO consumer —
-- the first (a "Worth trying next week" deck slide) is scoped separately.
--
-- Honesty carried in the row: captions have NO speaker attribution, so `claim`
-- is always worded "on Founder's channel", never "Founder said". `coverage_through`
-- (the frozen transcript date) is surfaced on every receipt; `evidence` labels
-- archival (pre-2026) material as such and separates the two evidence types
-- (channel_material = transcript, published_packaging = our content hooks).
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS trend_corpus_matches (
  report_date      TEXT NOT NULL,        -- trend_report_items.report_date
  trend_id         TEXT NOT NULL,        -- trend_report_items.trend_id
  tier             TEXT NOT NULL,        -- 'A' | 'B' | 'abstain'
  claim            TEXT,                 -- human-readable, "on Founder's channel ..." (never "Founder said")
  anchors          TEXT,                 -- JSON array of anchors used (alias-derived tagged)
  evidence         TEXT,                 -- JSON bundle: channel_material[], published_packaging[], sense_guard, archival_only
  abstain_reason   TEXT,                 -- when tier='abstain': no_anchor|no_evidence|too_few_videos|sense_guard_failed
  coverage_through TEXT,                 -- frozen transcript date, surfaced on every receipt (e.g. 2026-03-31)
  matched_at       TEXT,                 -- ISO8601 when computed
  PRIMARY KEY (report_date, trend_id),
  FOREIGN KEY (report_date) REFERENCES trend_reports(report_date)
);
CREATE INDEX IF NOT EXISTS idx_trend_corpus_trend ON trend_corpus_matches(trend_id, report_date);

-- ---------------------------------------------------------------------------
-- plays: the first consumer of trend_corpus_matches. One play per
-- (trend_id, report_date) — a JUXTAPOSED, separately-labeled intelligence unit:
-- trend context (verbatim from trend_report_items), Founder material (the match's
-- audited claim + evidence bundle, archival labeling intact), an asset path,
-- and optionally ONE platform-matched driver suggestion snapshot. Never a fused
-- recommendation — the human composes.
--
-- Composed by ingest/plays.py as a sync step AFTER trend_corpus (same
-- TREND_CORPUS_MATCH_ENABLED gate — plays are a pure derivation of matches).
-- Idempotent per (trend_id, report_date); recomposition refreshes derived
-- fields but NEVER clobbers a manual status (acted/dismissed) or the freshness
-- stamp. Plays age out (status='aged_out', reason recorded) when their trend
-- goes fading or drops off the latest landed report — recorded, never deleted.
--
-- ASSET PATH RANKING (measured over the 26 audited A/B matches, 2026-07-14):
-- the timestamped YouTube watch-link is the PRIMARY path (26/26 matches carry
-- one); a ClickUp ticket (6/26) and a Drive link (2/26) are BONUS rungs that
-- raise the score when present — their absence is normal, not a gap.
--
-- score = momentum_weight x tier_weight x asset_weight, computed at composition
-- (spiking 3 / building 2 / sustained 1 / fading 0; unknown momentum values are
-- conservative: weight 1, never act-now). Tier A + Drive outranks Tier B archival.
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS plays (
  trend_id         TEXT NOT NULL,        -- trend_report_items.trend_id
  report_date      TEXT NOT NULL,        -- the report that composed this play
  week_start       TEXT NOT NULL,        -- Sunday (ISO date) of report_date's Sun–Sat team week
  created_at       TEXT NOT NULL,        -- ISO8601 UTC when first composed
  tier             TEXT NOT NULL,        -- 'A' | 'B' (abstains never compose)
  trend_name       TEXT,
  platforms        TEXT,                 -- JSON array, verbatim from the trend item
  momentum         TEXT,                 -- momentum AT COMPOSITION, verbatim (not an enum)
  why_now          TEXT,
  evidence_links   TEXT,                 -- JSON array of trend-side URLs
  claim            TEXT,                 -- the match's claim, archival labeling intact
  evidence         TEXT,                 -- JSON: the match's evidence bundle, verbatim
  coverage_through TEXT,                 -- frozen transcript date (surfaced on the card)
  asset_watch_url  TEXT,                 -- PRIMARY: timestamped YouTube watch-link
  asset_clickup_url TEXT,                -- bonus rung: ticketed packaging hit
  asset_drive_url  TEXT,                 -- bonus rung: Drive-linked packaging hit
  driver_ref       TEXT,                 -- driver finding id snapshot (platform-matched)
  driver_note      TEXT,                 -- the suggestion text AT COMPOSITION
  driver_as_of     TEXT,                 -- date the driver payload was snapshotted
  score            REAL NOT NULL DEFAULT 0,
  status           TEXT NOT NULL DEFAULT 'fresh',  -- fresh|aged_out|acted|dismissed
  status_reason    TEXT,                 -- born_fading|trend_fading|dropped_off_feed|manual
  status_at        TEXT,                 -- ISO8601 of the last status change
  status_by        TEXT,                 -- session email for manual acted/dismissed
  freshness        TEXT NOT NULL DEFAULT 'unchecked',  -- unchecked|confirmed|stale (Grok gate)
  freshness_checked_at TEXT,
  freshness_evidence   TEXT,             -- JSON: cited X permalinks etc. — provisional, labeled
  PRIMARY KEY (trend_id, report_date)
);
CREATE INDEX IF NOT EXISTS idx_plays_week ON plays(week_start, score);

-- Grok freshness-gate call log — one row per Live Search call, whether it
-- succeeded or not. The daily budget (ingest/freshness.py) counts rows by
-- called_on, and the UI can total cost honestly.
CREATE TABLE IF NOT EXISTS play_freshness_calls (
  id          INTEGER PRIMARY KEY AUTOINCREMENT,
  called_at   TEXT NOT NULL,             -- ISO8601 UTC
  called_on   TEXT NOT NULL,             -- YYYY-MM-DD (index-only denormalization
                                         -- of called_at — the budget day key)
  trend_id    TEXT NOT NULL,
  report_date TEXT NOT NULL,
  verdict     TEXT,                      -- confirmed|stale; NULL = call failed
  cost_usd    REAL,                      -- estimated per-call cost
  error       TEXT
);
CREATE INDEX IF NOT EXISTS idx_freshness_day ON play_freshness_calls(called_on);

-- ---------------------------------------------------------------------------
-- trend_report_mirror: the Drive-fed daily "trend-report-dashboard" v1 payload
-- (report-mirror stream) that the /trends screen renders — the SECOND trend
-- stream, deliberately separate from trend_reports/_items above.
--
-- TWO STREAMS, ONE FEED CHAIN: /trends renders THIS table verbatim (browse);
-- the brief-items chain (trend_reports -> trend_report_items -> matcher ->
-- plays, the Ideas tab) is fed FROM this table by the ingest's adapter
-- (ingest/trend_mirror.py), which derives a contract-v1 payload and lands it
-- through the exact same drop-dir front door as a manual upload. A manually
-- dropped contract day ALWAYS beats the adapter's derivation for the same
-- date (sweep ordering: auto_trend_report_* sorts before trend_report_*, and
-- the sweep is last-file-wins per date) — signed off 2026-07-16.
--
-- payload is the FULL JSON, stored verbatim except thumbnail/image URLs,
-- which are rewritten to our authed cache paths (/api/trends/thumb/...)
-- BEFORE saving (the CDN URLs are signed and expire within hours). A fetch
-- miss keeps the original URL — the component degrades to a labelled tile,
-- and thumbs_missed carries the honest count. Unknown/extra payload fields
-- (e.g. keywords[] from 2026-07-16) survive untouched — Slice C reads them.
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS trend_report_mirror (
  report_date          TEXT PRIMARY KEY,     -- YYYY-MM-DD from the payload
  schema_version       INTEGER NOT NULL,     -- 1; higher versions are refused at ingest, never guess-mapped
  payload              TEXT NOT NULL,        -- full JSON, image URLs rewritten to local cache paths
  quiet_day            INTEGER NOT NULL DEFAULT 0,  -- denormalized from payload so the index never parses payloads
  source_file          TEXT,                 -- provenance: filename (local backfill or Drive name)
  source_file_id       TEXT,                 -- Drive file id (NULL for local-path ingests)
  source_modified_time TEXT,                 -- Drive modifiedTime / local file mtime (ISO8601)
  payload_hash         TEXT NOT NULL,        -- sha256 of the RAW file bytes (pre-rewrite) — idempotency key
  thumbs_cached        INTEGER NOT NULL DEFAULT 0,
  thumbs_missed        INTEGER NOT NULL DEFAULT 0,
  adapter_outcome      TEXT,                 -- written | skipped_manual_present | skipped_no_trends | dry_run
  ingested_at          TEXT NOT NULL         -- ISO8601 when last (re)ingested
);

-- ---------------------------------------------------------------------------
-- moment_pairs: HUMAN-CONFIRMED cut-identity pairs for the Second Chances
-- moment card (docs/moment-pairing-queue-step0-2026-07-29/). Four prior
-- sessions established no automatic mechanism supports cross-channel cut
-- identity (ticket lineage 13 pairs; Kliper alt-only; exact captions 47%
-- precision / 0-of-13 recall) — so a human confirms every grouping and this
-- table is that record. Machine proposals land as decision NULL (pending);
-- the queue writes confirmed / rejected / unsure. REJECTIONS ARE KEPT — with
-- an unvalidated matcher the accept rate per score band IS the calibration,
-- so a rejected row is a measurement, never garbage. Pre-confirmed seeds
-- carry their evidence in provenance and decided_by='seed', because measured
-- truth (deterministic ticket lineage; transcript tcov>=0.9) is not
-- re-adjudicated by hand. (post_a, post_b) is canonically ordered
-- post_a < post_b so the UNIQUE holds regardless of proposal direction.
-- Only CONFIRMED rows ever group anything anywhere.
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS moment_pairs (
  pair_id     INTEGER PRIMARY KEY,
  post_a      TEXT NOT NULL,               -- posts.post_id, lexicographically < post_b
  post_b      TEXT NOT NULL,
  score       REAL,                        -- trigram-Jaccard at proposal time; NULL for manual/seed
  signals     TEXT,                        -- JSON array of evidence names, e.g. ["caption_trigram"]
  provenance  TEXT NOT NULL,               -- 'machine' | 'manual' | 'seed_ticket_lineage' | 'seed_transcript_confirmed'
  decision    TEXT,                        -- NULL = pending | 'confirmed' | 'rejected' | 'unsure'
  decided_by  TEXT,                        -- session email, or 'seed' for pre-confirmed rows
  decided_at  TEXT,                        -- ISO8601
  created_at  TEXT NOT NULL,               -- ISO8601
  UNIQUE(post_a, post_b)
);
CREATE INDEX IF NOT EXISTS idx_moment_pairs_decision ON moment_pairs(decision);

-- link_suggestions: the matcher's PROPOSED (ticket -> live post) pairings, awaiting
-- a human. This table is the pilot: nothing here has touched ClickUp, and nothing
-- here counts toward any Editor aggregate until `status = 'affirmed'`.
--
-- WHY A TABLE AND NOT A REUSE OF match_proposals. That table is the VISUAL/TEXT
-- cascade's output, keyed (orphan_content_id, candidate_media_id), carrying phash
-- and cosine columns this scorer does not produce — and scripts/run_orphans.py
-- DROP-rebuilds it. A suggestion carrying a human decision must not live in a
-- table another job is entitled to drop.
--
-- STATUS IS THE WHOLE CONTRACT:
--   pending    proposed, nobody has looked. INVISIBLE to every aggregate.
--   affirmed   a human confirmed it. THIS is what fires the ClickUp write and
--              what makes the post count toward the Editor's numbers.
--   rejected   a human said no. The post is released to re-compete.
--   superseded a later run found a better pairing for this ticket.
CREATE TABLE IF NOT EXISTS link_suggestions (
  suggestion_id  TEXT PRIMARY KEY,          -- '<content_id>::<post_id>'
  content_id     TEXT NOT NULL,
  post_id        TEXT NOT NULL,
  post_key       TEXT,                      -- the canonical id, for the contested check
  permalink      TEXT,                      -- what would be written to the Live Link field
  score          REAL NOT NULL,             -- the SINGLE composite confidence
  band           TEXT NOT NULL,             -- 'suggested' | 'review'
  breakdown      TEXT,                      -- JSON: per-signal contributions + availability
  contested      INTEGER NOT NULL DEFAULT 0,-- 1 = this post is proposed for >1 ticket
  ambiguous      INTEGER NOT NULL DEFAULT 0,-- 1 = winner did not clear its own runner-up
  runner_up_score    REAL,                  -- the second-best candidate's score
  runner_up_post_id  TEXT,                  -- ...and which post it was
  rank           INTEGER NOT NULL DEFAULT 0,-- 0 = this ticket's best candidate
  status         TEXT NOT NULL DEFAULT 'pending',
  proposed_at    TEXT NOT NULL,
  generated_by   TEXT,                      -- run stamp, so a batch is attributable
  decided_by     TEXT,
  decided_at     TEXT,
  decided_note   TEXT,
  UNIQUE (content_id, post_id)
);

CREATE INDEX IF NOT EXISTS ix_link_suggestions_content
  ON link_suggestions(content_id, rank);
CREATE INDEX IF NOT EXISTS ix_link_suggestions_status
  ON link_suggestions(status, band, score DESC);

-- ONE LIVE POST CAN BE AFFIRMED ONTO AT MOST ONE TICKET. The contested FLAG is the
-- UX (a reviewer sees the collision and decides); this index is the SAFETY. Without
-- it, two reviewers confirming the same flagged post put one live URL on two
-- tickets — the only irreversible outcome in the whole flow, and the one thing a
-- warning banner cannot prevent. Partial, so any number of PENDING suggestions may
-- compete for the same post.
CREATE UNIQUE INDEX IF NOT EXISTS uq_link_suggestions_affirmed_post
  ON link_suggestions(post_id) WHERE status = 'affirmed';

-- JOB LEDGER. Append-only history of what each sync phase actually accomplished.
--
-- web/syncjob recorded {"ok": true, "seconds": n} into a file it OVERWROTE every
-- run, so there was no history and, worse, no record of WORK. A phase that did
-- nothing was indistinguishable from one that worked -- the shape of every silent
-- failure found on 2026-10-01 (Drive links unresolved for months, the visual
-- signal never firing for five weeks, Kliper reading a fallback source). `units`
-- is the column that makes the difference visible; web/job_health turns it into a
-- verdict, and EMPTY (succeeded, expected work, did zero) is a failure state.
CREATE TABLE IF NOT EXISTS job_runs (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    job         TEXT    NOT NULL,
    started_at  TEXT    NOT NULL,
    finished_at TEXT    NOT NULL,
    ok          INTEGER NOT NULL,
    units       INTEGER,            -- NULL = the phase does not report work yet
    seconds     REAL,
    error       TEXT,
    triggered_by TEXT
);
CREATE INDEX IF NOT EXISTS ix_job_runs_job_finished ON job_runs (job, finished_at DESC);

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
-- ============================================================================

PRAGMA foreign_keys = ON;

-- people: anyone who can be credited (editors, repurposers, posters).
CREATE TABLE IF NOT EXISTS people (
  person_id    TEXT PRIMARY KEY,      -- Drive email when known, else a stable slug
  display_name TEXT,                  -- e.g. "Julia Castro"
  drive_email  TEXT,
  active       INTEGER DEFAULT 1,     -- 0/1
  first_seen   TEXT                   -- ISO8601
);

-- content: one row per source asset / creative. Belongs to one pipeline.
CREATE TABLE IF NOT EXISTS content (
  content_id           TEXT PRIMARY KEY,  -- source Drive file id, or Kliper clip-group id
  title                TEXT,
  pipeline             TEXT,              -- 'alt' | 'main'
  origin               TEXT,              -- 'kliper' | 'clickup'
  source_drive_file_id TEXT,
  source_drive_url     TEXT,              -- the repurposing link
  clickup_task_id      TEXT,
  clickup_url          TEXT,
  went_live_at         TEXT,              -- ClickUp completed / first publish (ISO8601)
  created_at           TEXT
);

-- credits: the split-credit bridge. THE table that makes the leaderboard work.
CREATE TABLE IF NOT EXISTS credits (
  content_id TEXT NOT NULL,
  person_id  TEXT NOT NULL,
  role       TEXT NOT NULL,              -- 'editor' | 'repurposer'
  source     TEXT,                       -- 'kliper' | 'clickup' (where the credit came from)
  PRIMARY KEY (content_id, person_id, role),
  FOREIGN KEY (content_id) REFERENCES content(content_id),
  FOREIGN KEY (person_id)  REFERENCES people(person_id)
);

-- posts: one row per platform-publish. Holds every join key we collect.
CREATE TABLE IF NOT EXISTS posts (
  post_id        TEXT PRIMARY KEY,       -- platform + native_post_id, else hashed permalink
  content_id     TEXT,
  platform       TEXT,                   -- tiktok|youtube|x|linkedin|facebook|threads|instagram|snapchat|substack|bluesky
  handle         TEXT,                   -- profile/handle posted to
  handle_type    TEXT,                   -- 'alt' | 'main'  (powers the Alt vs Main split)
  permalink      TEXT,                   -- universal join key
  native_post_id TEXT,
  sprout_post_id TEXT,                   -- from the Kliper patch (alt pipeline)
  publer_post_id TEXT,
  kliper_clip_id TEXT,                   -- bridge back to the source asset
  source         TEXT,                   -- 'kliper' | 'clickup' | 'mobile' | 'export'
  published_at   TEXT,
  ingested_at    TEXT,
  FOREIGN KEY (content_id) REFERENCES content(content_id)
);

-- post_metrics: append-only snapshots so you get growth, not just a frozen number.
CREATE TABLE IF NOT EXISTS post_metrics (
  post_id            TEXT NOT NULL,
  captured_at        TEXT NOT NULL,      -- ISO8601
  source_system      TEXT,               -- 'sprout'|'publer'|'youtube'|'export'|'manual'
  impressions        INTEGER,
  views              INTEGER,
  reach              INTEGER,
  likes              INTEGER,
  comments           INTEGER,
  shares             INTEGER,
  saves              INTEGER,
  watch_time_seconds INTEGER,
  engagement_rate    REAL,
  PRIMARY KEY (post_id, captured_at),
  FOREIGN KEY (post_id) REFERENCES posts(post_id)
);

CREATE INDEX IF NOT EXISTS idx_posts_content    ON posts(content_id);
CREATE INDEX IF NOT EXISTS idx_posts_platform   ON posts(platform);
CREATE INDEX IF NOT EXISTS idx_posts_handletype ON posts(handle_type);
CREATE INDEX IF NOT EXISTS idx_credits_person   ON credits(person_id);
CREATE INDEX IF NOT EXISTS idx_metrics_post     ON post_metrics(post_id);

-- ============================================================================
-- VIEWS — the web dashboard queries these.
-- ============================================================================

-- Latest metric reading per post.
CREATE VIEW IF NOT EXISTS v_post_metrics_latest AS
SELECT m.*
FROM post_metrics m
JOIN (
  SELECT post_id, MAX(captured_at) AS max_cap
  FROM post_metrics GROUP BY post_id
) last ON last.post_id = m.post_id AND last.max_cap = m.captured_at;

-- Per-post detail + the Alt vs Main split (group by handle_type or pipeline).
CREATE VIEW IF NOT EXISTS v_post_performance AS
SELECT
  p.post_id, p.platform, p.handle, p.handle_type, p.permalink, p.published_at,
  c.content_id, c.title AS content_title, c.pipeline,
  c.source_drive_url, c.clickup_url,
  m.impressions, m.views, m.reach, m.likes, m.comments, m.shares, m.saves,
  m.watch_time_seconds, m.engagement_rate, m.captured_at AS metrics_as_of
FROM posts p
LEFT JOIN content c               ON c.content_id = p.content_id
LEFT JOIN v_post_metrics_latest m ON m.post_id    = p.post_id;

-- Per-content totals (sum across its posts) — feeds "repurpose the winners".
CREATE VIEW IF NOT EXISTS v_content_totals AS
SELECT
  c.content_id, c.title, c.pipeline, c.source_drive_url, c.clickup_url,
  COUNT(p.post_id)               AS posts,
  COALESCE(SUM(m.views),0)       AS total_views,
  COALESCE(SUM(m.impressions),0) AS total_impressions
FROM content c
LEFT JOIN posts p                 ON p.content_id = c.content_id
LEFT JOIN v_post_metrics_latest m ON m.post_id    = p.post_id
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

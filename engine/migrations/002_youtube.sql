-- =====================================================================
--  YouTube (via yt-dlp: public data, no login, no API key)
--  job types: youtube_video (a video URL), youtube_search (a keyword),
--             youtube_channel (a channel URL) -> discovered videos become youtube_video jobs
-- =====================================================================

-- SQLite cannot change a CHECK constraint in place: rebuild scrape_jobs with the new job types.
CREATE TABLE scrape_jobs_v2 (
  id              INTEGER PRIMARY KEY AUTOINCREMENT,
  batch_id        TEXT REFERENCES crawl_batches(id) ON DELETE SET NULL,
  job_type        TEXT NOT NULL CHECK (job_type IN ('web_page', 'sitemap', 'crawl',
                    'linkedin_profile', 'linkedin_company', 'linkedin_jobs', 'linkedin_posts',
                    'youtube_video', 'youtube_search', 'youtube_channel')),
  target          TEXT NOT NULL,
  domain          TEXT,
  payload         TEXT NOT NULL DEFAULT '{}',
  priority        INTEGER NOT NULL DEFAULT 5 CHECK (priority BETWEEN 1 AND 9),
  depth           INTEGER NOT NULL DEFAULT 0,
  status          TEXT NOT NULL DEFAULT 'queued' CHECK (status IN (
                    'queued', 'running', 'waiting_provider', 'done', 'dead', 'skipped')),
  attempts        INTEGER NOT NULL DEFAULT 0,
  max_attempts    INTEGER NOT NULL DEFAULT 4,
  next_run_at     TEXT NOT NULL DEFAULT (datetime('now')),
  locked_at       TEXT,
  locked_by       TEXT,
  last_error      TEXT,
  error_class     TEXT,
  provider_run_id INTEGER,
  page_id         INTEGER,
  created_at      TEXT NOT NULL DEFAULT (datetime('now')),
  updated_at      TEXT NOT NULL DEFAULT (datetime('now')),
  finished_at     TEXT
);
INSERT INTO scrape_jobs_v2 SELECT * FROM scrape_jobs;
DROP TABLE scrape_jobs;
ALTER TABLE scrape_jobs_v2 RENAME TO scrape_jobs;
CREATE UNIQUE INDEX scrape_jobs_active_uniq ON scrape_jobs (job_type, target)
  WHERE status IN ('queued', 'running', 'waiting_provider');
CREATE INDEX scrape_jobs_claim_idx  ON scrape_jobs (status, priority, next_run_at);
CREATE INDEX scrape_jobs_domain_idx ON scrape_jobs (domain, status);
CREATE INDEX scrape_jobs_upd_idx    ON scrape_jobs (updated_at);
CREATE INDEX scrape_jobs_batch_idx  ON scrape_jobs (batch_id);

CREATE TABLE yt_videos (
  id             INTEGER PRIMARY KEY AUTOINCREMENT,
  video_id       TEXT NOT NULL UNIQUE,
  url            TEXT NOT NULL,
  title          TEXT,
  channel        TEXT,
  channel_id     TEXT,
  channel_url    TEXT,
  subscribers    INTEGER,
  upload_date    TEXT,                 -- YYYY-MM-DD
  duration_s     INTEGER,
  views          INTEGER,
  likes          INTEGER,
  comment_count  INTEGER,
  categories     TEXT,
  tags           TEXT NOT NULL DEFAULT '[]',   -- JSON
  description    TEXT,
  language       TEXT,
  transcript     TEXT,                 -- caption text (manual captions preferred over automatic)
  top_comments   TEXT NOT NULL DEFAULT '[]',   -- JSON [{author, text, likes}]
  thumbnail      TEXT,
  first_seen     TEXT NOT NULL DEFAULT (datetime('now')),
  last_seen      TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX yt_videos_channel_idx ON yt_videos (channel_id);
CREATE INDEX yt_videos_seen_idx    ON yt_videos (last_seen);

-- polite defaults for YouTube
INSERT OR IGNORE INTO domain_policies (domain, rate_per_minute, max_concurrency, notes)
VALUES ('youtube.com', 4, 1, 'yt-dlp metadata, comments and captions only (no media download).');

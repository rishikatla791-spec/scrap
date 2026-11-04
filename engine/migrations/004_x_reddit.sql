-- =====================================================================
--  X (Twitter) and Reddit through Bright Data's licensed scrapers.
--  x.com / twitter.com / reddit.com are provider_only: never fetched directly.
-- =====================================================================

-- SQLite cannot change a CHECK constraint in place: rebuild scrape_jobs with the new job types.
CREATE TABLE scrape_jobs_v3 (
  id              INTEGER PRIMARY KEY AUTOINCREMENT,
  batch_id        TEXT REFERENCES crawl_batches(id) ON DELETE SET NULL,
  job_type        TEXT NOT NULL CHECK (job_type IN ('web_page', 'sitemap', 'crawl',
                    'linkedin_profile', 'linkedin_company', 'linkedin_jobs', 'linkedin_posts',
                    'youtube_video', 'youtube_search', 'youtube_channel',
                    'x_profile', 'x_posts', 'reddit_posts', 'reddit_comments')),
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
INSERT INTO scrape_jobs_v3 SELECT * FROM scrape_jobs;
DROP TABLE scrape_jobs;
ALTER TABLE scrape_jobs_v3 RENAME TO scrape_jobs;
CREATE UNIQUE INDEX scrape_jobs_active_uniq ON scrape_jobs (job_type, target)
  WHERE status IN ('queued', 'running', 'waiting_provider');
CREATE INDEX scrape_jobs_claim_idx  ON scrape_jobs (status, priority, next_run_at);
CREATE INDEX scrape_jobs_domain_idx ON scrape_jobs (domain, status);
CREATE INDEX scrape_jobs_upd_idx    ON scrape_jobs (updated_at);
CREATE INDEX scrape_jobs_batch_idx  ON scrape_jobs (batch_id);

CREATE TABLE x_profiles (
  id            INTEGER PRIMARY KEY AUTOINCREMENT,
  profile_url   TEXT NOT NULL UNIQUE,
  handle        TEXT,
  name          TEXT,
  bio           TEXT,
  followers     INTEGER,
  following     INTEGER,
  posts_count   INTEGER,
  is_verified   TEXT,
  location      TEXT,
  external_link TEXT,
  date_joined   TEXT,
  found_on      TEXT,                  -- e.g. the YouTube creator whose description links here
  raw           TEXT NOT NULL,
  provider      TEXT NOT NULL,
  first_seen    TEXT NOT NULL DEFAULT (datetime('now')),
  last_seen     TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE x_posts (
  id            INTEGER PRIMARY KEY AUTOINCREMENT,
  post_url      TEXT NOT NULL UNIQUE,
  post_id       TEXT,
  author_handle TEXT,
  author_name   TEXT,
  text          TEXT,
  posted_at     TEXT,
  likes         INTEGER,
  reposts       INTEGER,
  replies       INTEGER,
  views         INTEGER,
  hashtags      TEXT,
  is_repost     TEXT,
  raw           TEXT NOT NULL,
  provider      TEXT NOT NULL,
  first_seen    TEXT NOT NULL DEFAULT (datetime('now')),
  last_seen     TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX x_posts_author_idx ON x_posts (author_handle);

CREATE TABLE reddit_posts (
  id            INTEGER PRIMARY KEY AUTOINCREMENT,
  post_url      TEXT NOT NULL UNIQUE,
  post_id       TEXT,
  title         TEXT,
  body          TEXT,
  author        TEXT,
  subreddit     TEXT,
  subreddit_url TEXT,
  upvotes       INTEGER,
  num_comments  INTEGER,
  posted_at     TEXT,
  flair         TEXT,
  found_via     TEXT,                  -- the keyword or subreddit that found it
  raw           TEXT NOT NULL,
  provider      TEXT NOT NULL,
  first_seen    TEXT NOT NULL DEFAULT (datetime('now')),
  last_seen     TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX reddit_posts_sub_idx ON reddit_posts (subreddit);

CREATE TABLE reddit_comments (
  id            INTEGER PRIMARY KEY AUTOINCREMENT,
  comment_url   TEXT NOT NULL UNIQUE,
  comment_id    TEXT,
  post_url      TEXT,
  author        TEXT,
  body          TEXT,
  upvotes       INTEGER,
  num_replies   INTEGER,
  posted_at     TEXT,
  subreddit     TEXT,
  raw           TEXT NOT NULL,
  provider      TEXT NOT NULL,
  first_seen    TEXT NOT NULL DEFAULT (datetime('now')),
  last_seen     TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX reddit_comments_post_idx ON reddit_comments (post_url);

INSERT OR IGNORE INTO domain_policies (domain, access_mode, rate_per_minute, max_concurrency, notes) VALUES
  ('x.com', 'provider_only', 6000, 64, 'Through Bright Data licensed scrapers only (x_profile / x_posts jobs).'),
  ('twitter.com', 'provider_only', 6000, 64, 'Through Bright Data licensed scrapers only (x_profile / x_posts jobs).'),
  ('reddit.com', 'provider_only', 6000, 64, 'Through Bright Data licensed scrapers only (reddit_posts / reddit_comments jobs).');

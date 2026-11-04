-- =====================================================================
--  SCRAPE DATABASE (SQLite, WAL mode)  ·  clean, deduplicated, queryable
--  raw layer:      pages (+ pages_fts full-text index)
--  clean layer:    entities, li_*         (typed, upserted on natural keys)
--  control layer:  scrape_jobs, domain_policies, system_flags, provider_runs
--  brain layer:    incidents, brain_actions, brain_reviews
--  JSON columns hold JSON text (query with json_extract / ->> ).
--  Timestamps are UTC 'YYYY-MM-DD HH:MM:SS' (SQLite datetime('now') format).
-- =====================================================================

CREATE TABLE system_flags (
  key         TEXT PRIMARY KEY,
  value       TEXT NOT NULL,                  -- JSON
  description TEXT,
  updated_by  TEXT NOT NULL DEFAULT 'system',
  updated_at  TEXT NOT NULL DEFAULT (datetime('now'))
);

INSERT INTO system_flags (key, value, description) VALUES
  ('dispatch_enabled',   'true', 'Master switch for dispatching jobs'),
  ('claim_batch_size',   '300',  'Max jobs claimed per dispatch tick'),
  ('extract_batch_size', '20',   'Max pages sent to Claude per extraction tick'),
  ('extract_enabled',    'true', 'Turn AI extraction on/off'),
  ('brain_enabled',      'true', 'Let Claude diagnose and apply actions automatically');

CREATE TABLE domain_policies (
  domain          TEXT PRIMARY KEY,
  access_mode     TEXT NOT NULL DEFAULT 'direct' CHECK (access_mode IN ('direct', 'provider_only', 'blocked')),
  fetcher_tier    TEXT NOT NULL DEFAULT 'auto'   CHECK (fetcher_tier IN ('auto', 'http', 'stealth')),
  rate_per_minute INTEGER NOT NULL DEFAULT 30    CHECK (rate_per_minute BETWEEN 1 AND 6000),
  max_concurrency INTEGER NOT NULL DEFAULT 4     CHECK (max_concurrency BETWEEN 1 AND 64),
  timeout_ms      INTEGER NOT NULL DEFAULT 30000 CHECK (timeout_ms BETWEEN 2000 AND 180000),
  respect_robots  INTEGER NOT NULL DEFAULT 1,
  paused_until    TEXT,
  wait_selector   TEXT,
  headers         TEXT NOT NULL DEFAULT '{}',    -- JSON
  selectors       TEXT NOT NULL DEFAULT '{}',    -- JSON {"price": ".price::text", "imgs": "img::attr(src)[]"}
  notes           TEXT,
  updated_by      TEXT NOT NULL DEFAULT 'system',
  updated_at      TEXT NOT NULL DEFAULT (datetime('now'))
);

-- LinkedIn is never fetched directly; jobs for it go through a licensed data provider.
INSERT INTO domain_policies (domain, access_mode, rate_per_minute, max_concurrency, notes) VALUES
  ('linkedin.com', 'provider_only', 6000, 64,
   'Direct scraping violates LinkedIn ToS (see LinkedIn v. Proxycurl, 2025). Use linkedin_* job types.');

CREATE TABLE crawl_batches (
  id         TEXT PRIMARY KEY,                  -- uuid
  name       TEXT,
  source     TEXT NOT NULL DEFAULT 'api',
  meta       TEXT NOT NULL DEFAULT '{}',
  created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE scrape_jobs (
  id              INTEGER PRIMARY KEY AUTOINCREMENT,
  batch_id        TEXT REFERENCES crawl_batches(id) ON DELETE SET NULL,
  job_type        TEXT NOT NULL CHECK (job_type IN ('web_page', 'sitemap', 'crawl',
                    'linkedin_profile', 'linkedin_company', 'linkedin_jobs', 'linkedin_posts')),
  target          TEXT NOT NULL,               -- URL, or a keyword for linkedin_jobs discovery
  domain          TEXT,
  payload         TEXT NOT NULL DEFAULT '{}',  -- JSON
  priority        INTEGER NOT NULL DEFAULT 5 CHECK (priority BETWEEN 1 AND 9),  -- 1 = first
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
-- one active job per target; finished jobs can be re-enqueued later
CREATE UNIQUE INDEX scrape_jobs_active_uniq ON scrape_jobs (job_type, target)
  WHERE status IN ('queued', 'running', 'waiting_provider');
CREATE INDEX scrape_jobs_claim_idx  ON scrape_jobs (status, priority, next_run_at);
CREATE INDEX scrape_jobs_domain_idx ON scrape_jobs (domain, status);
CREATE INDEX scrape_jobs_upd_idx    ON scrape_jobs (updated_at);
CREATE INDEX scrape_jobs_batch_idx  ON scrape_jobs (batch_id);

CREATE TABLE provider_runs (
  id          INTEGER PRIMARY KEY AUTOINCREMENT,
  provider    TEXT NOT NULL CHECK (provider IN ('brightdata', 'apify')),
  job_type    TEXT NOT NULL,
  external_id TEXT NOT NULL,                   -- Bright Data snapshot_id / Apify run id
  dataset_ref TEXT,
  meta        TEXT NOT NULL DEFAULT '{}',
  status      TEXT NOT NULL DEFAULT 'running' CHECK (status IN ('running', 'done', 'failed')),
  job_ids     TEXT NOT NULL,                   -- JSON array
  records     INTEGER NOT NULL DEFAULT 0,
  error       TEXT,
  poll_count  INTEGER NOT NULL DEFAULT 0,
  started_at  TEXT NOT NULL DEFAULT (datetime('now')),
  finished_at TEXT
);
CREATE INDEX provider_runs_status_idx ON provider_runs (status);

-- ---------------------------------------------------------------------
-- Raw layer
-- ---------------------------------------------------------------------
CREATE TABLE pages (
  id             INTEGER PRIMARY KEY AUTOINCREMENT,
  url            TEXT NOT NULL UNIQUE,
  final_url      TEXT,
  domain         TEXT NOT NULL,
  job_id         INTEGER,
  status_code    INTEGER,
  fetcher        TEXT,
  title          TEXT,
  lang           TEXT,
  meta           TEXT NOT NULL DEFAULT '{}',   -- description, canonical, og:*, json-ld
  markdown       TEXT,
  html           TEXT,                         -- only kept when payload.store_html = true
  data           TEXT NOT NULL DEFAULT '{}',   -- CSS-selector extraction
  links_out      INTEGER NOT NULL DEFAULT 0,
  content_hash   TEXT,
  fetch_count    INTEGER NOT NULL DEFAULT 1,
  elapsed_ms     INTEGER,
  first_seen     TEXT NOT NULL DEFAULT (datetime('now')),
  fetched_at     TEXT NOT NULL DEFAULT (datetime('now')),
  changed_at     TEXT NOT NULL DEFAULT (datetime('now')),
  extract_spec   TEXT,                         -- JSON {entity_type, instructions, schema, key_fields}
  extract_status TEXT NOT NULL DEFAULT 'none' CHECK (extract_status IN ('none', 'pending', 'running', 'done', 'error')),
  extract_error  TEXT,
  extracted_at   TEXT
);
CREATE INDEX pages_domain_idx  ON pages (domain, fetched_at);
CREATE INDEX pages_extract_idx ON pages (extract_status, fetched_at);

-- Full-text search over everything scraped:  SELECT * FROM pages_fts WHERE pages_fts MATCH 'pricing NEAR api'
CREATE VIRTUAL TABLE pages_fts USING fts5(title, markdown, content='pages', content_rowid='id');
CREATE TRIGGER pages_ai AFTER INSERT ON pages BEGIN
  INSERT INTO pages_fts (rowid, title, markdown) VALUES (new.id, new.title, new.markdown);
END;
CREATE TRIGGER pages_ad AFTER DELETE ON pages BEGIN
  INSERT INTO pages_fts (pages_fts, rowid, title, markdown) VALUES ('delete', old.id, old.title, old.markdown);
END;
CREATE TRIGGER pages_au AFTER UPDATE OF title, markdown ON pages BEGIN
  INSERT INTO pages_fts (pages_fts, rowid, title, markdown) VALUES ('delete', old.id, old.title, old.markdown);
  INSERT INTO pages_fts (rowid, title, markdown) VALUES (new.id, new.title, new.markdown);
END;

-- ---------------------------------------------------------------------
-- Clean layer
-- ---------------------------------------------------------------------
CREATE TABLE entities (
  id           INTEGER PRIMARY KEY AUTOINCREMENT,
  entity_type  TEXT NOT NULL,
  natural_key  TEXT NOT NULL,
  data         TEXT NOT NULL,                  -- JSON
  source_url   TEXT,
  page_id      INTEGER REFERENCES pages(id) ON DELETE SET NULL,
  extracted_by TEXT,
  first_seen   TEXT NOT NULL DEFAULT (datetime('now')),
  last_seen    TEXT NOT NULL DEFAULT (datetime('now')),
  seen_count   INTEGER NOT NULL DEFAULT 1,
  UNIQUE (entity_type, natural_key)
);

CREATE TABLE li_profiles (
  id              INTEGER PRIMARY KEY AUTOINCREMENT,
  linkedin_url    TEXT NOT NULL UNIQUE,
  public_id       TEXT,
  full_name       TEXT,
  headline        TEXT,
  location        TEXT,
  country_code    TEXT,
  current_company TEXT,
  current_title   TEXT,
  about           TEXT,
  followers       INTEGER,
  connections     INTEGER,
  experience      TEXT NOT NULL DEFAULT '[]',
  education       TEXT NOT NULL DEFAULT '[]',
  skills          TEXT NOT NULL DEFAULT '[]',
  raw             TEXT NOT NULL,
  provider        TEXT NOT NULL,
  first_seen      TEXT NOT NULL DEFAULT (datetime('now')),
  last_seen       TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX li_profiles_company_idx ON li_profiles (current_company);

CREATE TABLE li_companies (
  id           INTEGER PRIMARY KEY AUTOINCREMENT,
  linkedin_url TEXT NOT NULL UNIQUE,
  name         TEXT,
  website      TEXT,
  industry     TEXT,
  company_size TEXT,
  employees    INTEGER,
  headquarters TEXT,
  founded      INTEGER,
  followers    INTEGER,
  description  TEXT,
  specialties  TEXT NOT NULL DEFAULT '[]',
  raw          TEXT NOT NULL,
  provider     TEXT NOT NULL,
  first_seen   TEXT NOT NULL DEFAULT (datetime('now')),
  last_seen    TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE li_jobs (
  id              INTEGER PRIMARY KEY AUTOINCREMENT,
  job_url         TEXT NOT NULL UNIQUE,
  external_job_id TEXT,
  title           TEXT,
  company_name    TEXT,
  company_url     TEXT,
  location        TEXT,
  employment_type TEXT,
  seniority       TEXT,
  salary          TEXT,
  applicants      INTEGER,
  posted_at       TEXT,
  description     TEXT,
  raw             TEXT NOT NULL,
  provider        TEXT NOT NULL,
  first_seen      TEXT NOT NULL DEFAULT (datetime('now')),
  last_seen       TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX li_jobs_company_idx ON li_jobs (company_name);

CREATE TABLE li_posts (
  id          INTEGER PRIMARY KEY AUTOINCREMENT,
  post_url    TEXT NOT NULL UNIQUE,
  author_name TEXT,
  author_url  TEXT,
  text        TEXT,
  posted_at   TEXT,
  likes       INTEGER,
  comments    INTEGER,
  reposts     INTEGER,
  raw         TEXT NOT NULL,
  provider    TEXT NOT NULL,
  first_seen  TEXT NOT NULL DEFAULT (datetime('now')),
  last_seen   TEXT NOT NULL DEFAULT (datetime('now'))
);

-- ---------------------------------------------------------------------
-- Brain layer (Claude)
-- ---------------------------------------------------------------------
CREATE TABLE incidents (
  id              INTEGER PRIMARY KEY AUTOINCREMENT,
  fingerprint     TEXT NOT NULL,
  source          TEXT NOT NULL CHECK (source IN ('n8n_error', 'job_failures', 'provider', 'supervisor')),
  workflow_name   TEXT,
  node_name       TEXT,
  execution_id    TEXT,
  execution_url   TEXT,
  domain          TEXT,
  error_class     TEXT,
  error_message   TEXT,
  context         TEXT NOT NULL DEFAULT '{}',
  occurrences     INTEGER NOT NULL DEFAULT 1,
  status          TEXT NOT NULL DEFAULT 'open'
                  CHECK (status IN ('open', 'diagnosing', 'resolved', 'escalated', 'ignored')),
  diagnosis       TEXT,
  actions_applied TEXT,
  created_at      TEXT NOT NULL DEFAULT (datetime('now')),
  last_seen_at    TEXT NOT NULL DEFAULT (datetime('now')),
  resolved_at     TEXT
);
CREATE INDEX incidents_fp_idx     ON incidents (fingerprint, last_seen_at);
CREATE INDEX incidents_status_idx ON incidents (status, created_at);

CREATE TABLE brain_actions (
  id          INTEGER PRIMARY KEY AUTOINCREMENT,
  incident_id INTEGER REFERENCES incidents(id) ON DELETE SET NULL,
  actor       TEXT NOT NULL,          -- 'claude:incident', 'claude:supervisor', 'claude-code', 'human'
  action      TEXT NOT NULL,          -- JSON
  ok          INTEGER NOT NULL,
  result      TEXT,
  applied_at  TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE brain_reviews (
  id         INTEGER PRIMARY KEY AUTOINCREMENT,
  health     TEXT NOT NULL,
  assessment TEXT,
  created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

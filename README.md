# Scrape platform: n8n + Scrapling engine + SQLite + Claude as the brain

```
 callers ──POST /webhook/scrape-jobs──▶ n8n (local: http://localhost:5678) ───────────────────┐
                                        │ 01 Ingest API   → engine /v1/enqueue (validate, dedupe)│
                                        │ 10 Dispatcher   → engine /v1/dispatch/* (claim + run)   │
                                        │ 20 AI Extract   → Claude structured outputs → entities  │
                                        │ 90 Claude Brain → diagnose every error, act, escalate   │
                                        │ 91 Supervisor   → Claude reviews the platform /30 min   │
                                        └───────────────────────┬────────────────────────────────┘
                                                                │ HTTP + X-Engine-Key (only path to the data)
                         ┌──────────────────────────────────────▼─────────────────────────────────┐
                         │ engine (FastAPI + Scrapling), http://localhost:8080                    │
                         │ http tier → stealth browser tier · robots.txt · per-domain rate/concurrency │
                         │ LinkedIn via Bright Data / Apify                                       │
                         │ SQLite (WAL): pages + FTS5 search · entities · li_* · jobs · incidents  │
                         └────────────────────────────────────────────────────────────────────────┘
   Claude Code (this repo + n8n-mcp + the n8n instance MCP) ◀── escalated incidents
```

The engine is the only thing that touches the database. n8n never holds a database credential: every workflow step that reads or writes data is an HTTP call to the engine, so the queue rules, dedupe and Claude's guard-rails exist in one place (`engine/app/store.py`).

## What the research shaped
- **Fetching: [Scrapling](https://github.com/D4Vinci/Scrapling)** (~75k★). TLS-impersonating HTTP first; a real stealth browser only for JavaScript pages or blocks.
- **AI extraction: [ScrapeGraphAI](https://github.com/ScrapeGraphAI/Scrapegraph-ai)'s idea, done natively.** Pages become clean markdown ([trafilatura](https://github.com/adbar/trafilatura)). Claude extracts records with **structured outputs** (a JSON schema per job), upserted on natural keys.
- **[Firecrawl](https://github.com/firecrawl/firecrawl) / [Crawl4AI](https://github.com/unclecode/crawl4ai) patterns:** crawl and sitemap jobs, LLM-ready markdown, per-domain politeness, change detection.
- **[Agent-Reach](https://github.com/Panniantong/agent-reach):** read-only design, and a platform adapter for the hard platform (LinkedIn).

## LinkedIn: why it goes through a provider
LinkedIn sued Proxycurl, the largest LinkedIn scraping API, over fake accounts and mass profile scraping, and Proxycurl shut down in July 2025. So `linkedin.com` is `provider_only`:
- the engine refuses to fetch it directly;
- `linkedin_profile | linkedin_company | linkedin_jobs | linkedin_posts` jobs go to **Bright Data's Web Scraper API** or an **Apify actor**;
- results land in `li_profiles`, `li_companies`, `li_jobs` and `li_posts`, deduped on the canonical URL.

Personal data is still subject to GDPR/CCPA/DPDP: only collect what you have a lawful basis for.

### Turn LinkedIn on
1. Create a Bright Data account and an API token: Bright Data → Account settings → API tokens.
2. Put it in `.env` as `BRIGHTDATA_API_TOKEN=...` and restart the engine:
   ```bash
   docker compose up -d
   ```
3. Send jobs:
   ```bash
   curl -X POST http://localhost:5678/webhook/scrape-jobs -H "X-Api-Key: $INGEST_API_KEY" -H "Content-Type: application/json" --data @examples/linkedin_jobs.json
   ```

The Dispatcher submits the jobs within 2 minutes and polls Bright Data until the data is ready. Results land in `li_*` and, within 10 more minutes, in the LinkedIn tabs of the Google Sheet.

| job_type | target | notes |
|---|---|---|
| `linkedin_profile` | `https://www.linkedin.com/in/<handle>` | any regional host / tracking params are fine |
| `linkedin_company` | `https://www.linkedin.com/company/<slug>` (or `/school/`, `/showcase/`) | |
| `linkedin_jobs` | a job URL `…/jobs/view/<id>`, **or** a keyword | keyword search needs `payload.input.location`; optional filters go in `payload.input` (`country`, `time_range`, `job_type`, `experience_level`, `remote`, `company`) |
| `linkedin_posts` | a post URL, or a profile/company URL with `payload.discover_by: "profile_url"` / `"company_url"` | |

- **Discovery is capped** at `LINKEDIN_DISCOVERY_LIMIT` records per input (default 100), or a job's own `payload.limit_per_input`, because providers bill per record.
- **Intake checks:** wrong URL kinds are rejected when you submit, and the response says why.
- **Unavailable records:** a profile the provider can't collect (private or removed) is marked dead with the provider's reason.
- **LinkedIn-only mode is on:** `web_dispatch_enabled=false`, so plain web jobs wait in the queue. Switch it back with:
  ```bash
  curl -X POST http://localhost:8081/v1/flags -H "X-Engine-Key: $ENGINE_API_KEY" -H "Content-Type: application/json" -d '{"key":"web_dispatch_enabled","value":true}'
  ```

## Setup (local n8n)
1. **`.env`:** copy `.env.example` to `.env` (already done here, with generated `ENGINE_API_KEY` / `INGEST_API_KEY`). Add:
   - `N8N_API_KEY`: n8n → Settings → n8n API → Create API key;
   - `ANTHROPIC_API_KEY`;
   - a provider token if you want LinkedIn data.
2. **Start the engine** (the database is created on first start, in the `scrape-data` volume):
   ```bash
   docker compose up -d --build
   ```
3. **Deploy the workflows** (creates 4 credentials + 5 workflows in your n8n, wires the brain as the error workflow, activates them):
   ```bash
   python scripts/deploy_n8n.py
   ```
4. **Claude Code ↔ n8n:** set `N8N_API_KEY` (and optionally `N8N_MCP_TOKEN`) as Windows user environment variables and restart Claude Code. The project `.mcp.json` loads **n8n-mcp** and your instance's own MCP endpoint (`http://localhost:5678/mcp-server/http`).

If your n8n runs in Docker instead of natively, set `ENGINE_URL=http://host.docker.internal:8080`. For n8n Cloud, use the `tunnel` compose profile and put its public URL in `ENGINE_URL`.

## YouTube (no key, no login)
Uses [yt-dlp](https://github.com/yt-dlp/yt-dlp), the same backend Agent-Reach uses for YouTube. It reads only public metadata, captions and comments, and never downloads media. Results land in `yt_videos` and the **YouTube Videos** tab of the sheet.

| job_type | target | payload |
|---|---|---|
| `youtube_search` | a keyword | `limit` (default 20, max 200), `sort: "date"` for newest first |
| `youtube_channel` | `https://www.youtube.com/@handle` (or `/channel/…`) | `limit` |
| `youtube_video` | a video URL (`watch?v=`, `youtu.be/`, `shorts/`) | `comments` (top N, default 0), `transcript` (default true), `langs` |

Search and channel jobs add one `youtube_video` job per video they find, so they flow through the normal queue.

- **Polite by default:** 4 videos/min, one at a time (`domain_policies` for `youtube.com`).
- **Bot checks back off, never bypass:** if YouTube asks to "confirm you're not a bot", the engine pauses `youtube.com` for 60 min and requeues the jobs without spending an attempt. It never uses browser cookies or proxies to get around the check.
- **Extra requests:** comments cost the most, so ask for them only when you need them.

## X (Twitter) and Reddit (via Bright Data, same token as LinkedIn)
Same licensed-provider flow as LinkedIn: the engine never fetches x.com or reddit.com itself. Results land in `x_profiles`, `x_posts`, `reddit_posts` and `reddit_comments`, and in their sheet tabs.

| job_type | target | notes |
|---|---|---|
| `x_profile` | `https://x.com/<handle>` (twitter.com works too) | `payload.found_on` is shown in the sheet |
| `x_posts` | a post URL, or a profile URL to get that profile's latest posts | `payload.limit_per_input` caps posts per profile |
| `reddit_posts` | a keyword (search), a subreddit URL (its posts), or a post URL | `payload.limit_per_input` caps posts |
| `reddit_comments` | a post URL | `payload.input`: `days_back`, `comment_limit`, `load_all_replies` |

To queue the X profiles YouTube creators link in their descriptions, plus their latest posts:
```bash
curl -X POST "http://localhost:8081/v1/social/from-youtube?posts_per_profile=10" -H "X-Engine-Key: $ENGINE_API_KEY"
```

Agent-Reach reaches X and Reddit only by copying your logged-in Chrome session, so it isn't used for them.

## Google Sheets
Your data is mirrored into the **Scrape Data** spreadsheet: https://docs.google.com/spreadsheets/d/1sN1yp3f2KsIPErq4mSD2PcKDAtWeSQuvfzUgvh9MCyc/edit

- **Tabs:** Pages, Entities, LinkedIn Profiles, LinkedIn Companies, LinkedIn Jobs, LinkedIn Posts.
- **`SCRAPE · 30 Sheets Export`** runs every 10 min. To sync now:
  ```bash
  curl -X POST http://localhost:5678/webhook/scrape-sheets-sync -H "X-Api-Key: $INGEST_API_KEY"
  ```
- **No duplicates:** rows are upserted on their key (`url`, `linkedin_url`, …), so re-scraped rows update in place.
- **Nothing skipped:** the engine's export cursor only advances after Google confirms the write, so a failed run re-sends the same rows next time.
- **Values are written RAW:** scraped text can never become a formula. Cells are capped at 45k characters (Google's limit is 50k).
- **New sheet:** `SCRAPE · 31 Sheets Setup` (`POST /webhook/scrape-sheets-setup`) creates it and stores its id in the engine. It uses the n8n credential named in `N8N_CRED_GOOGLE_ID`.
- **If Google sign-in expires** (OAuth apps in "Testing" mode expire every 7 days): open that credential in n8n and click **Sign in with Google**. Publishing the Google Cloud OAuth app to production stops the expiry.

## Claude without an API key (`CLAUDE_MODE=cli`, the default here)
The three Claude steps (brain, supervisor, extraction) call `scripts/claude_bridge.py` at `http://127.0.0.1:8787` instead of the Anthropic API. The bridge runs `claude -p` headless on your Claude subscription.
- **One-time:** sign the Claude Code CLI in. Run `claude auth login` in a terminal, or `claude` and then `/login`. Check with `claude auth status`.
- **Start the bridge** after each reboot (or add it to Task Scheduler at logon):
  ```bash
  powershell -ExecutionPolicy Bypass -File scripts/start_claude_bridge.ps1
  ```
- **Locked down:** the bridge runs with no tools, no MCP servers and no project settings, in an empty folder. Scraped text can only shape the JSON it returns.
- **Limits:** subscription usage limits apply. The brain and supervisor are light. Bulk extraction is not: keep `extract_enabled` off for big crawls, or set `CLAUDE_MODE=api` with an `ANTHROPIC_API_KEY` and re-run the deploy.
- **No Opus on your plan?** Set `CLAUDE_BRIDGE_MODEL=sonnet`.

## Use it
```bash
curl -X POST http://localhost:5678/webhook/scrape-jobs -H "X-Api-Key: $INGEST_API_KEY" -H "Content-Type: application/json" --data @examples/jobs.json
```
```bash
curl http://localhost:5678/webhook/scrape-stats -H "X-Api-Key: $INGEST_API_KEY"
```
Job payload options:
- `selectors`: Scrapling CSS; a `[]` suffix returns all matches.
- `extract`: `entity_type`, `instructions`, `schema`, `key_fields`.
- `store_html`.
- crawl: `max_depth`, `max_pages`, `include`, `exclude`, `same_domain`.
- sitemap: `limit`, `page_payload`.
- `fresh_hours`: skip URLs fetched recently.

## The database
One SQLite file (WAL mode).
- **Copy it out any time:**
  ```bash
  curl -H "X-Engine-Key: $ENGINE_API_KEY" http://localhost:8080/v1/backup -o scrape.db
  ```
  Then open the copy with DB Browser for SQLite, Datasette, or `sqlite3`.
- **Tables:**
  - `pages`: raw layer; one row per URL, latest version, with change detection.
  - `pages_fts`: full-text search, e.g. `SELECT rowid FROM pages_fts WHERE pages_fts MATCH 'pricing'`.
  - `entities`: Claude-extracted records, deduped on natural key. Query with `json_extract(data, '$.price')`.
  - `li_profiles`, `li_companies`, `li_jobs`, `li_posts`: clean LinkedIn tables.
  - control: `scrape_jobs`, `domain_policies`, `system_flags`, `provider_runs`.
  - brain: `incidents`, `brain_actions`, `brain_reviews`.

SQLite has one writer at a time. The engine serializes writes, which comfortably covers hundreds of pages per second on one machine. It also means one engine per database file. If you outgrow that (several machines), the next step is Postgres again.

## Claude as the brain (three layers)
| Layer | Where | What it can do |
|---|---|---|
| Incident handler | n8n `90`, the error workflow of every SCRAPE workflow | Each new problem (deduped per 30 min) → Claude reads the incident context → returns typed actions → the engine runs only whitelisted, clamped actions and logs each in `brain_actions` |
| Supervisor | n8n `91`, every 30 min | Reviews queue, throughput, worst domains, incidents, its own past actions, failed n8n executions; tunes; writes `brain_reviews` |
| Engineer | Claude Code in this folder (`CLAUDE.md`, `brain/escalations.ps1`) | Takes `escalated` incidents. Edits engine code, schema and workflows, and redeploys through n8n-mcp |

Brain actions: `set_domain_policy` (tier, rate ≤600/min, concurrency, timeout, wait_selector), `set_selectors`, `pause_domain`, `resume_domain`, `requeue_dead`, `skip_queued`, `set_flag`, `escalate`, `noop`.

It can't: unblock a domain, touch LinkedIn's policy, disable robots.txt, solve CAPTCHAs, or switch itself off. Kill switches are in `system_flags` (`dispatch_enabled`, `extract_enabled`, `brain_enabled`).

## Scale and cost notes
- **Throughput:** one engine handles `MAX_INFLIGHT` jobs at a time (default 400), bounded by per-domain politeness (default 30 req/min per domain, robots.txt honored).
- **Dispatching:** the n8n Dispatcher runs every 2 min. For continuous dispatching set `AUTOPILOT=true` (the engine runs the same claim loop itself every 20 s) and deactivate `10 Dispatcher`.
- **Claude cost:** extraction is the volume driver. It runs at `effort: low` on `claude-opus-5-5`; a job can set `extract.model` (e.g. a Haiku model) for bulk pages. Refusal fallbacks (`fallbacks: "default"`) are enabled on every call.

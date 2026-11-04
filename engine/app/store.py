"""Every read and state change on the scrape database.

Each public function takes the sqlite3 connection first and is called through
db.run(), which serializes access. n8n, the autopilot and Claude Code all go
through the engine API -> these functions, so there is exactly one set of rules.
"""
import hashlib
import json
import random
import re
import uuid
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit

from .db import tx

JOB_TYPES = ("web_page", "sitemap", "crawl", "linkedin_profile", "linkedin_company", "linkedin_jobs", "linkedin_posts",
             "youtube_video", "youtube_search", "youtube_channel", "x_profile", "x_posts", "reddit_posts", "reddit_comments")
WEB_TYPES = ("web_page", "sitemap", "crawl")
SOCIAL_TYPES = ("x_profile", "x_posts", "reddit_posts", "reddit_comments")
PROVIDER_TYPES = tuple(t for t in JOB_TYPES if t.startswith("linkedin_")) + SOCIAL_TYPES
YT_TYPES = ("youtube_video", "youtube_search", "youtube_channel")
ACTIVE = ("queued", "running", "waiting_provider")
JSON_COLS = {"payload", "meta", "headers", "selectors", "data", "extract_spec", "job_ids", "context", "diagnosis",
             "actions_applied", "action", "value", "health", "assessment", "experience", "education", "skills",
             "specialties", "raw", "tags", "top_comments"}
BOOL_COLS = {"respect_robots", "ok"}


# ------------------------------------------------------------------ helpers
def utcnow(delta_s: float = 0) -> str:
    return (datetime.now(timezone.utc) + timedelta(seconds=delta_s)).strftime("%Y-%m-%d %H:%M:%S")


def row(r) -> dict | None:
    if r is None:
        return None
    out = {}
    for k in r.keys():
        v = r[k]
        if k in JSON_COLS and isinstance(v, str):
            try:
                v = json.loads(v)
            except ValueError:
                pass
        elif k in BOOL_COLS and v is not None:
            v = bool(v)
        out[k] = v
    return out


def rows(cur) -> list[dict]:
    return [row(r) for r in cur.fetchall()]


def dumps(v) -> str | None:
    return None if v is None else json.dumps(v, ensure_ascii=False, default=str)


def url_domain(u: str | None) -> str | None:
    if not u or "://" not in u:
        return None
    host = (urlsplit(u).hostname or "").lower()
    return host.removeprefix("www.") or None


def flag(c, key: str, default=None):
    r = c.execute("SELECT value FROM system_flags WHERE key = ?", (key,)).fetchone()
    return json.loads(r[0]) if r else default


def policy_for(c, domain: str | None) -> dict | None:
    if not domain:
        return None
    return row(c.execute("SELECT * FROM domain_policies WHERE ? = domain OR ? LIKE '%.' || domain "
                         "ORDER BY length(domain) DESC LIMIT 1", (domain, domain)).fetchone())


def _in(values) -> str:
    return ",".join("?" * len(values))


# ------------------------------------------------------------------ queue
# which LinkedIn URLs each job type accepts (posts also accept a profile/company URL for "posts by author" discovery)
LI_PATHS = {
    "linkedin_profile": r"^/in/[^/]+",
    "linkedin_company": r"^/(company|school|showcase)/[^/]+",
    "linkedin_jobs": r"^/jobs/",
    "linkedin_posts": r"^/(posts/|feed/update/|pulse/|in/[^/]+|company/[^/]+)",
}


YT_URL = {
    "youtube_video": re.compile(r"^https?://(www\.|m\.)?(youtube\.com/(watch\?.*v=|shorts/|live/)|youtu\.be/)[\w-]{6,}", re.I),
    "youtube_channel": re.compile(r"^https?://(www\.|m\.)?youtube\.com/(@[\w.-]+|channel/[\w-]+|c/[\w.-]+|user/[\w.-]+)", re.I),
}


ENRICHED = {"linkedin_profile": ("li_profiles", "linkedin_url"), "linkedin_company": ("li_companies", "linkedin_url"),
            "x_profile": ("x_profiles", "profile_url")}

SOCIAL_URL = {  # reddit_posts also accepts a plain keyword (search)
    "x_profile": re.compile(r"^https?://(www\.|mobile\.)?(x|twitter)\.com/[A-Za-z0-9_]{1,15}/?(\?.*)?$", re.I),
    "x_posts": re.compile(r"^https?://(www\.|mobile\.)?(x|twitter)\.com/[A-Za-z0-9_]{1,15}(/status/\d+)?/?(\?.*)?$", re.I),
    "reddit_posts": re.compile(r"^https?://(www\.|old\.)?reddit\.com/r/[^/]+(/comments/[^/]+.*)?/?$", re.I),
    "reddit_comments": re.compile(r"^https?://(www\.|old\.)?reddit\.com/r/[^/]+/comments/[^/]+", re.I),
}


def enqueue(c, p: dict) -> dict:
    """{batch_name, batch_id, source, defaults, priority, fresh_hours, jobs:[{job_type,target,payload,priority,max_attempts,depth}]}"""
    jobs = p.get("jobs")
    if not isinstance(jobs, list) or not jobs:
        raise ValueError("jobs must be a non-empty array")
    if len(jobs) > 50000:
        raise ValueError("max 50000 jobs per call")
    fresh = int(p.get("fresh_hours", 24))
    defaults = p.get("defaults") or {}
    with tx(c):
        batch = p.get("batch_id")
        if not batch:
            batch = str(uuid.uuid4())
            c.execute("INSERT INTO crawl_batches (id, name, source, meta) VALUES (?, ?, ?, ?)",
                      (batch, p.get("batch_name"), p.get("source") or "api", dumps(p.get("meta") or {})))
        accepted, rejected = 0, {}
        for j in jobs:
            jt, target = j.get("job_type"), (j.get("target") or "").strip()
            is_kw = jt == "linkedin_jobs" and not target.lower().startswith("http")
            domain = "linkedin.com" if is_kw else url_domain(target)
            if jt in YT_TYPES:
                domain = "youtube.com"
            elif jt in SOCIAL_TYPES:
                domain = "reddit.com" if jt.startswith("reddit") else "x.com"
            pol = policy_for(c, url_domain(target)) or {}
            reason = None
            if jt not in JOB_TYPES:
                reason = "invalid_job_type"
            elif not target:
                reason = "missing_target"
            elif jt in WEB_TYPES and not re.match(r"^https?://", target, re.I):
                reason = "target_must_be_http_url"
            elif jt in ("linkedin_profile", "linkedin_company", "linkedin_posts") and \
                    not re.search(r"(^|\.)linkedin\.com$", url_domain(target) or ""):
                reason = "target_must_be_linkedin_url"
            elif jt in ("youtube_video", "youtube_channel") and not YT_URL[jt].search(target):
                reason = f"{jt}_url_not_recognized"
            elif jt == "youtube_search" and target.lower().startswith("http"):
                reason = "youtube_search_takes_a_keyword"
            elif jt in SOCIAL_URL and not (jt == "reddit_posts" and not target.lower().startswith("http")) \
                    and not SOCIAL_URL[jt].search(target):
                reason = f"{jt}_url_not_recognized"
            elif jt in LI_PATHS and not is_kw and not re.search(LI_PATHS[jt], urlsplit(target).path, re.I):
                reason = f"{jt}_url_not_recognized"
            elif is_kw and not ((j.get("payload") or {}).get("input") or {}).get("location"):
                reason = "linkedin_jobs_keyword_needs_payload.input.location"
            elif pol.get("access_mode") == "blocked":
                reason = "domain_blocked"
            elif jt in WEB_TYPES and pol.get("access_mode") == "provider_only":
                reason = "provider_only_domain"
            elif jt == "web_page" and fresh > 0 and c.execute(
                    "SELECT 1 FROM pages WHERE url = ? AND fetched_at > ?", (target, utcnow(-fresh * 3600))).fetchone():
                reason = "fresh_copy_exists"
            elif jt in ENRICHED and c.execute(
                    f"SELECT 1 FROM {ENRICHED[jt][0]} WHERE {ENRICHED[jt][1]} = ? AND provider <> 'youtube_description' "
                    f"AND last_seen > ?", (target.rstrip('/').lower(), utcnow(-max(fresh, 720) * 3600))).fetchone():
                reason = "already_collected_recently"
            elif jt == "youtube_video" and fresh > 0 and c.execute(
                    "SELECT 1 FROM yt_videos WHERE url = ? AND last_seen > ?", (target, utcnow(-fresh * 3600))).fetchone():
                reason = "fresh_copy_exists"
            if reason:
                rejected[reason] = rejected.get(reason, 0) + 1
                continue
            cur = c.execute(
                "INSERT OR IGNORE INTO scrape_jobs (batch_id, job_type, target, domain, payload, priority, max_attempts, depth) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (batch, jt, target, domain, dumps({**defaults, **(j.get("payload") or {})}),
                 min(max(int(j.get("priority") or p.get("priority") or 5), 1), 9),
                 min(max(int(j.get("max_attempts") or 4), 1), 10), min(max(int(j.get("depth") or 0), 0), 20)))
            accepted += cur.rowcount
    n_rej = sum(rejected.values())
    return {"batch_id": batch, "received": len(jobs), "accepted": accepted,
            "duplicates": len(jobs) - accepted - n_rej, "rejected": rejected}


def claim(c, limit: int, worker: str, types=None) -> list[dict]:
    """Lock a fair, policy-respecting slice of the queue.
    Reclaims jobs whose worker died, skips paused/blocked domains, and never hands out more
    jobs per domain than its rate_per_minute allows."""
    with tx(c):
        c.execute("UPDATE scrape_jobs SET status = 'queued', locked_at = NULL, locked_by = NULL, updated_at = datetime('now'), "
                  "last_error = substr(coalesce(last_error, '') || ' [lock expired]', 1, 2000) "
                  "WHERE status = 'running' AND locked_at < ?", (utcnow(-20 * 60),))
        if not flag(c, "dispatch_enabled", True) or limit <= 0:
            return []
        types = list(types or JOB_TYPES)
        if not flag(c, "web_dispatch_enabled", True):  # LinkedIn-only mode
            types = [t for t in types if t not in WEB_TYPES]
            if not types:
                return []
        cands = c.execute(f"SELECT id, domain FROM scrape_jobs WHERE status = 'queued' AND next_run_at <= datetime('now') "
                          f"AND job_type IN ({_in(types)}) ORDER BY priority, next_run_at, id LIMIT ?",
                          (*types, limit * 20)).fetchall()
        running = dict(c.execute("SELECT domain, count(*) FROM scrape_jobs WHERE status = 'running' GROUP BY domain").fetchall())
        now, pols, used, picked = utcnow(), {}, {}, []
        for r in cands:
            d = r["domain"]
            if d not in pols:
                pols[d] = policy_for(c, d) or {}
            pol = pols[d]
            if pol.get("access_mode") == "blocked" or (pol.get("paused_until") and pol["paused_until"] > now):
                continue
            if (pol.get("rate_per_minute") or 30) - running.get(d, 0) - used.get(d, 0) <= 0:
                continue
            used[d] = used.get(d, 0) + 1
            picked.append(r["id"])
            if len(picked) >= limit:
                break
        if not picked:
            return []
        return rows(c.execute(f"UPDATE scrape_jobs SET status = 'running', locked_at = datetime('now'), locked_by = ?, "
                              f"attempts = attempts + 1, updated_at = datetime('now') "
                              f"WHERE id IN ({_in(picked)}) AND status = 'queued' RETURNING *", (worker, *picked)))


def jobs_by_ids(c, ids: list[int], status: str, types) -> list[dict]:
    if not ids:
        return []
    types = list(types)
    return rows(c.execute(f"SELECT * FROM scrape_jobs WHERE id IN ({_in(ids)}) AND status = ? AND job_type IN ({_in(types)})",
                          (*ids, status, *types)))


def complete(c, job_id: int, page_id: int | None = None) -> None:
    c.execute("UPDATE scrape_jobs SET status = 'done', page_id = coalesce(?, page_id), locked_at = NULL, locked_by = NULL, "
              "last_error = NULL, error_class = NULL, finished_at = datetime('now'), updated_at = datetime('now') WHERE id = ?",
              (page_id, job_id))


def fail(c, job_id: int, error: str, error_class: str, retryable: bool = True) -> str | None:
    """Exponential backoff with jitter: 30s, 60s, 2m, 4m ... capped at 6h. Non-retryable -> dead."""
    with tx(c):
        r = c.execute("SELECT attempts, max_attempts FROM scrape_jobs WHERE id = ?", (job_id,)).fetchone()
        if not r:
            return None
        retry = retryable and r["attempts"] < r["max_attempts"]
        delay = min(6 * 3600, 30 * 2 ** max(r["attempts"] - 1, 0)) + random.randint(0, 15)
        status = "queued" if retry else "dead"
        c.execute("UPDATE scrape_jobs SET status = ?, next_run_at = ?, last_error = ?, error_class = ?, locked_at = NULL, "
                  "locked_by = NULL, updated_at = datetime('now'), finished_at = ? WHERE id = ?",
                  (status, utcnow(delay), (error or "")[:2000], error_class, None if retry else utcnow(), job_id))
        return status


def auto_pause(c, domain: str, minutes: int, reason: str) -> str:
    """Engine-side back-off (e.g. a bot check): pause the domain, keep the longer pause if one exists."""
    until = utcnow(minutes * 60)
    with tx(c):
        c.execute("INSERT OR IGNORE INTO domain_policies (domain, updated_by) VALUES (?, 'engine:auto')", (domain,))
        c.execute("UPDATE domain_policies SET paused_until = max(coalesce(paused_until, ''), ?), notes = ?, "
                  "updated_by = 'engine:auto', updated_at = datetime('now') WHERE domain = ?", (until, reason, domain))
        return c.execute("SELECT paused_until FROM domain_policies WHERE domain = ?", (domain,)).fetchone()[0]


def release_orphans(c) -> int:
    """On engine start nothing can still be running (the engine is the only worker): requeue those jobs now
    instead of waiting for the 20-minute lock expiry. The interrupted attempt is not counted."""
    return c.execute("UPDATE scrape_jobs SET status = 'queued', attempts = max(attempts - 1, 0), locked_at = NULL, "
                     "locked_by = NULL, updated_at = datetime('now') WHERE status = 'running'").rowcount


def requeue_paused(c, job_id: int, until: str) -> None:
    c.execute("UPDATE scrape_jobs SET status = 'queued', attempts = max(attempts - 1, 0), next_run_at = ?, "
              "locked_at = NULL, locked_by = NULL, updated_at = datetime('now') WHERE id = ?", (until, job_id))


def batch_count(c, batch_id: str) -> int:
    return c.execute("SELECT count(*) FROM scrape_jobs WHERE batch_id = ?", (batch_id,)).fetchone()[0]


# ------------------------------------------------------------------ pages
SAVE_PAGE = """
INSERT INTO pages (url, final_url, domain, job_id, status_code, fetcher, title, lang, meta, markdown, html,
                   data, links_out, content_hash, elapsed_ms, extract_spec, extract_status)
VALUES (:url, :final_url, :domain, :job_id, :status_code, :fetcher, :title, :lang, :meta, :markdown, :html,
        :data, :links_out, :content_hash, :elapsed_ms, :extract_spec,
        CASE WHEN :extract_spec IS NULL THEN 'none' ELSE 'pending' END)
ON CONFLICT (url) DO UPDATE SET
  final_url = excluded.final_url, job_id = excluded.job_id, status_code = excluded.status_code,
  fetcher = excluded.fetcher, title = excluded.title, lang = excluded.lang, meta = excluded.meta,
  markdown = excluded.markdown, html = excluded.html, data = excluded.data, links_out = excluded.links_out,
  elapsed_ms = excluded.elapsed_ms, fetch_count = pages.fetch_count + 1, fetched_at = datetime('now'),
  changed_at = CASE WHEN pages.content_hash IS NOT excluded.content_hash THEN datetime('now') ELSE pages.changed_at END,
  content_hash = excluded.content_hash,
  extract_spec = coalesce(excluded.extract_spec, pages.extract_spec),
  extract_status = CASE
      WHEN excluded.extract_spec IS NULL THEN pages.extract_status
      WHEN pages.extract_status = 'done' AND pages.content_hash = excluded.content_hash THEN 'done'
      ELSE 'pending' END
RETURNING id
"""


def save_page(c, page: dict) -> int:
    p = dict(page)
    for k in ("meta", "data", "extract_spec"):
        p[k] = dumps(p.get(k)) if p.get(k) is not None else (None if k == "extract_spec" else "{}")
    return c.execute(SAVE_PAGE, p).fetchone()[0]


def claim_extractions(c, limit: int | None = None) -> list[dict]:
    with tx(c):
        c.execute("UPDATE pages SET extract_status = 'pending' WHERE extract_status = 'running' AND extracted_at < ?",
                  (utcnow(-30 * 60),))
        if not flag(c, "extract_enabled", True):
            return []
        n = int(limit or flag(c, "extract_batch_size", 20))
        ids = [r[0] for r in c.execute("SELECT id FROM pages WHERE extract_status = 'pending' ORDER BY fetched_at LIMIT ?", (n,))]
        if not ids:
            return []
        out = rows(c.execute(f"UPDATE pages SET extract_status = 'running', extracted_at = datetime('now') WHERE id IN ({_in(ids)}) "
                             f"RETURNING id AS page_id, url, title, substr(markdown, 1, 120000) AS markdown, data, extract_spec",
                             ids))
        return out


def save_extraction(c, p: dict) -> dict:
    """p = {page_id, ok, error, entity_type, key_fields[], records[], source_url, model}"""
    page_id = p.get("page_id")
    with tx(c):
        if not p.get("ok"):
            c.execute("UPDATE pages SET extract_status = 'error', extract_error = ?, extracted_at = datetime('now') WHERE id = ?",
                      ((p.get("error") or "")[:2000], page_id))
            return {"page_id": page_id, "ok": False, "error": p.get("error")}
        keys, etype, n = p.get("key_fields") or [], p.get("entity_type") or "item", 0
        for r in p.get("records") or []:
            if not isinstance(r, dict):
                continue
            nk = "|".join(str(r.get(k) or "").strip().lower() for k in keys) if keys else ""
            if not nk.strip("|"):
                nk = hashlib.md5(json.dumps(r, sort_keys=True).encode()).hexdigest()  # no natural key: content hash
            c.execute("INSERT INTO entities (entity_type, natural_key, data, source_url, page_id, extracted_by) "
                      "VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT (entity_type, natural_key) DO UPDATE SET "
                      "data = json_patch(entities.data, excluded.data), source_url = excluded.source_url, "
                      "page_id = excluded.page_id, extracted_by = excluded.extracted_by, last_seen = datetime('now'), "
                      "seen_count = entities.seen_count + 1",
                      (etype, nk[:500], dumps(r), p.get("source_url"), page_id, p.get("model")))
            n += 1
        c.execute("UPDATE pages SET extract_status = 'done', extract_error = NULL, extracted_at = datetime('now') WHERE id = ?",
                  (page_id,))
    return {"page_id": page_id, "ok": True, "records": n}


# ------------------------------------------------------------------ providers
def insert_run(c, provider, job_type, external_id, dataset_ref, meta, job_ids) -> int:
    with tx(c):
        run_id = c.execute("INSERT INTO provider_runs (provider, job_type, external_id, dataset_ref, meta, job_ids) "
                           "VALUES (?, ?, ?, ?, ?, ?) RETURNING id",
                           (provider, job_type, external_id, dataset_ref, dumps(meta or {}), dumps(job_ids))).fetchone()[0]
        c.execute(f"UPDATE scrape_jobs SET status = 'waiting_provider', provider_run_id = ?, updated_at = datetime('now'), "
                  f"locked_at = NULL, locked_by = NULL WHERE id IN ({_in(job_ids)})", (run_id, *job_ids))
    return run_id


def running_runs(c, limit: int = 50) -> list[dict]:
    return rows(c.execute("SELECT * FROM provider_runs WHERE status = 'running' ORDER BY id LIMIT ?", (limit,)))


def has_running_runs(c) -> bool:
    return c.execute("SELECT 1 FROM provider_runs WHERE status = 'running' LIMIT 1").fetchone() is not None


def run_polled(c, run_id: int, error: str | None) -> None:
    c.execute("UPDATE provider_runs SET poll_count = poll_count + 1, error = ? WHERE id = ?", (error, run_id))


def run_failed(c, run: dict, error: str) -> None:
    with tx(c):
        c.execute("UPDATE provider_runs SET status = 'failed', error = ?, finished_at = datetime('now') WHERE id = ?",
                  (error, run["id"]))
        for jid in run["job_ids"]:
            fail(c, jid, error, "provider_failed", True)


def run_done(c, run: dict, stored: set[str], errors: dict[str, str], written: int, canon) -> None:
    with tx(c):
        jobs = rows(c.execute(f"SELECT id, target, payload FROM scrape_jobs WHERE id IN ({_in(run['job_ids'])}) "
                              f"AND status = 'waiting_provider'", run["job_ids"]))
        discovery = (run["job_type"] == "linkedin_jobs" or bool((run.get("meta") or {}).get("discover_by"))
                     or any(not j["target"].lower().startswith("http") for j in jobs))
        if run["job_type"] == "x_profile":  # remember which creator linked to this profile
            for j in jobs:
                if (j["payload"] or {}).get("found_on"):
                    c.execute("UPDATE x_profiles SET found_on = ? WHERE profile_url = ?", (j["payload"]["found_on"], canon(j["target"])))
        for j in jobs:
            key = canon(j["target"])
            if discovery or key in stored:
                complete(c, j["id"])
            elif key in errors:  # e.g. private / removed profile: keep the provider's reason
                fail(c, j["id"], errors[key], "provider_record_error", False)
            else:
                fail(c, j["id"], "provider returned no record for this URL", "not_found", False)
        c.execute("UPDATE provider_runs SET status = 'done', records = ?, finished_at = datetime('now') WHERE id = ?",
                  (written, run["id"]))


LI_JSON = {"experience", "education", "skills", "specialties"}


def li_upsert(c, table: str, key: str, items: list[tuple[dict, dict]], provider: str) -> set[str]:
    """items = [(normalized_row, raw_record)]; existing values are kept when the new one is NULL."""
    stored: set[str] = set()
    with tx(c):
        for r, raw in items:
            vals = {k: (dumps(v) if k in LI_JSON else v) for k, v in r.items()}
            vals.update(raw=dumps(raw), provider=provider)
            cols = list(vals)
            updates = ", ".join(f"{k} = coalesce(excluded.{k}, {table}.{k})" for k in r if k != key)
            c.execute(f"INSERT INTO {table} ({', '.join(cols)}) VALUES ({', '.join(':' + k for k in cols)}) "
                      f"ON CONFLICT ({key}) DO UPDATE SET {updates}, raw = excluded.raw, provider = excluded.provider, "
                      f"last_seen = datetime('now')", vals)
            stored.add(r[key])
    return stored


YT_JSON = {"tags", "top_comments"}


def yt_upsert(c, row: dict) -> int:
    """Upsert one video; values the new fetch didn't return keep their old content."""
    vals = {k: (dumps(v) if k in YT_JSON else v) for k, v in row.items()}
    cols = list(vals)
    updates = ", ".join(f"{k} = coalesce(excluded.{k}, yt_videos.{k})" for k in cols if k != "video_id")
    return c.execute(f"INSERT INTO yt_videos ({', '.join(cols)}) VALUES ({', '.join(':' + k for k in cols)}) "
                     f"ON CONFLICT (video_id) DO UPDATE SET {updates}, last_seen = datetime('now') RETURNING id",
                     vals).fetchone()[0]


SEED_PROVIDER = "youtube_description"


def li_seed(c, links: list[tuple[str, str, dict]]) -> int:
    """links = [("profile" | "company", canonical LinkedIn URL, raw)]: LinkedIn URLs a creator published in
    their own YouTube description. Insert-only; provider data for the same URL always wins."""
    n = 0
    with tx(c):
        for kind, url, raw in links:
            table = "li_profiles" if kind == "profile" else "li_companies"
            n += c.execute(f"INSERT OR IGNORE INTO {table} (linkedin_url, raw, provider) VALUES (?, ?, ?)",
                           (url, dumps(raw), SEED_PROVIDER)).rowcount
    return n


def yt_social_links(c) -> list[dict]:
    return rows(c.execute("SELECT url, channel, channel_url, twitter, reddit FROM yt_videos "
                          "WHERE twitter IS NOT NULL OR reddit IS NOT NULL"))


def yt_linkedin_links(c) -> list[dict]:
    return rows(c.execute("SELECT url, channel, channel_url, linkedin FROM yt_videos WHERE linkedin IS NOT NULL"))


# ------------------------------------------------------------------ health
def health(c) -> dict:
    h = c.execute("""
      SELECT datetime('now') AS at,
        (SELECT count(*) FROM scrape_jobs WHERE status = 'queued') AS queued,
        (SELECT count(*) FROM scrape_jobs WHERE status = 'queued' AND next_run_at <= datetime('now')) AS ready,
        (SELECT count(*) FROM scrape_jobs WHERE status = 'running') AS running,
        (SELECT count(*) FROM scrape_jobs WHERE status = 'waiting_provider') AS waiting_provider,
        (SELECT count(*) FROM scrape_jobs WHERE status = 'done' AND finished_at > datetime('now', '-1 hour')) AS done_1h,
        (SELECT count(*) FROM scrape_jobs WHERE status = 'dead' AND finished_at > datetime('now', '-1 hour')) AS dead_1h,
        (SELECT CAST(strftime('%s', 'now') - strftime('%s', min(next_run_at)) AS INTEGER)
           FROM scrape_jobs WHERE status = 'queued' AND next_run_at <= datetime('now')) AS oldest_ready_age_s,
        (SELECT count(*) FROM pages WHERE fetched_at > datetime('now', '-1 hour')) AS pages_1h,
        (SELECT count(*) FROM entities WHERE last_seen > datetime('now', '-1 hour')) AS entities_1h,
        (SELECT count(*) FROM pages WHERE extract_status = 'pending') AS extract_backlog,
        (SELECT count(*) FROM incidents WHERE status IN ('open', 'diagnosing', 'escalated')) AS open_incidents,
        (SELECT count(*) FROM provider_runs WHERE status = 'running') AS provider_runs_running""").fetchone()
    out = dict(h)
    out["error_classes_1h"] = dict(c.execute(
        "SELECT error_class, count(*) FROM scrape_jobs WHERE error_class IS NOT NULL AND updated_at > datetime('now', '-1 hour') "
        "GROUP BY 1 ORDER BY 2 DESC LIMIT 10").fetchall())
    out["flags"] = {k: json.loads(v) for k, v in c.execute("SELECT key, value FROM system_flags")}
    return out


def domain_health(c, min_problems: int = 0, limit: int = 50) -> list[dict]:
    out = []
    for r in c.execute("""
      SELECT j.domain,
             sum(j.status = 'done') AS done_1h, sum(j.status = 'dead') AS dead_1h,
             sum(j.status = 'queued' AND j.attempts > 0) AS retrying, sum(j.status = 'queued') AS queued,
             round(1.0 * sum(j.error_class IS NOT NULL) / max(count(*), 1), 3) AS error_rate,
             (SELECT e.error_class FROM scrape_jobs e WHERE e.domain = j.domain AND e.error_class IS NOT NULL
                AND e.updated_at > datetime('now', '-1 hour') GROUP BY 1 ORDER BY count(*) DESC LIMIT 1) AS top_error_class
      FROM scrape_jobs j WHERE j.updated_at > datetime('now', '-1 hour')
      GROUP BY j.domain HAVING sum(j.status = 'dead') + sum(j.status = 'queued' AND j.attempts > 0) >= ?
      ORDER BY error_rate DESC, dead_1h DESC LIMIT ?""", (min_problems, limit)):
        d = dict(r)
        pol = policy_for(c, d["domain"]) or {}
        pol.pop("headers", None)
        d["policy"] = pol
        out.append(d)
    return out


def totals(c) -> dict:
    return dict(c.execute("""SELECT (SELECT count(*) FROM pages) AS pages, (SELECT count(*) FROM entities) AS entities,
        (SELECT count(*) FROM li_profiles) AS li_profiles, (SELECT count(*) FROM li_companies) AS li_companies,
        (SELECT count(*) FROM li_jobs) AS li_jobs, (SELECT count(*) FROM li_posts) AS li_posts, (SELECT count(*) FROM yt_videos) AS yt_videos,
        (SELECT count(*) FROM scrape_jobs) AS jobs_total""").fetchone())


def recent_incidents(c, limit=20, only_open=False) -> list[dict]:
    where = "WHERE status IN ('open', 'diagnosing', 'escalated') OR created_at > datetime('now', '-2 hours')" if only_open else ""
    out = rows(c.execute(f"SELECT id, status, source, domain, error_class, occurrences, substr(error_message, 1, 300) AS error_message, "
                         f"diagnosis, created_at FROM incidents {where} ORDER BY id DESC LIMIT ?", (limit,)))
    for i in out:
        i["summary"] = (i.pop("diagnosis") or {}).get("summary") if isinstance(i.get("diagnosis"), dict) else None
    return out


def stats(c) -> dict:
    return {"health": health(c), "totals": totals(c), "domains": domain_health(c, 0, 20), "incidents": recent_incidents(c, 20)}


def snapshot(c) -> dict:
    last = row(c.execute("SELECT assessment FROM brain_reviews ORDER BY id DESC LIMIT 1").fetchone())
    if last and isinstance(last.get("assessment"), dict):
        last["assessment"].pop("usage", None)
    return {
        "pipeline": health(c), "totals": totals(c),
        "worst_domains": domain_health(c, 3, 15),
        "incidents": recent_incidents(c, 25, only_open=True),
        "recent_brain_actions": rows(c.execute("SELECT applied_at, actor, action, ok, result FROM brain_actions ORDER BY id DESC LIMIT 30")),
        "provider_runs": rows(c.execute("SELECT id, provider, job_type, status, records, poll_count, error, started_at FROM provider_runs "
                                        "WHERE status = 'running' OR finished_at > datetime('now', '-6 hours') ORDER BY id DESC LIMIT 15")),
        "last_review": last and last.get("assessment"),
    }


# ------------------------------------------------------------------ incidents + brain
def open_incident(c, p: dict) -> dict:
    """Dedupe repeated errors so Claude diagnoses each problem once (same fingerprint within 30 min)."""
    msg = re.sub(r"\d+", "#", p.get("error_message") or "")[:160]
    fp = hashlib.md5("|".join(str(p.get(k) or "") for k in
                              ("source", "workflow_name", "node_name", "domain", "error_class")).encode() + msg.encode()).hexdigest()
    brain_on = bool(flag(c, "brain_enabled", True))
    with tx(c):
        hit = c.execute("SELECT id FROM incidents WHERE fingerprint = ? AND status IN ('open', 'diagnosing', 'escalated') "
                        "AND last_seen_at > ? ORDER BY id DESC LIMIT 1", (fp, utcnow(-30 * 60))).fetchone()
        if hit:
            c.execute("UPDATE incidents SET occurrences = occurrences + 1, last_seen_at = datetime('now') WHERE id = ?", (hit[0],))
            return {"incident_id": hit[0], "is_new": False, "brain_enabled": brain_on}
        source = p.get("source") if p.get("source") in ("n8n_error", "job_failures", "provider", "supervisor") else "n8n_error"
        status = "escalated" if p.get("status") == "escalated" else ("diagnosing" if brain_on else "open")
        iid = c.execute("INSERT INTO incidents (fingerprint, source, workflow_name, node_name, execution_id, execution_url, domain, "
                        "error_class, error_message, context, status, diagnosis) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) RETURNING id",
                        (fp, source, p.get("workflow_name"), p.get("node_name"), p.get("execution_id"), p.get("execution_url"),
                         p.get("domain") or None, p.get("error_class"), (p.get("error_message") or "")[:4000],
                         dumps(p.get("context") or {}), status, dumps(p.get("diagnosis")))).fetchone()[0]
    return {"incident_id": iid, "is_new": True, "brain_enabled": brain_on}


def incident_context(c, incident_id: int) -> dict | None:
    """Everything Claude needs to reason about one incident, in one document."""
    i = row(c.execute("SELECT * FROM incidents WHERE id = ?", (incident_id,)).fetchone())
    if not i:
        return None
    i.pop("fingerprint", None)
    d = i.get("domain")
    pol = policy_for(c, d) if d else None
    if pol:
        pol.pop("headers", None)
    dom = [x for x in domain_health(c, 0, 1000) if x["domain"] == d] if d else []
    return {
        "incident": i,
        "domain_policy": pol,
        "domain_last_hour": ({k: v for k, v in dom[0].items() if k != "policy"} if dom else None),
        "recent_errors": rows(c.execute(
            "SELECT id, job_type, target, attempts, error_class, substr(last_error, 1, 400) AS last_error FROM scrape_jobs "
            "WHERE (? IS NULL OR domain = ?) AND last_error IS NOT NULL ORDER BY updated_at DESC LIMIT 12", (d, d))),
        "previous_actions_for_domain": rows(c.execute(
            "SELECT applied_at, actor, action, ok, result FROM brain_actions "
            "WHERE ? IS NOT NULL AND json_extract(action, '$.domain') = ? ORDER BY id DESC LIMIT 10", (d, d))),
        "similar_incidents_24h": [{"id": x["id"], "status": x["status"], "occurrences": x["occurrences"],
                                   "summary": (x["diagnosis"] or {}).get("summary") if isinstance(x["diagnosis"], dict) else None}
                                  for x in rows(c.execute(
                                      "SELECT id, status, occurrences, diagnosis FROM incidents WHERE id <> ? "
                                      "AND created_at > datetime('now', '-24 hours') AND (domain = ? OR node_name = ?) "
                                      "ORDER BY id DESC LIMIT 5", (incident_id, d, i.get("node_name"))))],
        "pipeline": health(c),
    }


BRAIN_FLAGS = {"dispatch_enabled", "claim_batch_size", "extract_batch_size", "extract_enabled"}


def _clamp(v, lo, hi):
    return None if v is None else min(max(int(v), lo), hi)


def _ensure_direct(c, d: str, actor: str) -> None:
    pol = policy_for(c, d)
    if pol and pol["access_mode"] != "direct":
        raise ValueError(f"domain {d} is not direct-access; policy is locked")
    c.execute("INSERT OR IGNORE INTO domain_policies (domain, updated_by) VALUES (?, ?)", (d, actor))


def _apply_one(c, incident_id, actor: str, a: dict) -> str:
    t = a.get("type")
    d = (a.get("domain") or "").strip().lower() or None
    reason = (a.get("reason") or "")[:500] or None
    if t == "set_domain_policy":
        if not d:
            raise ValueError("domain is required")
        if a.get("fetcher_tier") not in (None, "auto", "http", "stealth"):
            raise ValueError("fetcher_tier must be auto|http|stealth")
        _ensure_direct(c, d, actor)
        sets, vals = [], []
        for col, v in (("fetcher_tier", a.get("fetcher_tier")),
                       ("rate_per_minute", _clamp(a.get("rate_per_minute"), 1, 600)),
                       ("max_concurrency", _clamp(a.get("max_concurrency"), 1, 16)),
                       ("timeout_ms", _clamp(a.get("timeout_ms"), 5000, 120000))):
            if v is not None:
                sets.append(f"{col} = ?")
                vals.append(v)
        if "wait_selector" in a:
            sets.append("wait_selector = ?")
            vals.append(a.get("wait_selector") or None)
        c.execute(f"UPDATE domain_policies SET {', '.join(sets + ['notes = coalesce(?, notes)', 'updated_by = ?', 'updated_at = datetime(\"now\")'])} "
                  f"WHERE domain = ?", (*vals, reason, actor, d))
        return "applied"
    if t == "set_selectors":
        if not d or not isinstance(a.get("selectors"), dict):
            raise ValueError("domain and selectors{} are required")
        _ensure_direct(c, d, actor)
        c.execute("UPDATE domain_policies SET selectors = json_patch(selectors, ?), updated_by = ?, updated_at = datetime('now') "
                  "WHERE domain = ?", (dumps(a["selectors"]), actor, d))
        return "applied"
    if t == "pause_domain":
        if not d:
            raise ValueError("domain is required")
        c.execute("INSERT OR IGNORE INTO domain_policies (domain, updated_by) VALUES (?, ?)", (d, actor))
        mins = _clamp(a.get("minutes") or 30, 5, 1440)
        c.execute("UPDATE domain_policies SET paused_until = ?, notes = coalesce(?, notes), updated_by = ?, "
                  "updated_at = datetime('now') WHERE domain = ?", (utcnow(mins * 60), reason, actor, d))
        return f"paused {mins} min"
    if t == "resume_domain":
        n = c.execute("UPDATE domain_policies SET paused_until = NULL, updated_by = ?, updated_at = datetime('now') "
                      "WHERE domain = ?", (actor, d)).rowcount
        return f"resumed {n} policy row(s)"
    if t == "requeue_dead":
        hours = min(int(a.get("hours") or 24), 168)
        n = c.execute("""UPDATE scrape_jobs SET status = 'queued', attempts = 0, finished_at = NULL, updated_at = datetime('now'),
                           next_run_at = datetime('now', '+' || abs(random() % 300) || ' seconds')
                         WHERE id IN (SELECT max(dd.id) FROM scrape_jobs dd
                                      WHERE dd.status = 'dead' AND (? IS NULL OR dd.domain = ?) AND (? IS NULL OR dd.error_class = ?)
                                        AND dd.finished_at > ?
                                        AND NOT EXISTS (SELECT 1 FROM scrape_jobs x WHERE x.job_type = dd.job_type
                                                        AND x.target = dd.target AND x.status IN ('queued', 'running', 'waiting_provider'))
                                      GROUP BY dd.job_type, dd.target LIMIT ?)""",
                      (d, d, a.get("error_class"), a.get("error_class"), utcnow(-hours * 3600),
                       min(int(a.get("limit") or 1000), 5000))).rowcount
        return f"requeued {n} job(s)"
    if t == "skip_queued":
        if not d:
            raise ValueError("domain is required")
        n = c.execute("UPDATE scrape_jobs SET status = 'skipped', finished_at = datetime('now'), updated_at = datetime('now'), "
                      "last_error = ? WHERE status = 'queued' AND domain = ? AND (? IS NULL OR error_class = ?)",
                      (reason or "skipped by brain", d, a.get("error_class"), a.get("error_class"))).rowcount
        return f"skipped {n} job(s)"
    if t == "set_flag":
        key = a.get("key")
        if key not in BRAIN_FLAGS:
            raise ValueError(f"flag {key} is not brain-writable")
        raw = a.get("value")
        if key == "claim_batch_size":
            val = _clamp(raw, 1, 2000)
        elif key == "extract_batch_size":
            val = _clamp(raw, 1, 100)
        else:
            val = raw if isinstance(raw, bool) else str(raw).strip().lower() in ("true", "1", "yes", "on")
        c.execute("UPDATE system_flags SET value = ?, updated_by = ?, updated_at = datetime('now') WHERE key = ?",
                  (dumps(val), actor, key))
        return "applied"
    if t == "escalate":
        if incident_id:
            c.execute("UPDATE incidents SET status = 'escalated' WHERE id = ?", (incident_id,))
        return "escalated: " + (reason or "")[:300]
    if t == "noop":
        return "noop: " + (reason or "")[:300]
    raise ValueError(f"unknown action type {t or '<null>'}")


def apply_actions(c, incident_id: int | None, actor: str, actions: list[dict]) -> list[dict]:
    """The Claude action surface. Only whitelisted, clamped actions run; each is logged in brain_actions.
    Claude can never change access_mode, disable robots.txt, unblock a domain, raise a rate above 600/min,
    or turn the brain off."""
    out = []
    with tx(c):
        for a in actions or []:
            a = a if isinstance(a, dict) else {"type": str(a)}
            c.execute("SAVEPOINT act")
            try:
                res, ok = _apply_one(c, incident_id, actor, a), True
                c.execute("RELEASE act")
            except (ValueError, TypeError) as e:
                c.execute("ROLLBACK TO act")
                c.execute("RELEASE act")
                res, ok = str(e), False
            c.execute("INSERT INTO brain_actions (incident_id, actor, action, ok, result) VALUES (?, ?, ?, ?, ?)",
                      (incident_id, actor, dumps(a), int(ok), res))
            out.append({"type": a.get("type"), "domain": a.get("domain"), "ok": ok, "result": res})
    return out


def record_decision(c, incident_id: int, actor: str, diagnosis: dict, actions: list[dict]) -> dict:
    """Apply Claude's actions, store the diagnosis, close or escalate the incident."""
    with tx(c):
        applied = apply_actions(c, incident_id, actor, actions)
        cur = c.execute("SELECT status FROM incidents WHERE id = ?", (incident_id,)).fetchone()
        if not cur:
            raise LookupError("incident not found")
        escalate = cur[0] == "escalated" or bool(diagnosis.get("requires_human"))
        status = "escalated" if escalate else "resolved"
        c.execute("UPDATE incidents SET diagnosis = ?, actions_applied = ?, status = ?, resolved_at = ? WHERE id = ?",
                  (dumps(diagnosis), dumps(applied), status, None if escalate else utcnow(), incident_id))
    return {"incident_id": incident_id, "status": status, "summary": diagnosis.get("summary"), "applied": applied}


def record_review(c, diagnosis: dict, actions: list[dict]) -> dict:
    """Supervisor result: apply actions, save the review, open an escalation when a human is needed."""
    with tx(c):
        applied = apply_actions(c, None, "claude:supervisor", actions)
        review_id = c.execute("INSERT INTO brain_reviews (health, assessment) VALUES (?, ?) RETURNING id",
                              (dumps(health(c)), dumps({**diagnosis, "applied": applied}))).fetchone()[0]
        escalation = None
        if diagnosis.get("requires_human"):
            escalation = open_incident(c, {"source": "supervisor", "workflow_name": "SCRAPE · 91 Claude Brain — Supervisor",
                                           "error_class": "supervisor_escalation", "status": "escalated",
                                           "error_message": diagnosis.get("human_note") or diagnosis.get("summary"),
                                           "diagnosis": diagnosis})
    return {"review_id": review_id, "health_status": diagnosis.get("health_status"), "applied": applied, "escalation": escalation}


def list_incidents(c, status: str, limit: int) -> list[dict]:
    return rows(c.execute("SELECT id, source, workflow_name, node_name, execution_url, domain, error_class, error_message, "
                          "occurrences, status, diagnosis, actions_applied, created_at, last_seen_at FROM incidents "
                          "WHERE status = ? ORDER BY id DESC LIMIT ?", (status, min(limit, 100))))


HUMAN_FLAGS = BRAIN_FLAGS | {"web_dispatch_enabled", "brain_enabled", "provider_record_budget", "auto_enrich_creators"}


def budget_reserve(c, n: int) -> tuple[bool, int]:
    """Provider records are paid per record: reserve n before a run is sent. The budget defaults to 0,
    so nothing is ever billed unless an operator sets provider_record_budget (the brain cannot)."""
    with tx(c):
        left = int(flag(c, "provider_record_budget", 0) or 0)
        if n > left:
            return False, left
        set_flag(c, "provider_record_budget", left - n, "engine:budget")
        return True, left - n


def budget_refund(c, n: int) -> None:
    if n > 0:
        with tx(c):
            set_flag(c, "provider_record_budget", int(flag(c, "provider_record_budget", 0) or 0) + n, "engine:budget")


def set_flag(c, key: str, value, actor: str = "human") -> dict:
    """Operator switches (the brain can only touch BRAIN_FLAGS)."""
    if key not in HUMAN_FLAGS:
        raise ValueError(f"unknown flag {key}")
    with tx(c):
        c.execute("INSERT INTO system_flags (key, value, updated_by) VALUES (?, ?, ?) ON CONFLICT (key) DO UPDATE SET "
                  "value = excluded.value, updated_by = excluded.updated_by, updated_at = datetime('now')",
                  (key, dumps(value), actor))
    return {"key": key, "value": value}


def resolve_incident(c, incident_id: int, status: str, summary: str) -> dict | None:
    return row(c.execute("UPDATE incidents SET status = ?, resolved_at = CASE WHEN ? = 'escalated' THEN NULL ELSE datetime('now') END, "
                         "diagnosis = json_set(coalesce(diagnosis, '{}'), '$.resolution', ?) WHERE id = ? RETURNING id, status",
                         (status, status, summary[:4000], incident_id)).fetchone())


# ------------------------------------------------------------------ Google Sheets export
# table -> (tab, key column, change timestamp, [(column, header label)]). Rows are re-sent after any change
# (re-fetch / new sighting) and upserted on the key column's header, so the sheet mirrors the database.
# Keep each tab at <= 26 columns: n8n's Google Sheets upsert reads A:Z only.
EXPORTS = {
    "yt_creators": ("YouTube Creators", "channel_url", "last_seen", [
        ("channel", "Creator"), ("subscribers", "Subscribers"), ("videos_found", "Videos found"),
        ("total_views", "Total views"), ("languages", "Language"), ("linkedin", "LinkedIn"), ("twitter", "X / Twitter"),
        ("instagram", "Instagram"), ("github", "GitHub"), ("reddit", "Reddit"), ("top_video_title", "Top video"),
        ("top_video_url", "Top video URL"), ("channel_url", "Channel URL"), ("found_via", "Found by search"),
        ("first_seen", "First seen"), ("last_seen", "Last seen")]),
    "yt_videos": ("YouTube Videos", "url", "last_seen", [
        ("title", "Title"), ("channel", "Creator"), ("views", "Views"), ("likes", "Likes"),
        ("subscribers", "Subscribers"), ("upload_date", "Uploaded"), ("duration", "Length"), ("url", "Video URL"),
        ("linkedin", "LinkedIn"), ("twitter", "X / Twitter"), ("instagram", "Instagram"), ("github", "GitHub"),
        ("reddit", "Reddit"), ("found_via", "Found by search"), ("language", "Language"), ("comment_count", "Comments"),
        ("categories", "Category"), ("tags", "Tags"), ("description", "Description"), ("transcript", "Transcript"),
        ("top_comments", "Top comments"), ("channel_url", "Channel URL"), ("first_seen", "First seen"),
        ("last_seen", "Last seen")]),
    "li_profiles": ("LinkedIn Profiles", "linkedin_url", "last_seen", [
        ("full_name", "Name"), ("headline", "Headline"), ("current_company", "Company"), ("current_title", "Title"),
        ("location", "Location"), ("country_code", "Country"), ("followers", "Followers"),
        ("connections", "Connections"), ("linkedin_url", "LinkedIn URL"), ("found_on", "Found on"),
        ("provider", "Source"), ("skills", "Skills"), ("about", "About"), ("first_seen", "First seen"),
        ("last_seen", "Last seen")]),
    "li_companies": ("LinkedIn Companies", "linkedin_url", "last_seen", [
        ("name", "Company"), ("industry", "Industry"), ("company_size", "Size"), ("employees", "Employees"),
        ("followers", "Followers"), ("headquarters", "HQ"), ("founded", "Founded"), ("website", "Website"),
        ("linkedin_url", "LinkedIn URL"), ("found_on", "Found on"), ("provider", "Source"),
        ("specialties", "Specialties"), ("description", "Description"), ("first_seen", "First seen"),
        ("last_seen", "Last seen")]),
    "li_jobs": ("LinkedIn Jobs", "job_url", "last_seen", [
        ("title", "Title"), ("company_name", "Company"), ("location", "Location"), ("employment_type", "Type"),
        ("seniority", "Seniority"), ("salary", "Salary"), ("applicants", "Applicants"), ("posted_at", "Posted"),
        ("job_url", "Job URL"), ("description", "Description"), ("first_seen", "First seen"),
        ("last_seen", "Last seen")]),
    "li_posts": ("LinkedIn Posts", "post_url", "last_seen", [
        ("author_name", "Author"), ("text", "Text"), ("likes", "Likes"), ("comments", "Comments"),
        ("reposts", "Reposts"), ("posted_at", "Posted"), ("post_url", "Post URL"), ("author_url", "Author URL"),
        ("first_seen", "First seen"), ("last_seen", "Last seen")]),
    "x_profiles": ("X Profiles", "profile_url", "last_seen", [
        ("name", "Name"), ("handle", "Handle"), ("followers", "Followers"), ("following", "Following"),
        ("posts_count", "Posts"), ("is_verified", "Verified"), ("location", "Location"), ("bio", "Bio"),
        ("external_link", "Website"), ("date_joined", "Joined"), ("profile_url", "Profile URL"),
        ("found_on", "Found on"), ("first_seen", "First seen"), ("last_seen", "Last seen")]),
    "x_posts": ("X Posts", "post_url", "last_seen", [
        ("author_name", "Author"), ("text", "Text"), ("likes", "Likes"), ("reposts", "Reposts"),
        ("replies", "Replies"), ("views", "Views"), ("posted_at", "Posted"), ("hashtags", "Hashtags"),
        ("author_handle", "Handle"), ("post_url", "Post URL"), ("first_seen", "First seen"), ("last_seen", "Last seen")]),
    "reddit_posts": ("Reddit Posts", "post_url", "last_seen", [
        ("title", "Title"), ("subreddit", "Subreddit"), ("upvotes", "Upvotes"), ("num_comments", "Comments"),
        ("author", "Author"), ("posted_at", "Posted"), ("body", "Text"), ("flair", "Flair"),
        ("found_via", "Found by search"), ("post_url", "Post URL"), ("first_seen", "First seen"),
        ("last_seen", "Last seen")]),
    "reddit_comments": ("Reddit Comments", "comment_url", "last_seen", [
        ("author", "Author"), ("body", "Comment"), ("upvotes", "Upvotes"), ("num_replies", "Replies"),
        ("posted_at", "Posted"), ("subreddit", "Subreddit"), ("post_url", "Post URL"),
        ("comment_url", "Comment URL"), ("first_seen", "First seen"), ("last_seen", "Last seen")]),
    "pages": ("Pages", "url", "fetched_at", [
        ("title", "Title"), ("domain", "Domain"), ("description", "Description"), ("url", "URL"),
        ("status_code", "HTTP"), ("fetcher", "Fetcher"), ("links_out", "Links"), ("data", "Extracted data"),
        ("extract_status", "AI extraction"), ("first_seen", "First seen"), ("fetched_at", "Fetched"),
        ("changed_at", "Changed")]),
    "entities": ("Entities", "key", "last_seen", [
        ("natural_key", "Name"), ("entity_type", "Type"), ("data", "Data"), ("source_url", "Source URL"),
        ("seen_count", "Seen"), ("key", "Key"), ("first_seen", "First seen"), ("last_seen", "Last seen")]),
}
CELL_MAX = 45000  # Google Sheets caps a cell at 50,000 characters


def export_key_label(table: str) -> str:
    _, key, _, cols = EXPORTS[table]
    return dict(cols)[key]


def _cell(v):
    if v is None:
        return ""
    if isinstance(v, (dict, list)):
        v = json.dumps(v, ensure_ascii=False)
    if isinstance(v, str) and len(v) > CELL_MAX:
        v = v[:CELL_MAX] + " …[truncated]"
    return v


def _pretty(col: str, v):
    """Human-friendly cell values for the sheet (the database keeps the raw form)."""
    if v in (None, "", [], {}):
        return ""
    if col == "found_via":
        parts = [p.strip().split(": ", 1)[-1] for p in str(v).split(",") if p.strip()]
        return " · ".join(dict.fromkeys(parts))
    if col in ("languages",):
        return ", ".join(dict.fromkeys(p.strip() for p in str(v).split(",") if p.strip()))
    if col in ("tags", "skills", "specialties") and isinstance(v, list):
        return ", ".join(str(x.get("name", x) if isinstance(x, dict) else x) for x in v)
    if col == "top_comments" and isinstance(v, list):
        return "  |  ".join(f"{c.get('author')}: {c.get('text')} ({c.get('likes') or 0} likes)" for c in v)
    if col in ("linkedin", "twitter", "instagram", "github", "reddit"):
        return " · ".join(dict.fromkeys(p.strip() for p in str(v).split(",") if p.strip()))
    if col == "provider":
        return {"youtube_description": "Creator's YouTube description"}.get(v, v)
    if isinstance(v, str) and ("\n" in v or "\r" in v):
        return " ".join(v.split())  # one line per row keeps the sheet tidy; the database keeps the original
    return v


def _duration(seconds) -> str:
    if not seconds:
        return ""
    s = int(seconds)
    return f"{s // 3600}:{s % 3600 // 60:02d}:{s % 60:02d}" if s >= 3600 else f"{s // 60}:{s % 60:02d}"


# ---- sheet design: one look for every tab -------------------------------------------------------
PALETTE = {  # tab / header colour, light band colour
    "YouTube": ((0.80, 0.11, 0.11), (1.00, 0.96, 0.96)),
    "LinkedIn": ((0.04, 0.40, 0.76), (0.94, 0.97, 1.00)),
    "X": ((0.08, 0.08, 0.08), (0.96, 0.96, 0.96)),
    "Reddit": ((1.00, 0.27, 0.00), (1.00, 0.96, 0.93)),
    "other": ((0.20, 0.25, 0.33), (0.97, 0.98, 0.99)),
}
NUMERIC = {"Subscribers", "Videos found", "Total views", "Views", "Likes", "Comments", "Followers", "Connections",
           "Employees", "Applicants", "Reposts", "Links", "Seen", "Following", "Posts", "Replies", "Upvotes"}
LONG_TEXT = {"Description", "Transcript", "Top comments", "About", "Text", "Data", "Extracted data", "Tags", "Skills",
             "Bio", "Comment", "Hashtags",
             "Specialties", "Found by search"}
TITLES = {"Title", "Top video", "Headline", "Name", "Company"}
LINKS = {"LinkedIn", "X / Twitter", "Instagram", "GitHub", "Reddit", "Website"}


def _rgb(t):
    return {"red": t[0], "green": t[1], "blue": t[2]}


def _width(label: str) -> int:
    if label in LONG_TEXT:
        return 320
    if label in TITLES:
        return 300
    if label == "Creator":
        return 210
    if "URL" in label or label in LINKS:
        return 230
    if label in NUMERIC:
        return 115
    if label in ("First seen", "Last seen", "Fetched", "Changed", "Posted", "Uploaded"):
        return 150
    return 130


def _tab_requests(sheet_id: int, index: int, tab: str, labels: list[str]) -> list[dict]:
    group = tab.split()[0] if tab.split()[0] in PALETTE else "other"
    head, band = PALETTE[group]
    n = len(labels)
    cols = {"sheetId": sheet_id, "startColumnIndex": 0, "endColumnIndex": n}
    req = [
        {"addSheet": {"properties": {"sheetId": sheet_id, "title": tab, "index": index, "tabColor": _rgb(head),
                                     "gridProperties": {"rowCount": 1000, "columnCount": max(n, 1),
                                                        "frozenRowCount": 1, "frozenColumnCount": 1}}}},
        {"updateCells": {"start": {"sheetId": sheet_id, "rowIndex": 0, "columnIndex": 0}, "fields": "userEnteredValue",
                         "rows": [{"values": [{"userEnteredValue": {"stringValue": l}} for l in labels]}]}},
        {"repeatCell": {"range": {**cols, "startRowIndex": 0, "endRowIndex": 1}, "fields": "userEnteredFormat",
                        "cell": {"userEnteredFormat": {
                            "backgroundColor": _rgb(head), "horizontalAlignment": "LEFT", "verticalAlignment": "MIDDLE",
                            "wrapStrategy": "WRAP", "padding": {"left": 6, "right": 6},
                            "textFormat": {"bold": True, "fontSize": 10, "foregroundColor": _rgb((1, 1, 1))}}}}},
        {"repeatCell": {"range": {**cols, "startRowIndex": 1}, "fields": "userEnteredFormat(wrapStrategy,verticalAlignment,textFormat,padding)",
                        "cell": {"userEnteredFormat": {"wrapStrategy": "CLIP", "verticalAlignment": "MIDDLE",
                                                       "padding": {"left": 6, "right": 6}, "textFormat": {"fontSize": 10}}}}},
        {"updateDimensionProperties": {"range": {"sheetId": sheet_id, "dimension": "ROWS", "startIndex": 0, "endIndex": 1},
                                       "properties": {"pixelSize": 38}, "fields": "pixelSize"}},
        {"updateDimensionProperties": {"range": {"sheetId": sheet_id, "dimension": "ROWS", "startIndex": 1, "endIndex": 1000},
                                       "properties": {"pixelSize": 26}, "fields": "pixelSize"}},
        {"addBanding": {"bandedRange": {"range": {**cols, "startRowIndex": 0}, "rowProperties": {
            "headerColor": _rgb(head), "firstBandColor": _rgb((1, 1, 1)), "secondBandColor": _rgb(band)}}}},
        {"setBasicFilter": {"filter": {"range": {**cols, "startRowIndex": 0}}}},
    ]
    for i, label in enumerate(labels):
        req.append({"updateDimensionProperties": {
            "range": {"sheetId": sheet_id, "dimension": "COLUMNS", "startIndex": i, "endIndex": i + 1},
            "properties": {"pixelSize": _width(label)}, "fields": "pixelSize"}})
        if label in NUMERIC:
            req.append({"repeatCell": {
                "range": {"sheetId": sheet_id, "startRowIndex": 1, "startColumnIndex": i, "endColumnIndex": i + 1},
                "fields": "userEnteredFormat(numberFormat,horizontalAlignment)",
                "cell": {"userEnteredFormat": {"numberFormat": {"type": "NUMBER", "pattern": "#,##0"},
                                               "horizontalAlignment": "RIGHT"}}}})
    return req


def export_sheet_plan(c, tabs: list[dict], rebuild: bool) -> dict:
    """One Sheets batchUpdate that adds missing tabs (rebuild=False) or replaces every tab (rebuild=True)
    with the designed layout: coloured headers, frozen header + first column, banding, filters, widths,
    number formats. Rebuilt / new tabs get their export cursor reset so all rows are written again."""
    existing = {t["title"]: t["sheetId"] for t in tabs or []}
    used = set(existing.values())
    base = 7100 if any(7000 <= i < 7100 for i in used) else 7000   # alternate id ranges between rebuilds
    targets = [(table, spec) for table, spec in EXPORTS.items() if rebuild or spec[0] not in existing]
    requests = []
    if rebuild:  # rename first, delete last: a spreadsheet must always keep at least one tab
        for n, (title, sid) in enumerate(existing.items()):
            requests.append({"updateSheetProperties": {"properties": {"sheetId": sid, "title": f"old-{n}-{sid}"},
                                                       "fields": "title"}})
    for i, (table, (tab, _, _, cols)) in enumerate(targets):
        requests += _tab_requests(base + i, i if rebuild else len(existing) + i, tab, [l for _, l in cols])
    if rebuild:
        requests += [{"deleteSheet": {"sheetId": sid}} for sid in existing.values()]
    with tx(c):
        for table, _ in targets:
            c.execute("DELETE FROM system_flags WHERE key = ?", (f"export_cursor_{table}",))
    return {"changed_tabs": [spec[0] for _, spec in targets], "batch_body": {"requests": requests}}


def export_layout(c) -> dict:
    cfg = flag(c, "sheets_document", None) or {}
    return {"document_id": cfg.get("id") or "", "url": cfg.get("url") or "",
            "create_body": {"properties": {"title": "Scrape Data"}}}


def export_config(c, document_id: str, url: str | None) -> dict:
    val = {"id": document_id, "url": url or f"https://docs.google.com/spreadsheets/d/{document_id}/edit"}
    with tx(c):
        c.execute("INSERT INTO system_flags (key, value, description) VALUES ('sheets_document', ?, "
                  "'Google Sheet the export workflow writes to') ON CONFLICT (key) DO UPDATE SET value = excluded.value, "
                  "updated_at = datetime('now')", (dumps(val),))
        for t in EXPORTS:  # a new spreadsheet starts empty: export everything again
            c.execute("DELETE FROM system_flags WHERE key = ?", (f"export_cursor_{t}",))
    return val


def export_batch(c, limit: int = 300) -> dict:
    """Rows changed since the last acknowledged export, per table."""
    out = {}
    for table, (tab, key, ts, cols) in EXPORTS.items():
        cur = flag(c, f"export_cursor_{table}", None) or {"ts": "", "id": 0}
        found = rows(c.execute(f"SELECT * FROM {table} WHERE {ts} > ? OR ({ts} = ? AND id > ?) ORDER BY {ts}, id LIMIT ?",
                               (cur["ts"], cur["ts"], cur["id"], limit)))
        sheet_rows = []
        for r in found:
            if table == "pages":
                r["description"] = (r.get("meta") or {}).get("description") if isinstance(r.get("meta"), dict) else None
            if table == "entities":
                r["key"] = f"{r['entity_type']}|{r['natural_key']}"
            if table in ("li_profiles", "li_companies") and isinstance(r.get("raw"), dict) and r.get("provider") == SEED_PROVIDER:
                r["found_on"] = f"YouTube: {r['raw'].get('channel')} ({r['raw'].get('channel_url')})"
            if table == "yt_videos":
                r["duration"] = _duration(r.get("duration_s"))
            sheet_rows.append({label: _cell(_pretty(col, r.get(col))) for col, label in cols})
        last = {"ts": found[-1][ts], "id": found[-1]["id"]} if found else cur
        out[table] = {"sheet": tab, "key": dict(cols)[key], "count": len(sheet_rows), "rows": sheet_rows, "cursor": last}
    cfg = flag(c, "sheets_document", None) or {}
    return {"document_id": cfg.get("id") or "", "tables": out}


def export_ack(c, table: str, cursor: dict) -> dict:
    if table not in EXPORTS or not isinstance(cursor, dict) or "ts" not in cursor:
        raise ValueError("unknown table or bad cursor")
    with tx(c):
        c.execute("INSERT INTO system_flags (key, value) VALUES (?, ?) ON CONFLICT (key) DO UPDATE SET "
                  "value = excluded.value, updated_at = datetime('now')", (f"export_cursor_{table}", dumps(cursor)))
    return {"table": table, "cursor": cursor}

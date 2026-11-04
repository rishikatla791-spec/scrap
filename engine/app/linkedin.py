"""LinkedIn, X and Reddit data through licensed providers (Bright Data Web Scraper API; Apify for LinkedIn).

The engine never logs in to these platforms and never fetches them itself.
submit(): claimed linkedin_* / x_* / reddit_* jobs -> provider runs (status waiting_provider)
poll():   running provider runs -> download -> normalize -> upsert li_* -> complete jobs
Both are restart-safe: all state lives in provider_runs / scrape_jobs.
"""
import logging
from collections import defaultdict
from datetime import datetime, timezone
from urllib.parse import urlsplit

import httpx

from . import db, social, store
from .config import settings

log = logging.getLogger("engine.linkedin")



# ------------------------------------------------------------------ helpers
def canon_li(url: str | None) -> str | None:
    """https://in.linkedin.com/in/Jane-Doe/?trk=x -> https://www.linkedin.com/in/jane-doe"""
    if not url or "linkedin.com" not in url:
        return None
    p = urlsplit(url if "://" in url else f"https://{url}")
    path = p.path.rstrip("/").lower()
    return f"https://www.linkedin.com{path}" if path else None


def pick(rec: dict, *keys, default=None):
    for k in keys:
        cur = rec
        for part in k.split("."):
            cur = cur.get(part) if isinstance(cur, dict) else None
            if cur is None:
                break
        if cur not in (None, "", [], {}):
            return cur
    return default


def to_int(v):
    if v is None:
        return None
    if isinstance(v, (int, float)):
        return int(v)
    digits = "".join(ch for ch in str(v) if ch.isdigit())
    return int(digits) if digits else None


def to_ts(v):
    if not v:
        return None
    if isinstance(v, (int, float)):
        return datetime.fromtimestamp(v / 1000 if v > 1e11 else v, tz=timezone.utc)
    try:
        return datetime.fromisoformat(str(v).replace("Z", "+00:00"))
    except ValueError:
        return None


def as_list(v):
    if v is None:
        return []
    if isinstance(v, list):
        return v
    if isinstance(v, str):
        return [s.strip() for s in v.split(",") if s.strip()]
    return [v]


# ------------------------------------------------------------------ normalizers
def norm_profile(r: dict) -> dict | None:
    url = canon_li(pick(r, "url", "input_url", "linkedinUrl", "profileUrl", "input.url"))
    if not url:
        return None
    exp = as_list(pick(r, "experience", "experiences", "positions"))
    first_exp = exp[0] if exp and isinstance(exp[0], dict) else {}
    return {
        "linkedin_url": url,
        "public_id": pick(r, "linkedin_id", "id", "publicIdentifier"),
        "full_name": pick(r, "name", "fullName", "full_name"),
        "headline": pick(r, "position", "headline", "occupation"),
        "location": pick(r, "city", "location", "addressWithCountry", "geoLocationName"),
        "country_code": pick(r, "country_code", "countryCode"),
        "current_company": pick(r, "current_company.name", "current_company_name", "companyName",
                                "company", default=first_exp.get("company")),
        "current_title": pick(r, "current_company.title", "jobTitle", default=first_exp.get("title")),
        "about": pick(r, "about", "summary"),
        "followers": to_int(pick(r, "followers", "followersCount")),
        "connections": to_int(pick(r, "connections", "connectionsCount")),
        "experience": exp,
        "education": as_list(pick(r, "education", "educations")),
        "skills": as_list(pick(r, "skills")),
    }


def norm_company(r: dict) -> dict | None:
    url = canon_li(pick(r, "url", "input_url", "linkedinUrl", "companyUrl", "input.url"))
    if not url:
        return None
    return {
        "linkedin_url": url,
        "name": pick(r, "name", "companyName"),
        "website": pick(r, "website", "websiteUrl"),
        "industry": pick(r, "industries", "industry"),
        "company_size": pick(r, "company_size", "companySize", "staffCountRange"),
        "employees": to_int(pick(r, "employees_in_linkedin", "employeeCount", "staffCount")),
        "headquarters": pick(r, "headquarters", "hq", "headquarter.city"),
        "founded": to_int(pick(r, "founded", "foundedOn.year", "foundedYear")),
        "followers": to_int(pick(r, "followers", "followerCount")),
        "description": pick(r, "about", "description"),
        "specialties": as_list(pick(r, "specialties", "specialities")),
    }


def fmt_salary(v) -> str | None:
    """{"min_amount": 2000000, "max_amount": 3500000, "currency": "INR", "payment_period": "yr"} -> "2,000,000–3,500,000 INR/yr" """
    if v in (None, "", {}, []):
        return None
    if isinstance(v, dict):
        lo, hi = v.get("min_amount") or v.get("min"), v.get("max_amount") or v.get("max")
        num = lambda x: (f"{x:,.0f}" if float(x).is_integer() else f"{x:,.2f}") if isinstance(x, (int, float)) else str(x)
        span = "–".join(num(x) for x in (lo, hi) if x is not None)
        cur = v.get("currency") or ""
        period = v.get("payment_period") or v.get("period") or ""
        text = " ".join(t for t in (span, cur) if t) + (f"/{period}" if period else "")
        return text or None
    if isinstance(v, list):
        return "; ".join(filter(None, (fmt_salary(x) for x in v))) or None
    return str(v)


def norm_job(r: dict) -> dict | None:
    url = canon_li(pick(r, "url", "job_url", "jobUrl", "link"))
    if not url:
        return None
    return {
        "job_url": url,
        "external_job_id": str(pick(r, "job_posting_id", "jobId", "id", default="")) or None,
        "title": pick(r, "job_title", "title"),
        "company_name": pick(r, "company_name", "companyName", "company"),
        "company_url": canon_li(pick(r, "company_url", "companyUrl", "companyLinkedinUrl")),
        "location": pick(r, "job_location", "location"),
        "employment_type": pick(r, "job_employment_type", "employmentType", "contractType"),
        "seniority": pick(r, "job_seniority_level", "seniorityLevel", "experienceLevel"),
        "salary": fmt_salary(pick(r, "base_salary", "salary", "salaryInfo")),
        "applicants": to_int(pick(r, "job_num_applicants", "applicantsCount", "applicants")),
        "posted_at": to_ts(pick(r, "job_posted_date", "postedAt", "publishedAt", "listedAt")),
        "description": pick(r, "job_summary", "job_description_formatted", "description", "descriptionText"),
    }


def norm_post(r: dict) -> dict | None:
    url = canon_li(pick(r, "url", "post_url", "postUrl"))
    if not url:
        return None
    return {
        "post_url": url,
        "author_name": pick(r, "user_id", "author.name", "authorName", "author_name"),
        "author_url": canon_li(pick(r, "use_url", "user_url", "author.url", "authorProfileUrl")),
        "text": pick(r, "post_text", "text", "content"),
        "posted_at": to_ts(pick(r, "date_posted", "postedAt", "posted_at")),
        "likes": to_int(pick(r, "num_likes", "likes", "numLikes", "reactionsCount")),
        "comments": to_int(pick(r, "num_comments", "comments", "numComments", "commentsCount")),
        "reposts": to_int(pick(r, "num_shares", "reposts", "numShares", "repostsCount")),
    }


JSONB_COLS = {"experience", "education", "skills", "specialties"}
INT_COLS = {"followers", "connections", "employees", "founded", "applicants", "likes", "comments", "reposts"} | social.INT_COLS


def coerce(row: dict) -> dict:
    """Providers change shapes without notice; make every value fit its column type."""
    out = {}
    for k, v in row.items():
        if k in JSONB_COLS or k == "posted_at":
            out[k] = v
        elif k in INT_COLS:
            out[k] = v if v is None or -2**31 < v < 2**31 else None
        elif isinstance(v, list):
            out[k] = ", ".join(str(x.get("name", x) if isinstance(x, dict) else x) for x in v)[:2000] or None
        elif isinstance(v, dict):
            out[k] = str(v.get("name") or v.get("text") or v)[:2000]
        else:
            out[k] = None if v is None else str(v)
    return out


TABLES = {
    **social.TABLES,
    "linkedin_profile": ("li_profiles", "linkedin_url", norm_profile),
    "linkedin_company": ("li_companies", "linkedin_url", norm_company),
    "linkedin_jobs": ("li_jobs", "job_url", norm_job),
    "linkedin_posts": ("li_posts", "post_url", norm_post),
}



def canon_any(url: str | None) -> str | None:
    return canon_li(url) or social.canon_x(url) or social.canon_reddit(url)


def _input_url(raw: dict) -> str | None:
    return canon_any(pick(raw, "input.url", "input_url", "inputUrl"))


async def upsert(job_type: str, records: list[dict], provider: str) -> tuple[set[str], dict[str, str], int]:
    """Normalize provider records and upsert them.
    Returns (canonical URLs covered, including the input URLs the provider answered for,
             {canonical input URL: provider error} for inputs the provider could not collect,
             number of rows written)."""
    table, key, norm = TABLES[job_type]
    items, inputs, errors = [], set(), {}
    for raw in records:
        if not isinstance(raw, dict):
            continue
        if raw.get("error") or raw.get("error_code"):
            src = _input_url(raw)
            if src:
                errors[src] = f"{raw.get('error_code') or 'error'}: {raw.get('error') or ''}"[:500]
            continue
        r = norm(raw)
        if not r:
            continue
        r = coerce(r)
        if isinstance(r.get("posted_at"), datetime):
            r["posted_at"] = r["posted_at"].astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        items.append((r, raw))
        if _input_url(raw):
            inputs.add(_input_url(raw))
    stored = await db.run(store.li_upsert, table, key, items, provider)
    return stored | inputs, errors, len(items)

def _input_for(job) -> dict:
    p = job["payload"] or {}
    if job["job_type"] in social.TABLES:
        return social.discovery(job["job_type"], job["target"], p)[1]
    extra = p.get("input") or {}
    if job["job_type"] == "linkedin_jobs" and not job["target"].lower().startswith("http"):
        return {"keyword": job["target"], **extra}
    return {"url": job["target"], **extra}


# ------------------------------------------------------------------ Bright Data
async def _bd_trigger(client, job_type: str, jobs: list) -> tuple[str, str, dict]:
    dataset = settings.brightdata_datasets[job_type]
    params = {"dataset_id": dataset, "include_errors": "true", "format": "json"}
    discover_by = (jobs[0]["payload"] or {}).get("discover_by")
    if job_type == "linkedin_jobs" and not jobs[0]["target"].lower().startswith("http"):
        discover_by = discover_by or "keyword"
    if job_type in social.TABLES:
        discover_by = social.discovery(job_type, jobs[0]["target"], jobs[0]["payload"] or {})[0]
    if discover_by:  # discovery bills per record: cap it
        limit = int((jobs[0]["payload"] or {}).get("limit_per_input") or settings.discovery_limit)
        params.update({"type": "discover_new", "discover_by": discover_by, "limit_per_input": min(max(limit, 1), 1000)})
    r = await client.post(f"{settings.brightdata_base_url}/trigger", params=params, json=[_input_for(j) for j in jobs])
    if r.status_code >= 400:  # keep Bright Data's own explanation, not just the status line
        raise httpx.HTTPStatusError(f"HTTP {r.status_code}: {r.text[:800]}", request=r.request, response=r)
    return r.json()["snapshot_id"], dataset, {"discover_by": discover_by}


async def _bd_poll(client, run) -> tuple[str, list | None, str | None]:
    r = await client.get(f"{settings.brightdata_base_url}/progress/{run['external_id']}")
    r.raise_for_status()
    status = r.json().get("status")
    if status in ("running", "building", "starting"):
        return "running", None, None
    if status != "ready":
        return "failed", None, f"snapshot status={status}"
    d = await client.get(f"{settings.brightdata_base_url}/snapshot/{run['external_id']}", params={"format": "json"}, timeout=300)
    d.raise_for_status()
    body = d.json()
    # right after progress says "ready" the snapshot can still be building
    if d.status_code == 202 or (isinstance(body, dict) and body.get("status") in ("running", "building", "starting")):
        return "running", None, None
    if not isinstance(body, list):
        return "failed", None, f"unexpected snapshot body: {str(body)[:300]}"
    return "done", body, None


# ------------------------------------------------------------------ Apify
async def _apify_trigger(client, job_type: str, jobs: list) -> tuple[str, str, dict]:
    actor = settings.apify_actors[job_type]
    if not actor:
        raise RuntimeError(f"APIFY_ACTOR for {job_type} is not configured")
    p = jobs[0]["payload"] or {}
    if job_type == "linkedin_jobs" and not jobs[0]["target"].lower().startswith("http"):
        body = {"keywords": [j["target"] for j in jobs], **(p.get("apify_input") or {})}
    else:
        body = {settings.apify_url_field: [j["target"] for j in jobs], **(p.get("apify_input") or {})}
    r = await client.post(f"{settings.apify_base_url}/acts/{actor.replace('/', '~')}/runs", json=body)
    r.raise_for_status()
    data = r.json()["data"]
    return data["id"], actor, {"dataset_id": data["defaultDatasetId"]}


async def _apify_poll(client, run) -> tuple[str, list | None, str | None]:
    r = await client.get(f"{settings.apify_base_url}/actor-runs/{run['external_id']}")
    r.raise_for_status()
    status = r.json()["data"]["status"]
    if status in ("READY", "RUNNING"):
        return "running", None, None
    if status != "SUCCEEDED":
        return "failed", None, f"actor run status={status}"
    items, offset = [], 0
    while True:
        d = await client.get(f"{settings.apify_base_url}/datasets/{run['meta']['dataset_id']}/items",
                             params={"clean": "true", "format": "json", "offset": offset, "limit": 1000}, timeout=300)
        d.raise_for_status()
        batch = d.json()
        items.extend(batch)
        if len(batch) < 1000:
            return "done", items, None
        offset += 1000


def _client(provider: str) -> httpx.AsyncClient:
    token = settings.brightdata_token if provider == "brightdata" else settings.apify_token
    if not token:
        raise RuntimeError(f"no API token configured for provider {provider}")
    return httpx.AsyncClient(headers={"Authorization": f"Bearer {token}"}, timeout=60)


# ------------------------------------------------------------------ public API

async def submit(jobs: list[dict]) -> dict:
    """Hand claimed provider jobs to their provider (LinkedIn: LINKEDIN_PROVIDER; X and Reddit: Bright Data)."""
    by_provider = defaultdict(list)
    for r in jobs:
        by_provider[settings.linkedin_provider if r["job_type"].startswith("linkedin_") else "brightdata"].append(r)
    runs, errors = [], []
    for provider, group in by_provider.items():
        out = await _submit(provider, group)
        runs += out["runs"]
        errors += out["errors"]
    return {"provider": ", ".join(by_provider), "runs": runs, "errors": errors}


def _estimate(job_type: str, chunk: list[dict]) -> int:
    """Worst-case billable records for one run: 1 per URL, or the discovery cap per input."""
    if _mode(chunk[0]) in ("url", None):
        return len(chunk)
    limit = int((chunk[0]["payload"] or {}).get("limit_per_input") or settings.discovery_limit)
    return len(chunk) * min(max(limit, 1), 1000)


def _mode(r) -> str:
    if r["job_type"] in social.TABLES:
        return social.discovery(r["job_type"], r["target"], r["payload"] or {})[0] or "url"
    return (r["payload"] or {}).get("discover_by") or ("kw" if not r["target"].lower().startswith("http") else "url")


async def _submit(provider: str, jobs: list[dict]) -> dict:
    groups = defaultdict(list)
    for r in jobs:  # one run per job type + discovery mode
        groups[(r["job_type"], _mode(r))].append(r)

    runs, errors = [], []
    try:
        client_cm = _client(provider)
    except RuntimeError as e:  # provider not configured: fail fast and tell the brain why
        for r in jobs:
            await db.run(store.fail, r["id"], str(e), "provider_error", False)
        return {"provider": provider, "runs": [], "errors": [{"jobs": len(jobs), "error": str(e)}]}
    async with client_cm as client:
        for (job_type, _), group in groups.items():
            for i in range(0, len(group), settings.provider_chunk):
                chunk = group[i:i + settings.provider_chunk]
                ids = [j["id"] for j in chunk]
                est = _estimate(job_type, chunk)
                ok, left = await db.run(store.budget_reserve, est)
                if not ok:
                    msg = (f"provider record budget exhausted: this run needs up to {est} records, {left} left "
                           f"(raise provider_record_budget to continue)")
                    for jid in ids:
                        await db.run(store.fail, jid, msg, "budget_exhausted", False)
                    errors.append({"job_type": job_type, "jobs": len(ids), "error": msg})
                    continue
                try:
                    if provider == "brightdata":
                        ext, ref, meta = await _bd_trigger(client, job_type, chunk)
                    else:
                        ext, ref, meta = await _apify_trigger(client, job_type, chunk)
                    run_id = await db.run(store.insert_run, provider, job_type, ext, ref, {**meta, "reserved": est}, ids)
                    runs.append({"run_id": run_id, "job_type": job_type, "jobs": len(ids)})
                except Exception as e:
                    await db.run(store.budget_refund, est)
                    msg = f"{provider} trigger failed: {type(e).__name__}: {e}"[:1500]
                    retryable = not (isinstance(e, httpx.HTTPStatusError) and e.response.status_code in (400, 401, 403))
                    for jid in ids:
                        await db.run(store.fail, jid, msg, "provider_error", retryable)
                    errors.append({"job_type": job_type, "jobs": len(ids), "error": msg})
    return {"provider": provider, "runs": runs, "errors": errors}


async def dispatch(worker: str) -> dict:
    jobs = await db.run(store.claim, 1000, worker, store.PROVIDER_TYPES)
    if not jobs:
        return {"claimed": 0, "runs": [], "errors": []}
    return {"claimed": len(jobs), **(await submit(jobs))}


async def poll() -> dict:
    runs = await db.run(store.running_runs, 50)
    summary = {"checked": len(runs), "done": 0, "failed": 0, "still_running": 0, "records": 0, "errors": []}
    for run in runs:
        try:
            async with _client(run["provider"]) as client:
                fn = _bd_poll if run["provider"] == "brightdata" else _apify_poll
                status, records, err = await fn(client, run)
        except Exception as e:
            status, records, err = "error", None, f"{type(e).__name__}: {e}"[:1000]

        if status in ("running", "error"):
            await db.run(store.run_polled, run["id"], err)
            if status == "error":
                summary["errors"].append({"run_id": run["id"], "error": err})
            if run["poll_count"] > 720:  # ~24h of 2-minute polls
                status, err = "failed", "provider run timed out after 24h"
            else:
                summary["still_running"] += 1
                continue

        if status == "failed":
            await db.run(store.budget_refund, int((run.get("meta") or {}).get("reserved") or 0))
            await db.run(store.run_failed, run, err)
            summary["failed"] += 1
            summary["errors"].append({"run_id": run["id"], "error": err})
            continue

        await db.run(store.budget_refund, max(int((run.get("meta") or {}).get("reserved") or 0) - len(records or []), 0))
        stored, errors, written = await upsert(run["job_type"], records or [], run["provider"])
        await db.run(store.run_done, run, stored, errors, written, canon_any)
        summary["done"] += 1
        summary["records"] += written
    return summary

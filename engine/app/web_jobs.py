"""Execute claimed web jobs (web_page / crawl / sitemap) and persist results."""
import asyncio
import gzip
import logging
import re
import time
from collections import Counter
from urllib.parse import urlsplit

from . import db, store, youtube
from .config import settings
from .extract import extract, normalize_url, registrable
from .fetcher import FetchError, fetch

log = logging.getLogger("engine.jobs")

_inflight = 0
_tasks: set[asyncio.Task] = set()
_policy_cache: dict[str, tuple[float, dict]] = {}
POLICY_TTL = 30  # seconds: brain changes take effect quickly

DEFAULT_POLICY = {"access_mode": "direct", "fetcher_tier": "auto", "rate_per_minute": 30, "max_concurrency": 4,
                  "timeout_ms": 30000, "respect_robots": True, "paused_until": None, "wait_selector": None,
                  "headers": {}, "selectors": {}}


def capacity() -> dict:
    return {"inflight": _inflight, "max_inflight": settings.max_inflight,
            "free": max(settings.max_inflight - _inflight, 0)}


async def policy(domain: str) -> dict:
    hit = _policy_cache.get(domain)
    if hit and hit[0] > time.time():
        return hit[1]
    found = await db.run(store.policy_for, domain)
    pol = dict(DEFAULT_POLICY)
    if found:
        pol.update({k: v for k, v in found.items() if v is not None})
    pol["domain"] = domain
    _policy_cache[domain] = (time.time() + POLICY_TTL, pol)
    return pol


async def _enqueue(job, job_type: str, urls: list[str], payload: dict, fresh_hours: int) -> int:
    if not urls:
        return 0
    jobs = [{"job_type": job_type, "target": u, "payload": payload, "depth": job["depth"] + 1,
             "priority": min(job["priority"] + 1, 9)} for u in urls]
    accepted = 0
    for i in range(0, len(jobs), 5000):
        r = await db.run(store.enqueue, {"batch_id": job["batch_id"], "source": f"{job['job_type']}:{job['id']}",
                                         "fresh_hours": fresh_hours, "jobs": jobs[i:i + 5000]})
        accepted += r["accepted"]
    return accepted


def _filters(payload: dict):
    inc = re.compile(payload["include"]) if payload.get("include") else None
    exc = re.compile(payload["exclude"]) if payload.get("exclude") else None
    return lambda u: (not inc or inc.search(u)) and not (exc and exc.search(u))


async def _crawl_children(job, links: list[str]) -> int:
    p = job["payload"]
    max_depth = int(p.get("max_depth", 2))
    if job["depth"] >= max_depth:
        return 0
    root = registrable(urlsplit(job["target"]).hostname or "")
    keep = _filters(p)
    same = p.get("same_domain", True)
    kids = [u for u in links if keep(u) and (not same or registrable(urlsplit(u).hostname or "") == root)]
    if job["batch_id"]:
        used = await db.run(store.batch_count, job["batch_id"])
        kids = kids[: max(int(p.get("max_pages", 500)) - used, 0)]
    child_type = "crawl" if job["depth"] + 1 < max_depth else "web_page"
    return await _enqueue(job, child_type, kids, p, int(p.get("fresh_hours", 24)))


async def _sitemap(job, pol: dict) -> dict:
    res = await fetch(job["target"], pol)
    body = res.page.body if isinstance(res.page.body, bytes) else res.html.encode()
    if body[:2] == b"\x1f\x8b":
        body = gzip.decompress(body)
    xml = body.decode("utf-8", "replace")
    locs = [normalize_url(u) for u in re.findall(r"<loc>\s*(?:<!\[CDATA\[)?\s*([^<\s\]]+)", xml)]
    p = job["payload"]
    keep = _filters(p)
    locs = [u for u in locs if keep(u)][: int(p.get("limit", 50000))]
    if "<sitemapindex" in xml[:3000].lower():
        n = await _enqueue(job, "sitemap", locs, p, 0) if job["depth"] < 3 else 0
        return {"child_sitemaps": n}
    page_payload = p.get("page_payload") or {k: v for k, v in p.items() if k not in ("include", "exclude", "limit")}
    n = await _enqueue(job, p.get("page_job_type", "web_page"), locs, page_payload, int(p.get("fresh_hours", 24)))
    return {"pages_enqueued": n}


async def process_one(job) -> dict:
    jid = job["id"]
    try:
        pol = await policy(job["domain"])
        if pol["access_mode"] != "direct":
            await db.run(store.fail, jid, f"domain access_mode={pol['access_mode']}", "provider_only", False)
            return {"id": jid, "ok": False, "error_class": "provider_only"}
        if pol.get("paused_until") and pol["paused_until"] > store.utcnow():
            await db.run(store.requeue_paused, jid, pol["paused_until"])
            return {"id": jid, "ok": False, "error_class": "paused"}

        if job["job_type"] in store.YT_TYPES:
            return await youtube.process_one(job, pol, _enqueue)

        if job["job_type"] == "sitemap":
            info = await _sitemap(job, pol)
            await db.run(store.complete, jid, None)
            return {"id": jid, "ok": True, **info}

        res = await fetch(job["target"], pol)
        payload = job["payload"] or {}
        selectors = {**(pol.get("selectors") or {}), **(payload.get("selectors") or {})}
        ex = await asyncio.to_thread(extract, res, selectors)

        def empty(x) -> bool:
            return len(x["markdown"]) < 50 and not any(v for k, v in x["data"].items() if not k.startswith("_"))

        if empty(ex) and res.fetcher == "http" and pol["fetcher_tier"] == "auto" and settings.browser_enabled:
            # page renders its content with JavaScript: retry in the browser before giving up
            res = await fetch(job["target"], {**pol, "fetcher_tier": "stealth"})
            ex = await asyncio.to_thread(extract, res, selectors)
        if empty(ex):
            raise FetchError("empty_content", f"no content extracted ({res.fetcher}, HTTP {res.status})")
        page_id = await db.run(store.save_page, {
            "url": job["target"], "final_url": res.final_url, "domain": job["domain"], "job_id": jid,
            "status_code": res.status, "fetcher": res.fetcher, "title": ex["title"], "lang": ex["lang"],
            "meta": ex["meta"], "markdown": ex["markdown"], "html": res.html if payload.get("store_html") else None,
            "data": ex["data"], "links_out": len(ex["links"]), "content_hash": ex["content_hash"],
            "elapsed_ms": res.elapsed_ms, "extract_spec": payload.get("extract")})
        children = await _crawl_children(job, ex["links"]) if job["job_type"] == "crawl" else 0
        await db.run(store.complete, jid, page_id)
        return {"id": jid, "ok": True, "page_id": page_id, "fetcher": res.fetcher, "children": children}

    except FetchError as e:
        status = await db.run(store.fail, jid, str(e), e.error_class, e.retryable)
        return {"id": jid, "ok": False, "error_class": e.error_class, "status": status}
    except Exception as e:
        log.exception("job %s crashed", jid)
        status = await db.run(store.fail, jid, f"{type(e).__name__}: {e}"[:1500], "engine_error", True)
        return {"id": jid, "ok": False, "error_class": "engine_error", "status": status}


async def process(jobs: list[dict]) -> dict:
    """Run claimed jobs concurrently; return a compact summary."""
    global _inflight
    _inflight += len(jobs)
    t0 = time.perf_counter()

    async def run(job):
        global _inflight
        try:
            return await process_one(job)
        finally:
            _inflight -= 1

    results = await asyncio.gather(*(run(j) for j in jobs))
    by_class = Counter(r.get("error_class") for r in results if not r["ok"])
    failing = Counter(j["domain"] for j, r in zip(jobs, results) if not r["ok"])
    return {"processed": len(jobs), "ok": sum(r["ok"] for r in results), "failed": sum(not r["ok"] for r in results),
            "error_classes": dict(by_class), "failing_domains": dict(failing.most_common(10)),
            "seconds": round(time.perf_counter() - t0, 1)}


async def dispatch(limit: int | None, worker: str, wait: bool = False) -> dict:
    """Claim what the engine can take right now and run it (in the background unless wait=True)."""
    free = capacity()["free"]
    batch = await db.run(store.flag, "claim_batch_size", 300)
    jobs = await db.run(store.claim, min(free, int(batch), limit or free), worker, store.WEB_TYPES + store.YT_TYPES)
    if not jobs:
        return {"claimed": 0, **capacity()}
    if wait:
        return {"claimed": len(jobs), **(await process(jobs))}
    task = asyncio.create_task(process(jobs))
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)
    return {"claimed": len(jobs), **capacity()}

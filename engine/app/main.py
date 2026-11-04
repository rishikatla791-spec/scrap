"""Scrape engine HTTP API. n8n orchestrates; this service fetches, parses and owns the SQLite database.
Every endpoint except /health requires the X-Engine-Key header."""
import asyncio
import hmac
import logging
import sqlite3
import tempfile
import time
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import Depends, FastAPI, Header, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field
from starlette.background import BackgroundTask

from . import autopilot, db, linkedin, store, web_jobs
from .config import settings
from .extract import extract
from .fetcher import FetchError, fetch, fetchers, looks_like_challenge, looks_like_js_shell

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("engine")
_background: set[asyncio.Task] = set()


@asynccontextmanager
async def lifespan(_: FastAPI):
    db.connect()
    applied = db.migrate()
    if applied:
        log.info("migrations applied: %s", applied)
    released = store.release_orphans(db.conn)
    if released:
        log.info("requeued %s job(s) interrupted by the last shutdown", released)
    if settings.autopilot:
        spawn(autopilot.run_forever())
    yield
    for t in list(_background):
        t.cancel()
    await fetchers.close()
    db.close()


app = FastAPI(title="Scrape Engine", version="2.0", lifespan=lifespan)


def auth(x_engine_key: str = Header(default="")) -> None:
    if not settings.engine_api_key or not hmac.compare_digest(x_engine_key, settings.engine_api_key):
        raise HTTPException(status_code=401, detail="invalid or missing X-Engine-Key")


def spawn(coro) -> None:
    task = asyncio.create_task(coro)
    _background.add(task)
    task.add_done_callback(_done)


def _done(task: asyncio.Task) -> None:
    _background.discard(task)
    if not task.cancelled() and task.exception():
        log.error("background task failed", exc_info=task.exception())


class Dispatch(BaseModel):
    limit: int | None = Field(default=None, ge=1, le=5000)
    worker: str = "n8n-dispatcher"
    wait: bool = False


class Decision(BaseModel):
    diagnosis: dict
    actions: list[dict] = Field(default_factory=list, max_length=50)
    actor: str = "claude:incident"


class Review(BaseModel):
    diagnosis: dict
    actions: list[dict] = Field(default_factory=list, max_length=50)


class BrainActions(BaseModel):
    incident_id: int | None = None
    actor: str = "claude-code"
    actions: list[dict] = Field(max_length=50)


class Resolve(BaseModel):
    summary: str
    status: str = Field(default="resolved", pattern="^(resolved|ignored|escalated)$")


class ExtractResults(BaseModel):
    results: list[dict] = Field(max_length=500)


class Probe(BaseModel):
    url: str
    fetcher_tier: str | None = None
    selectors: dict = Field(default_factory=dict)
    wait_selector: str | None = None


# ------------------------------------------------------------------ health / stats
@app.get("/health")
async def health():
    ok = True
    try:
        await db.run(lambda c: c.execute("SELECT 1").fetchone())
    except Exception:
        ok = False
    return {"ok": ok, "worker": settings.worker_name, "db": settings.sqlite_path, "capacity": web_jobs.capacity(),
            "browser_enabled": settings.browser_enabled, "autopilot": settings.autopilot,
            "linkedin_provider": settings.linkedin_provider}


@app.get("/v1/stats", dependencies=[Depends(auth)])
async def stats():
    return await db.run(store.stats)


# ------------------------------------------------------------------ jobs
@app.post("/v1/enqueue", dependencies=[Depends(auth)])
async def enqueue(body: dict):
    try:
        return await db.run(store.enqueue, body)
    except (ValueError, TypeError) as e:
        raise HTTPException(status_code=400, detail=str(e)[:500])


@app.post("/v1/dispatch/web", dependencies=[Depends(auth)])
async def dispatch_web(body: Dispatch):
    """Claim as many web jobs as the engine can take right now and run them in the background."""
    return await web_jobs.dispatch(body.limit, body.worker, body.wait)


@app.post("/v1/dispatch/linkedin", dependencies=[Depends(auth)])
async def dispatch_linkedin(body: Dispatch):
    return await linkedin.dispatch(body.worker)


@app.post("/v1/linkedin/seed-from-youtube", dependencies=[Depends(auth)])
async def linkedin_seed_from_youtube():
    """Add LinkedIn URLs that YouTube creators published in their descriptions (insert-only)."""
    from .youtube import seed_links
    links = [l for r in await db.run(store.yt_linkedin_links) for l in seed_links(r)]
    return {"links_found": len(links), "rows_added": await db.run(store.li_seed, links)}


@app.post("/v1/social/from-youtube", dependencies=[Depends(auth)])
async def social_from_youtube(posts_per_profile: int = 0):
    """Queue x_profile jobs for the X profiles YouTube creators link in their descriptions (and their latest
    posts when posts_per_profile > 0), plus the posts of subreddits they link."""
    from . import social
    jobs, seen = [], set()
    for r in await db.run(store.yt_social_links):
        found_on = f"YouTube: {r['channel']} ({r['channel_url']})"
        for u in filter(None, (s.strip() for s in (r["twitter"] or "").split(","))):
            url = social.canon_x(u)
            if url and social.is_x_profile(url) and url not in seen:
                seen.add(url)
                jobs.append({"job_type": "x_profile", "target": url, "priority": 2, "payload": {"found_on": found_on}})
                if posts_per_profile > 0:
                    jobs.append({"job_type": "x_posts", "target": url, "priority": 3,
                                 "payload": {"limit_per_input": min(posts_per_profile, 50)}})
        for u in filter(None, (s.strip() for s in (r["reddit"] or "").split(","))):
            url = social.canon_reddit(u)
            if url and "/r/" in url and url not in seen:
                seen.add(url)
                jobs.append({"job_type": "reddit_posts", "target": url, "priority": 3, "payload": {"limit_per_input": 20}})
    if not jobs:
        return {"queued": 0, "jobs": []}
    res = await db.run(store.enqueue, {"batch_name": "social-from-youtube", "jobs": jobs})
    return {**res, "jobs": [{"job_type": j["job_type"], "target": j["target"]} for j in jobs]}


@app.post("/v1/linkedin/poll", dependencies=[Depends(auth)])
async def linkedin_poll():
    if not await db.run(store.has_running_runs):
        return {"checked": 0, "done": 0, "failed": 0, "still_running": 0, "records": 0, "errors": []}
    return await linkedin.poll()


# ------------------------------------------------------------------ AI extraction (Claude runs in n8n)
@app.post("/v1/extract/claim", dependencies=[Depends(auth)])
async def extract_claim(body: Dispatch):
    return {"pages": await db.run(store.claim_extractions, body.limit)}


@app.post("/v1/extract/save", dependencies=[Depends(auth)])
async def extract_save(body: ExtractResults):
    return {"saved": [await db.run(store.save_extraction, r) for r in body.results]}


# ------------------------------------------------------------------ incidents + brain
@app.post("/v1/incidents/open", dependencies=[Depends(auth)])
async def incident_open(body: dict):
    return await db.run(store.open_incident, body)


@app.get("/v1/incidents", dependencies=[Depends(auth)])
async def incidents(status: str = "escalated", limit: int = 20):
    return await db.run(store.list_incidents, status, limit)


@app.get("/v1/incidents/{incident_id}/context", dependencies=[Depends(auth)])
async def incident_ctx(incident_id: int):
    ctx = await db.run(store.incident_context, incident_id)
    if ctx is None:
        raise HTTPException(status_code=404, detail="incident not found")
    return ctx


@app.post("/v1/incidents/{incident_id}/decision", dependencies=[Depends(auth)])
async def incident_decision(incident_id: int, body: Decision):
    """Apply Claude's whitelisted actions and record its diagnosis."""
    try:
        return await db.run(store.record_decision, incident_id, body.actor[:60], body.diagnosis, body.actions)
    except LookupError:
        raise HTTPException(status_code=404, detail="incident not found")


@app.post("/v1/incidents/{incident_id}/resolve", dependencies=[Depends(auth)])
async def resolve(incident_id: int, body: Resolve):
    r = await db.run(store.resolve_incident, incident_id, body.status, body.summary)
    if not r:
        raise HTTPException(status_code=404, detail="incident not found")
    return r


@app.get("/v1/brain/snapshot", dependencies=[Depends(auth)])
async def brain_snapshot():
    return await db.run(store.snapshot)


@app.post("/v1/brain/review", dependencies=[Depends(auth)])
async def brain_review(body: Review):
    return await db.run(store.record_review, body.diagnosis, body.actions)


@app.post("/v1/brain/actions", dependencies=[Depends(auth)])
async def brain_actions(body: BrainActions):
    """Same whitelisted action surface the n8n brain uses (for Claude Code / humans)."""
    return await db.run(store.apply_actions, body.incident_id, body.actor[:60], body.actions)


class SheetsConfig(BaseModel):
    document_id: str = Field(min_length=10, max_length=200)
    url: str | None = None


class ExportAck(BaseModel):
    table: str
    cursor: dict


class FlagSet(BaseModel):
    key: str
    value: bool | int


@app.post("/v1/flags", dependencies=[Depends(auth)])
async def set_flag(body: FlagSet):
    """Operator switches, e.g. {"key": "web_dispatch_enabled", "value": false} for LinkedIn-only mode."""
    try:
        return await db.run(store.set_flag, body.key, body.value)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.get("/v1/export/layout", dependencies=[Depends(auth)])
async def export_layout():
    return await db.run(store.export_layout)


class SheetPlan(BaseModel):
    tabs: list[dict] = Field(default_factory=list)   # [{"title": ..., "sheetId": ...}] from the Sheets API
    rebuild: bool = False


@app.post("/v1/export/sheet-plan", dependencies=[Depends(auth)])
async def export_sheet_plan(body: SheetPlan):
    """Sheets batchUpdate body for the designed layout (add missing tabs, or rebuild all of them)."""
    return await db.run(store.export_sheet_plan, body.tabs, body.rebuild)


@app.post("/v1/export/config", dependencies=[Depends(auth)])
async def export_config(body: SheetsConfig):
    return await db.run(store.export_config, body.document_id, body.url)


@app.get("/v1/export/batch", dependencies=[Depends(auth)])
async def export_batch(limit: int = 300):
    """Rows changed since the last acknowledged export, grouped per Google Sheets tab."""
    return await db.run(store.export_batch, min(max(limit, 1), 1000))


@app.post("/v1/export/ack", dependencies=[Depends(auth)])
async def export_ack(body: ExportAck):
    try:
        return await db.run(store.export_ack, body.table, body.cursor)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.get("/v1/backup", dependencies=[Depends(auth)])
async def backup():
    """Download a consistent copy of the SQLite database (safe while the engine is writing)."""
    dest = Path(tempfile.gettempdir()) / f"scrape-backup-{int(time.time())}.db"

    def _copy(c):
        with sqlite3.connect(dest) as out:
            c.backup(out)

    await db.run(_copy)
    return FileResponse(dest, filename="scrape.db", media_type="application/vnd.sqlite3",
                        background=BackgroundTask(dest.unlink, missing_ok=True))


@app.post("/v1/probe", dependencies=[Depends(auth)])
async def probe(body: Probe):
    """Diagnostic fetch for the brain: what does this URL look like right now? Writes nothing."""
    domain = (urlsplit(body.url).hostname or "").lower().removeprefix("www.")
    pol = dict(await web_jobs.policy(domain))
    if pol["access_mode"] != "direct":
        raise HTTPException(status_code=403, detail=f"{domain} is {pol['access_mode']}; probing is not allowed")
    if body.fetcher_tier:
        pol["fetcher_tier"] = body.fetcher_tier
    if body.wait_selector:
        pol["wait_selector"] = body.wait_selector
    try:
        res = await fetch(body.url, pol)
    except FetchError as e:
        return {"ok": False, "error_class": e.error_class, "error": str(e), "status": e.status,
                "policy": {k: pol[k] for k in ("fetcher_tier", "rate_per_minute", "timeout_ms", "respect_robots")}}
    ex = await asyncio.to_thread(extract, res, {**(pol.get("selectors") or {}), **body.selectors})
    return {"ok": True, "status": res.status, "final_url": res.final_url, "fetcher": res.fetcher,
            "elapsed_ms": res.elapsed_ms, "html_bytes": len(res.html), "title": ex["title"],
            "challenge": looks_like_challenge(res), "js_shell": looks_like_js_shell(res),
            "markdown_chars": len(ex["markdown"]), "markdown_preview": ex["markdown"][:3000],
            "data": ex["data"], "links": len(ex["links"]), "meta": ex["meta"]}

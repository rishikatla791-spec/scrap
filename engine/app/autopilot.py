"""Optional self-dispatch loop (AUTOPILOT=true). Runs exactly what the n8n Dispatcher triggers."""
import asyncio
import logging

from . import db, linkedin, store, web_jobs
from .config import settings

log = logging.getLogger("engine.autopilot")


async def tick() -> dict:
    worker = f"{settings.worker_name}:autopilot"
    out = {"web": await web_jobs.dispatch(None, worker), "linkedin": await linkedin.dispatch(worker)}
    if await db.run(store.has_running_runs):
        out["poll"] = await linkedin.poll()
    return out


async def run_forever() -> None:
    log.info("autopilot on (every %ss)", settings.autopilot_interval_s)
    while True:
        try:
            result = await tick()
            if result["web"]["claimed"] or result["linkedin"]["claimed"]:
                log.info("autopilot tick %s", result)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("autopilot tick failed")
        await asyncio.sleep(settings.autopilot_interval_s)

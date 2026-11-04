"""YouTube via yt-dlp: public video metadata, top comments and captions.

No login, no cookies, no API key, and no media download. Bot checks ("Sign in to confirm you're
not a bot") are reported as error_class="challenge" and never worked around: the brain slows
down or pauses youtube.com instead.

job types
  youtube_video    target = a video URL                 -> one row in yt_videos
  youtube_search   target = a keyword                   -> youtube_video jobs for the results
  youtube_channel  target = a channel URL (@handle ...) -> youtube_video jobs for its latest videos
payload options: limit (discovery, default 20, max 200), sort ("date" for newest-first search),
                 comments (top comments per video, default 0 = none; each costs extra requests), transcript (default true),
                 langs (caption language preference, default: the video's own language, then English)
"""
import asyncio
import json
import logging
import re
import time
import urllib.error
import urllib.request

import yt_dlp

from . import db, linkedin, store
from .config import settings
from .fetcher import FetchError, gate

log = logging.getLogger("engine.youtube")
BASE = {"skip_download": True, "quiet": True, "no_warnings": True, "noplaylist": True, "socket_timeout": 30}
if settings.proxy_url:
    BASE["proxy"] = settings.proxy_url
MAX_TRANSCRIPT = 200_000
# minutes to pause youtube.com: bot checks usually clear within hours, throttling within minutes
BACKOFF_MIN = {"challenge": 60, "rate_limited": 10}
CAPTION_BACKOFF_S = 900
_captions_paused_until = 0.0


def _classify(e: Exception) -> FetchError:
    msg = str(e).replace("\n", " ")[:600]
    low = msg.lower()
    if any(k in low for k in ("private video", "video unavailable", "has been removed", "does not exist",
                              "not available", "account associated with this video has been terminated")):
        return FetchError("not_found", msg, retryable=False)
    if "sign in to confirm" in low or "not a bot" in low:
        return FetchError("challenge", msg)
    if "429" in low or "too many requests" in low:
        return FetchError("rate_limited", msg)
    if "timed out" in low or "timeout" in low:
        return FetchError("timeout", msg)
    return FetchError("fetch_error", msg)


def _caption_text(url: str) -> str:
    with urllib.request.urlopen(url, timeout=30) as r:
        data = json.load(r)
    parts = ("".join(seg.get("utf8", "") for seg in ev.get("segs", [])) for ev in data.get("events", []) if ev.get("segs"))
    return " ".join(" ".join(parts).split())[:MAX_TRANSCRIPT]


def _transcript(info: dict, langs: list[str]) -> tuple[str | None, str | None]:
    """Manual captions first, then automatic ones, in the preferred languages.
    The caption endpoint is throttled separately from video pages: on a 429 only captions back off
    (CAPTION_BACKOFF_S) while video data keeps flowing; those videos keep transcript = NULL and can be
    re-queued as youtube_video jobs later to fill it in."""
    global _captions_paused_until
    if time.time() < _captions_paused_until:
        return None, None
    for source in ("subtitles", "automatic_captions"):
        tracks = info.get(source) or {}
        candidates = [l for l in langs if l in tracks] + [t for t in tracks for l in langs if t.startswith(l + "-")]
        for lang in candidates:
            fmt = next((f for f in tracks[lang] if f.get("ext") == "json3"), None)
            if fmt:
                try:
                    return _caption_text(fmt["url"]), lang
                except urllib.error.HTTPError as e:
                    if e.code == 429:
                        _captions_paused_until = time.time() + CAPTION_BACKOFF_S
                        log.info("caption endpoint throttled (429); captions paused for %ss", CAPTION_BACKOFF_S)
                        return None, None
                    log.info("caption fetch failed for %s: %s", info.get("id"), e)
                except Exception as e:  # other caption problems never fail the video
                    log.info("caption fetch failed for %s: %s", info.get("id"), e)
    return None, None


# profile links creators put in their own public descriptions
SOCIAL = {
    "linkedin": re.compile(r"https?://(?:[a-z]{2,3}\.)?(?:www\.)?linkedin\.com/(?:in|company)/[\w%.-]+", re.I),
    "twitter": re.compile(r"https?://(?:www\.|mobile\.)?(?:twitter|x)\.com/(?!intent|share|hashtag|search|i/)[A-Za-z0-9_]{1,15}\b", re.I),
    "reddit": re.compile(r"https?://(?:www\.|old\.)?reddit\.com/(?:u|user|r)/[\w-]+", re.I),
    "instagram": re.compile(r"https?://(?:www\.)?instagram\.com/(?!p/|reel/|explore/)[\w.]+", re.I),
    "github": re.compile(r"https?://(?:www\.)?github\.com/(?!features|about|topics|sponsors)[\w-]+", re.I),
}


async def _enrich(job: dict, row: dict) -> None:
    """Queue paid enrichment for the LinkedIn / X profiles a creator links (dedupe + budget apply)."""
    from . import social
    found_on = f"YouTube: {row.get('channel')} ({row.get('channel_url')})"
    jobs = [{"job_type": "linkedin_company" if kind == "company" else "linkedin_profile", "target": url, "priority": 3}
            for kind, url, _ in seed_links(row)]
    for u in (row.get("twitter") or "").split(", "):
        url = social.canon_x(u)
        if url and social.is_x_profile(url):
            jobs.append({"job_type": "x_profile", "target": url, "priority": 3, "payload": {"found_on": found_on}})
    if jobs:
        await db.run(store.enqueue, {"batch_id": job["batch_id"], "source": f"enrich:{row['video_id']}", "jobs": jobs})


def seed_links(row: dict) -> list[tuple[str, str, dict]]:
    """LinkedIn URLs from a stored video row -> (kind, canonical URL, raw) for store.li_seed."""
    out = []
    for u in (row.get("linkedin") or "").split(", "):
        url = linkedin.canon_li(u)
        if url:
            kind = "company" if "/company/" in url else "profile"
            out.append((kind, url, {"source": "youtube_description", "channel": row.get("channel"),
                                    "channel_url": row.get("channel_url"), "video": row.get("url")}))
    return out


def social_links(text: str) -> dict:
    """{"linkedin": "https://linkedin.com/in/x, ...", ...}; values are de-duplicated, order kept."""
    out = {}
    for name, rx in SOCIAL.items():
        found = list(dict.fromkeys(m.rstrip("/.,)") for m in rx.findall(text or "")))
        out[name] = ", ".join(found[:5]) or None
    return out


def _video_row(info: dict, payload: dict) -> dict:
    langs = payload.get("langs") or [l for l in (info.get("language"), "en") if l]
    transcript, _ = _transcript(info, langs) if payload.get("transcript", True) else (None, None)
    up = info.get("upload_date") or ""
    comments = [{"author": c.get("author"), "text": (c.get("text") or "")[:2000], "likes": c.get("like_count")}
                for c in (info.get("comments") or [])][: int(payload.get("comments", 0))]
    return {
        "video_id": info["id"],
        "url": f"https://www.youtube.com/watch?v={info['id']}",
        "title": info.get("title"),
        "channel": info.get("channel") or info.get("uploader"),
        "channel_id": info.get("channel_id"),
        "channel_url": info.get("channel_url") or info.get("uploader_url"),
        "subscribers": info.get("channel_follower_count"),
        "upload_date": f"{up[:4]}-{up[4:6]}-{up[6:8]}" if len(up) == 8 else None,
        "duration_s": info.get("duration"),
        "views": info.get("view_count"),
        "likes": info.get("like_count"),
        "comment_count": info.get("comment_count"),
        "categories": ", ".join(info.get("categories") or []) or None,
        "tags": info.get("tags") or [],
        "description": (info.get("description") or "")[:20000] or None,
        "language": info.get("language"),
        "transcript": transcript,
        "top_comments": comments,
        "thumbnail": info.get("thumbnail"),
        "found_via": payload.get("found_via"),
        **social_links(info.get("description") or ""),
    }


def _extract_video(url: str, payload: dict) -> dict:
    n = int(payload.get("comments", 0))
    opts = dict(BASE)
    if n > 0:
        opts.update(getcomments=True,
                    extractor_args={"youtube": {"max_comments": [str(n), str(n), "0", "0"], "comment_sort": ["top"]}})
    try:
        with yt_dlp.YoutubeDL(opts) as y:
            info = y.extract_info(url, download=False)
    except yt_dlp.utils.DownloadError as e:
        raise _classify(e) from None
    return _video_row(info, payload)


def _discover(job: dict) -> list[str]:
    p = job["payload"] or {}
    limit = min(max(int(p.get("limit", 20)), 1), 200)
    if job["job_type"] == "youtube_search":
        source = f"{'ytsearchdate' if p.get('sort') == 'date' else 'ytsearch'}{limit}:{job['target']}"
    else:
        source = job["target"].rstrip("/")
        if not source.endswith(("/videos", "/shorts", "/streams")):
            source += "/videos"
    opts = {**BASE, "extract_flat": "in_playlist", "playlistend": limit, "noplaylist": False}
    try:
        with yt_dlp.YoutubeDL(opts) as y:
            info = y.extract_info(source, download=False)
    except yt_dlp.utils.DownloadError as e:
        raise _classify(e) from None
    return [f"https://www.youtube.com/watch?v={e['id']}" for e in (info.get("entries") or [])
            if e and e.get("id") and len(e["id"]) == 11][:limit]


async def process_one(job: dict, pol: dict, enqueue) -> dict:
    """Run one YouTube job. enqueue(job, job_type, urls, payload, fresh_hours) adds discovered videos."""
    sem = await gate.slot("youtube.com", pol.get("rate_per_minute") or 4, pol.get("max_concurrency") or 1)
    try:
        return await _run(job, enqueue)
    except FetchError as e:
        if e.error_class not in BACKOFF_MIN:
            raise
        # Bot check or throttling: back off instead of retrying into it. Pause the domain and requeue
        # the job without spending an attempt; nothing here tries to get past the limit.
        until = await db.run(store.auto_pause, "youtube.com", BACKOFF_MIN[e.error_class],
                             f"YouTube {e.error_class}: {str(e)[:200]}; auto-paused by engine")
        await db.run(store.requeue_paused, job["id"], until)
        return {"id": job["id"], "ok": False, "error_class": e.error_class, "paused_until": until}
    finally:
        sem.release()


async def _run(job: dict, enqueue) -> dict:
    if job["job_type"] == "youtube_video":
        row = await asyncio.to_thread(_extract_video, job["target"], job["payload"] or {})
        vid = await db.run(store.yt_upsert, row)
        if row.get("linkedin"):
            await db.run(store.li_seed, seed_links(row))
        if await db.run(store.flag, "auto_enrich_creators", False):
            await _enrich(job, row)
        await db.run(store.complete, job["id"], None)
        return {"id": job["id"], "ok": True, "video": row["video_id"], "row": vid}
    urls = await asyncio.to_thread(_discover, job)
    payload = {k: v for k, v in (job["payload"] or {}).items() if k not in ("limit", "sort")}
    payload["found_via"] = f"{job['job_type'].removeprefix('youtube_')}: {job['target']}"
    n = await enqueue(job, "youtube_video", urls, payload, int((job["payload"] or {}).get("fresh_hours", 24)))
    await db.run(store.complete, job["id"], None)
    return {"id": job["id"], "ok": True, "found": len(urls), "enqueued": n}

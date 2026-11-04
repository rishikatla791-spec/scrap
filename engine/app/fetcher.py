"""Tiered fetching with politeness.

http     -> Scrapling AsyncFetcher (curl_cffi, real Chrome TLS fingerprint). Fast and cheap.
stealth  -> Scrapling AsyncStealthySession (real browser, renders JavaScript).
auto     -> http first; escalate to stealth only when the page is a JS shell or got blocked.

CAPTCHAs and bot challenges are never solved automatically. A challenge is
reported as error_class="challenge" so the brain can slow down or pause the
domain, or hand the incident to a human.
"""
import asyncio
import logging
import time
from dataclasses import dataclass
from urllib.parse import urlsplit
from urllib.robotparser import RobotFileParser

from scrapling.fetchers import AsyncFetcher, AsyncStealthySession

from .config import settings

log = logging.getLogger("engine.fetch")

CHALLENGE_MARKERS = ("cf-chl-", "challenge-platform", "px-captcha", "datadome", "are you a robot",
                     "verify you are human", "unusual traffic", "captcha-delivery", "hcaptcha.com/1/api")
BLOCK_STATUSES = {401, 403, 407, 429, 451, 503}


class FetchError(Exception):
    def __init__(self, error_class: str, message: str, retryable: bool = True, status: int | None = None):
        super().__init__(message)
        self.error_class = error_class
        self.retryable = retryable
        self.status = status


@dataclass
class FetchResult:
    url: str
    final_url: str
    status: int
    fetcher: str
    page: object          # scrapling Response (a Selector)
    html: str
    elapsed_ms: int


# ---------------------------------------------------------------- politeness
class DomainGate:
    """Per-domain spacing (rate_per_minute) and concurrency (max_concurrency)."""

    def __init__(self) -> None:
        self._next_slot: dict[str, float] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        self._sems: dict[str, tuple[int, asyncio.Semaphore]] = {}

    def _sem(self, domain: str, conc: int) -> asyncio.Semaphore:
        cur = self._sems.get(domain)
        if cur is None or cur[0] != conc:
            cur = (conc, asyncio.Semaphore(conc))
            self._sems[domain] = cur
        return cur[1]

    async def slot(self, domain: str, rate_per_minute: int, conc: int):
        sem = self._sem(domain, conc)
        await sem.acquire()
        lock = self._locks.setdefault(domain, asyncio.Lock())
        async with lock:
            now = time.monotonic()
            start = max(now, self._next_slot.get(domain, 0.0))
            self._next_slot[domain] = start + 60.0 / max(rate_per_minute, 1)
        if start > now:
            await asyncio.sleep(start - now)
        return sem


gate = DomainGate()


class Robots:
    """robots.txt cache. RFC 9309: 4xx -> allow all, unreachable/5xx -> disallow (retry later)."""

    TTL = 3600

    def __init__(self) -> None:
        self._cache: dict[str, tuple[float, RobotFileParser | None, bool]] = {}

    async def allowed(self, url: str) -> bool:
        parts = urlsplit(url)
        origin = f"{parts.scheme}://{parts.netloc}"
        hit = self._cache.get(origin)
        if not hit or hit[0] < time.time():
            hit = await self._load(origin)
            self._cache[origin] = hit
        _, parser, reachable = hit
        if not reachable:
            raise FetchError("robots_unavailable", f"robots.txt unreachable for {origin}", retryable=True)
        return True if parser is None else parser.can_fetch("*", url)

    async def _load(self, origin: str):
        try:
            r = await AsyncFetcher.get(f"{origin}/robots.txt", impersonate="chrome", timeout=15,
                                       stealthy_headers=True, proxy=settings.proxy_url)
        except Exception:  # network failure
            return time.time() + 300, None, False
        if r.status >= 500:
            return time.time() + 300, None, False
        if r.status >= 400:
            return time.time() + self.TTL, None, True
        parser = RobotFileParser()
        parser.parse(r.body.decode("utf-8", "replace").splitlines())
        return time.time() + self.TTL, parser, True


robots = Robots()


# ---------------------------------------------------------------- fetchers
class Fetchers:
    def __init__(self) -> None:
        self.http_sem = asyncio.Semaphore(settings.http_concurrency)
        self._browser: AsyncStealthySession | None = None
        self._browser_lock = asyncio.Lock()

    async def browser(self) -> AsyncStealthySession:
        if not settings.browser_enabled:
            raise FetchError("browser_disabled", "stealth tier requested but BROWSER_ENABLED=false", retryable=False)
        async with self._browser_lock:
            if self._browser is None:
                self._browser = AsyncStealthySession(headless=True, max_pages=settings.browser_pages,
                                                     disable_resources=True, block_ads=True,
                                                     proxy=settings.proxy_url)
                await self._browser.start()
        return self._browser

    async def close(self) -> None:
        if self._browser is not None:
            await self._browser.close()

    async def http(self, url: str, timeout_s: float, headers: dict) -> FetchResult:
        t0 = time.perf_counter()
        async with self.http_sem:
            try:
                r = await AsyncFetcher.get(url, impersonate="chrome", stealthy_headers=True, timeout=timeout_s,
                                           headers=headers or None, follow_redirects=True, retries=1,
                                           proxy=settings.proxy_url)
            except Exception as e:
                raise _classify_exception(e) from e
        return _result(url, r, "http", t0)

    async def stealth(self, url: str, timeout_s: float, wait_selector: str | None, headers: dict) -> FetchResult:
        t0 = time.perf_counter()
        session = await self.browser()
        try:
            r = await session.fetch(url, timeout=timeout_s * 1000, network_idle=True, wait_selector=wait_selector,
                                    extra_headers=headers or None, solve_cloudflare=False)
        except Exception as e:
            raise _classify_exception(e) from e
        return _result(url, r, "stealth", t0)


fetchers = Fetchers()


def _result(url: str, r, fetcher: str, t0: float) -> FetchResult:
    html = r.body.decode(r.encoding or "utf-8", "replace") if isinstance(r.body, bytes) else str(r.body or "")
    return FetchResult(url=url, final_url=str(r.url or url), status=int(r.status or 0), fetcher=fetcher,
                       page=r, html=html, elapsed_ms=int((time.perf_counter() - t0) * 1000))


def _classify_exception(e: Exception) -> FetchError:
    msg = f"{type(e).__name__}: {e}"[:600]
    low = msg.lower()
    if "timeout" in low or "timed out" in low:
        return FetchError("timeout", msg)
    if any(k in low for k in ("dns", "resolve", "connection", "ssl", "reset", "refused", "network")):
        return FetchError("network", msg)
    return FetchError("fetch_error", msg)


def looks_like_challenge(res: FetchResult) -> bool:
    head = res.html[:30000].lower()
    if any(m in head for m in CHALLENGE_MARKERS):
        # many normal pages embed captcha widgets; only treat short pages as a wall
        return res.status in BLOCK_STATUSES or len(res.page.get_all_text()) < 2500
    return False


def looks_like_js_shell(res: FetchResult) -> bool:
    if res.status != 200:
        return False
    text_len = len(res.page.get_all_text(ignore_tags=("script", "style", "noscript")))
    return text_len < 300 and res.html.count("<script") >= 3


def check(res: FetchResult) -> None:
    """Raise a classified FetchError for unusable responses."""
    if looks_like_challenge(res):
        raise FetchError("challenge", f"bot challenge page (status {res.status}) via {res.fetcher}", status=res.status)
    if res.status in BLOCK_STATUSES:
        raise FetchError("blocked", f"HTTP {res.status} via {res.fetcher}", status=res.status)
    if res.status in (404, 410):
        raise FetchError("not_found", f"HTTP {res.status}", retryable=False, status=res.status)
    if 400 <= res.status < 500:
        raise FetchError("http_4xx", f"HTTP {res.status}", retryable=False, status=res.status)
    if res.status >= 500:
        raise FetchError("http_5xx", f"HTTP {res.status}", status=res.status)


async def fetch(url: str, policy: dict) -> FetchResult:
    """Fetch one URL according to its domain policy."""
    domain = policy.get("domain") or urlsplit(url).hostname or ""
    if policy.get("respect_robots", True) and not await robots.allowed(url):
        raise FetchError("robots_disallowed", "disallowed by robots.txt", retryable=False)

    tier = policy.get("fetcher_tier") or "auto"
    timeout_s = (policy.get("timeout_ms") or 30000) / 1000
    headers = policy.get("headers") or {}
    sem = await gate.slot(domain, policy.get("rate_per_minute") or 30, policy.get("max_concurrency") or 4)
    try:
        if tier == "stealth":
            res = await fetchers.stealth(url, timeout_s, policy.get("wait_selector"), headers)
            check(res)
            return res
        try:
            res = await fetchers.http(url, timeout_s, headers)
            check(res)
            if tier == "auto" and looks_like_js_shell(res):
                raise FetchError("js_shell", "page needs JavaScript")
            return res
        except FetchError as e:
            if tier != "auto" or e.error_class not in ("blocked", "challenge", "js_shell") or not settings.browser_enabled:
                if e.error_class == "js_shell":
                    return res  # http tier forced: keep what we got
                raise
            log.info("escalating %s to stealth (%s)", url, e.error_class)
            res = await fetchers.stealth(url, timeout_s, policy.get("wait_selector"), headers)
            check(res)
            return res
    finally:
        sem.release()

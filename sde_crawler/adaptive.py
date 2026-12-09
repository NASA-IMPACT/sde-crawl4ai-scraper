"""Crawl4AI fetch adapters: Playwright with HTTP fallback, plus polite HTTP retries.

Uses Crawl4AI's own AsyncPlaywrightCrawlerStrategy and AsyncHTTPCrawlerStrategy.
The adaptive wrapper is the one extra layer: if Chromium fails or returns an
empty body, the same URL is fetched over HTTP so BFS can keep walking.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable

import httpx
from crawl4ai.async_configs import HTTPCrawlerConfig
from crawl4ai.async_crawler_strategy import (
    AsyncHTTPCrawlerStrategy,
    AsyncPlaywrightCrawlerStrategy,
)
from crawl4ai.async_configs import BrowserConfig
from crawl4ai.models import AsyncCrawlResponse

from sde_crawler.defaults import DEFAULT_URL_TIMEOUT

logger = logging.getLogger(__name__)

_MIN_HTML = 200
_RATE_LIMITED = {429, 503}
# Empty/408 is a dropped connect, not a real page. Retry so BFS still sees child links.
_TRANSIENT_STATUS = {408, 429, 502, 503, 504}
_NO_RETRY_STATUS = {400, 401, 403, 404, 405, 410, 451}


def _timeout_response() -> AsyncCrawlResponse:
    return AsyncCrawlResponse(html="", response_headers={}, status_code=408)


async def httpx_get_with_retry(
    client: httpx.AsyncClient,
    url: str,
    *,
    attempts: int = 3,
) -> httpx.Response:
    """Retry dropped connects / read timeouts so PDF and HTTP-fallback still land."""
    last: Exception | None = None
    for attempt in range(max(1, attempts)):
        try:
            return await client.get(url)
        except (
            httpx.ConnectError,
            httpx.ConnectTimeout,
            httpx.ReadTimeout,
            httpx.RemoteProtocolError,
            httpx.WriteError,
        ) as exc:
            last = exc
            if attempt + 1 >= attempts:
                raise
            wait_s = retry_after_seconds(None, attempt)
            logger.info("httpx retry %s for %s (%s); waiting %.1fs", attempt + 1, url, type(exc).__name__, wait_s)
            await asyncio.sleep(wait_s)
    assert last is not None
    raise last


def retry_after_seconds(headers: object, attempt: int, *, cap: float = 60.0) -> float:
    """Honor Retry-After when present; otherwise exponential backoff."""
    retry_after = None
    if headers is not None:
        getter = getattr(headers, "get", None)
        if callable(getter):
            retry_after = getter("Retry-After") or getter("retry-after")
        elif isinstance(headers, dict):
            retry_after = headers.get("Retry-After") or headers.get("retry-after")
    try:
        wait_s = float(retry_after) if retry_after not in {None, ""} else (1.0 * (2**attempt))
    except (TypeError, ValueError):
        wait_s = 1.0 * (2**attempt)
    return min(max(wait_s, 0.5), cap)


def _response_status(resp: object) -> int | None:
    status = getattr(resp, "status_code", None)
    try:
        return int(status) if status is not None else None
    except (TypeError, ValueError):
        return None


def is_transient_fetch(resp: object | None) -> bool:
    """True when another attempt might still get a body (connect drop, 429, empty 408)."""
    if resp is None:
        return True
    status = _response_status(resp)
    if status in _NO_RETRY_STATUS:
        return False
    if status in _TRANSIENT_STATUS:
        return True
    html_len = len(getattr(resp, "html", None) or "")
    return html_len < _MIN_HTML


class Retry429Transport(httpx.AsyncHTTPTransport):
    """Retry connect failures and 429/503 (Retry-After or exponential backoff)."""

    def __init__(self, *args: object, max_attempts: int = 3, **kwargs: object):
        kwargs.setdefault("retries", 3)
        super().__init__(*args, **kwargs)
        self.max_attempts = max(1, max_attempts)

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        last: httpx.Response | None = None
        for attempt in range(self.max_attempts):
            response = await super().handle_async_request(request)
            if response.status_code not in _RATE_LIMITED or attempt + 1 >= self.max_attempts:
                return response
            wait_s = retry_after_seconds(response.headers, attempt)
            await response.aclose()
            last = response
            await asyncio.sleep(wait_s)
        assert last is not None
        return last


def http_strategy(*, user_agent: str, max_connections: int = 16) -> AsyncHTTPCrawlerStrategy:
    return AsyncHTTPCrawlerStrategy(
        browser_config=HTTPCrawlerConfig(
            headers={"User-Agent": user_agent},
            follow_redirects=True,
        ),
        max_connections=max_connections,
    )


class AdaptiveCrawlerStrategy(AsyncPlaywrightCrawlerStrategy):
    """Playwright first; Crawl4AI HTTP strategy if the browser body is unusable.

    Optional hooks (used when a job trips into rate-limit polite mode):
    - prefer_http(): skip Chromium and fetch once over HTTP
    - before_fetch(url): extra pacing sleep between URLs
    """

    def __init__(
        self,
        browser_config: BrowserConfig | None = None,
        *,
        fetch_timeout: float | None = None,
        should_skip: Callable[[str], bool] | None = None,
        prefer_http: Callable[[], bool] | None = None,
        before_fetch: Callable[[str], object] | None = None,
        **kwargs,
    ):
        super().__init__(browser_config=browser_config, **kwargs)
        ua = ""
        if browser_config is not None:
            ua = str(getattr(browser_config, "user_agent", "") or "")
        self._http = http_strategy(user_agent=ua or "Mozilla/5.0")
        self.fetch_timeout = float(fetch_timeout) if fetch_timeout else DEFAULT_URL_TIMEOUT
        self.should_skip = should_skip
        self.prefer_http = prefer_http
        self.before_fetch = before_fetch

    async def start(self) -> None:
        await super().start()
        await self._http.start()

    async def close(self) -> None:
        try:
            await self._http.close()
        finally:
            await super().close()

    def _prefer_http_only(self) -> bool:
        fn = getattr(self, "prefer_http", None)
        if fn is None:
            return False
        try:
            return bool(fn())
        except Exception:
            return False

    async def _run_before_fetch(self, url: str) -> None:
        fn = getattr(self, "before_fetch", None)
        if fn is None:
            return
        result = fn(url)
        if asyncio.iscoroutine(result):
            await result

    async def crawl(self, url: str, config=None, **kwargs) -> AsyncCrawlResponse:
        if not str(url).startswith(("http://", "https://")):
            return await super().crawl(url, config, **kwargs)
        skip = getattr(self, "should_skip", None)
        if skip is not None and skip(url):
            return _timeout_response()
        await self._run_before_fetch(url)
        timeout = float(getattr(self, "fetch_timeout", None) or DEFAULT_URL_TIMEOUT)
        try:
            return await asyncio.wait_for(
                self._crawl_retries(url, config, **kwargs), timeout=timeout
            )
        except asyncio.TimeoutError:
            logger.warning("fetch hard-timeout (%.0fs) %s", timeout, url)
            return _timeout_response()

    async def _crawl_retries(self, url: str, config=None, **kwargs) -> AsyncCrawlResponse:
        last: AsyncCrawlResponse | None = None
        # 1 try + 2 extras for connect drops. In HTTP-only polite mode, do not
        # hammer a 429 host with the full retry budget.
        max_attempts = 2 if self._prefer_http_only() else 3
        for attempt in range(max_attempts):
            resp = await self._crawl_once(url, config, **kwargs)
            last = resp
            status = _response_status(resp)
            html_len = len((resp.html or "") if resp is not None else "")
            if resp is not None and html_len >= _MIN_HTML and status not in _TRANSIENT_STATUS:
                return resp
            if attempt + 1 < max_attempts and is_transient_fetch(resp):
                wait_s = retry_after_seconds(
                    getattr(resp, "headers", None) if resp is not None else None,
                    attempt,
                )
                logger.info(
                    "retry %s for %s (status=%s html=%s); waiting %.1fs",
                    attempt + 1,
                    url,
                    status,
                    html_len,
                    wait_s,
                )
                await asyncio.sleep(wait_s)
                continue
            if resp is not None:
                return resp
        return last or _timeout_response()

    async def _crawl_once(self, url: str, config=None, **kwargs) -> AsyncCrawlResponse:
        if self._prefer_http_only():
            try:
                return await self._http.crawl(url, config, **kwargs)
            except Exception:
                logger.debug("HTTP crawl failed for %s", url, exc_info=True)
                return _timeout_response()
        try:
            resp = await super().crawl(url, config, **kwargs)
            if resp is not None and len(resp.html or "") >= _MIN_HTML:
                status = _response_status(resp)
                if status not in _TRANSIENT_STATUS:
                    return resp
        except Exception:
            logger.debug("Playwright crawl failed for %s; trying HTTP", url, exc_info=True)
            resp = None
        try:
            http_resp = await self._http.crawl(url, config, **kwargs)
        except Exception:
            logger.debug("HTTP crawl failed for %s", url, exc_info=True)
            http_resp = None
        return http_resp or resp

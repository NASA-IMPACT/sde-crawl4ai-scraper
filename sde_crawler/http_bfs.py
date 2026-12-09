"""Crawl4AI BFS that unions Playwright links with raw HTTP / sitemap / API hrefs."""

from __future__ import annotations

import logging
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from typing import Any, Dict, List, Optional, Set, Tuple

from sde_crawler.defaults import DEFAULT_HTML_CACHE_MAX

from crawl4ai.deep_crawling.bfs_strategy import BFSDeepCrawlStrategy
from crawl4ai.types import CrawlResult

from sde_crawler.links import extract_api_hrefs, extract_html_hrefs, extract_script_paths
from sde_crawler.scope import canonicalize_url, is_junk_url

logger = logging.getLogger(__name__)

# fetch_html may return html str (legacy) or (final_url, html) after redirects.
FetchHtml = Callable[[str], Awaitable[Optional[str] | tuple[str, str]]]
ExtraHrefs = Callable[[str], Awaitable[list[str]] | list[str]]


class HttpLinkMergeBFS(BFSDeepCrawlStrategy):
    """Playwright often loses web-component nav. SSR HTML still has those hrefs.

    Crawl4AI's BFS only discovers from successful results. We hydrate failed /
    empty Playwright results from HTTP first so discovery still runs — same
    graph walk, fuller link set.
    """

    def __init__(
        self,
        *args: Any,
        fetch_html: FetchHtml | None = None,
        http_link_merge: bool = True,
        skip_api_dumps: bool = True,
        extra_hrefs: ExtraHrefs | None = None,
        on_seed_links: Callable[[CrawlResult], None] | None = None,
        skip_url: Callable[[str], bool] | None = None,
        max_fetches: int | None = None,
        html_cache_max: int = DEFAULT_HTML_CACHE_MAX,
        **kwargs: Any,
    ):
        super().__init__(*args, **kwargs)
        self._fetch_html = fetch_html
        self.http_link_merge = http_link_merge
        self.skip_api_dumps = skip_api_dumps
        self._extra_hrefs = extra_hrefs
        self._on_seed_links = on_seed_links
        self._skip_url = skip_url
        self._max_fetches = max_fetches
        self._fetches = 0
        self._html_cache_max = max(0, int(html_cache_max))
        self._html_cache: OrderedDict[str, tuple[str, str]] = OrderedDict()

    async def _arun_batch(self, start_url, crawler, config):
        results = await super()._arun_batch(start_url, crawler, config)
        return results

    async def _arun_stream(self, start_url, crawler, config):
        # Parent skips link_discovery when result.success is False. Hydrate
        # first, then reuse parent streaming (we patch success after hydrate
        # via a thin result wrapper around arun_many by overriding discovery).
        async for result in self._stream_with_http_discovery(start_url, crawler, config):
            yield result

    async def _stream_with_http_discovery(self, start_url, crawler, config):
        """Copy of Crawl4AI stream BFS, but discover after HTTP hydrate."""
        import asyncio

        self._cancel_event = asyncio.Event()

        if self._resume_state:
            visited = set(self._resume_state.get("visited", []))
            current_level = [
                (item["url"], item["parent_url"])
                for item in self._resume_state.get("pending", [])
            ]
            depths = dict(self._resume_state.get("depths", {}))
            self._pages_crawled = self._resume_state.get("pages_crawled", 0)
        else:
            visited: Set[str] = set()
            current_level: List[Tuple[str, Optional[str]]] = [(start_url, None)]
            depths: Dict[str, int] = {start_url: 0}

        while current_level and not self._cancel_event.is_set():
            if await self._check_cancellation():
                self.logger.info("Crawl cancelled by user")
                break

            next_level: List[Tuple[str, Optional[str]]] = []
            urls = []
            for url, _parent in current_level:
                if is_junk_url(url):
                    visited.add(url)
                    continue
                if self._skip_url is not None and self._skip_url(url):
                    visited.add(url)
                    continue
                urls.append(url)
            if not urls:
                break
            if self._max_fetches is not None and self._fetches >= self._max_fetches:
                self.logger.info(f"Fetch budget ({self._max_fetches}) reached, stopping crawl")
                break
            visited.update(urls)

            stream_config = config.clone(deep_crawl_strategy=None, stream=True)
            stream_gen = await crawler.arun_many(urls=urls, config=stream_config)

            results_count = 0
            async for result in stream_gen:
                url = result.url
                depth = depths.get(url, 0)
                result.metadata = result.metadata or {}
                result.metadata["depth"] = depth
                parent_url = next((parent for (u, parent) in current_level if u == url), None)
                result.metadata["parent_url"] = parent_url

                await self._hydrate_from_http(result)
                self._fetches += 1
                if self._max_fetches is not None and self._fetches >= self._max_fetches:
                    yield result
                    return

                if result.success:
                    self._pages_crawled += 1
                    if self._pages_crawled >= self.max_pages:
                        self.logger.info(
                            f"Max pages limit ({self.max_pages}) reached during batch, stopping crawl"
                        )
                        yield result
                        return

                results_count += 1
                yield result

                if result.success or self._has_links(result):
                    await self.link_discovery(result, url, depth, visited, next_level, depths)
                    if self._on_state_change:
                        # Counts only. Copying visited/pending/depths every page
                        # holds a second copy of the whole frontier in RAM.
                        state = {
                            "strategy_type": "bfs",
                            "pages_crawled": self._pages_crawled,
                            "visited_count": len(visited),
                            "pending_count": len(next_level),
                            "cancelled": self._cancel_event.is_set(),
                        }
                        self._last_state = state
                        await self._on_state_change(state)

            if results_count == 0 and urls:
                self.logger.warning(
                    f"No results returned for {len(urls)} URLs, marking as visited"
                )

            current_level = next_level

    @staticmethod
    def _has_links(result: CrawlResult) -> bool:
        links = result.links or {}
        if not isinstance(links, dict):
            return False
        return bool(links.get("internal") or links.get("external"))

    async def _hydrate_from_http(self, result: CrawlResult) -> None:
        """If Playwright failed or returned a thin body, fill HTML/links from HTTP."""
        html = result.html or result.cleaned_html or ""
        thin = (not result.success) or len(html) < 200
        if thin and self._fetch_html is not None:
            fetched = await self._cached_fetch(result.url or "")
            if fetched:
                _final, http_html = fetched
                if http_html and len(http_html) >= 200:
                    result.html = http_html
                    if not result.success:
                        result.success = True
                        result.error_message = ""
                        if not result.status_code:
                            result.status_code = 200
        await self._merge_http_links(result, result.url or "")

    async def link_discovery(
        self,
        result: CrawlResult,
        source_url: str,
        current_depth: int,
        visited: Set[str],
        next_level: List[Tuple[str, Optional[str]]],
        depths: Dict[str, int],
    ) -> None:
        if self.http_link_merge and self._fetch_html is not None:
            await self._merge_http_links(result, source_url)
        if current_depth == 0 and self._on_seed_links is not None:
            self._on_seed_links(result)
        await super().link_discovery(
            result, source_url, current_depth, visited, next_level, depths
        )

    async def _cached_fetch(self, url: str) -> tuple[str, str] | None:
        if not url or self._fetch_html is None:
            return None
        cached = self._html_cache.get(url)
        if cached is not None:
            self._html_cache.move_to_end(url)
            return cached
        try:
            fetched = await self._fetch_html(url)
        except Exception:
            logger.debug("http html fetch failed for %s", url, exc_info=True)
            return None
        if not fetched:
            return None
        if isinstance(fetched, tuple):
            pair = (fetched[0] or url, fetched[1] or "")
        else:
            pair = (url, fetched)
        self._html_cache[url] = pair
        self._html_cache.move_to_end(url)
        while self._html_cache_max and len(self._html_cache) > self._html_cache_max:
            self._html_cache.popitem(last=False)
        return pair

    async def _merge_http_links(self, result: CrawlResult, source_url: str) -> None:
        hrefs: list[str] = []
        fetched = await self._cached_fetch(source_url)
        if fetched:
            base_url, html = fetched
            if html:
                try:
                    hrefs.extend(extract_html_hrefs(html, base_url or source_url))
                    if not self.skip_api_dumps:
                        hrefs.extend(extract_api_hrefs(html, base_url or source_url))
                    hrefs.extend(extract_script_paths(html, base_url or source_url))
                except ValueError:
                    logger.debug("skip unparseable hrefs from %s", source_url, exc_info=True)
        if self._extra_hrefs is not None:
            try:
                extra = self._extra_hrefs(source_url)
                if asyncio_isawaitable(extra):
                    extra = await extra  # type: ignore[assignment]
                hrefs.extend(extra or [])
            except Exception:
                logger.debug("extra hrefs failed for %s", source_url, exc_info=True)
        if not hrefs:
            return

        links = result.links
        if links is None:
            result.links = {"internal": [], "external": []}
            links = result.links
        elif not isinstance(links, dict):
            try:
                links = {
                    "internal": list(getattr(links, "internal", []) or []),
                    "external": list(getattr(links, "external", []) or []),
                }
                result.links = links
            except Exception:
                return

        internal = links.setdefault("internal", [])
        existing: set[str] = set()
        for item in internal:
            href = item.get("href") if isinstance(item, dict) else getattr(item, "href", None)
            if href:
                try:
                    existing.add(canonicalize_url(str(href)))
                except ValueError:
                    continue

        added = 0
        for href in hrefs:
            if is_junk_url(href):
                continue
            try:
                canon = canonicalize_url(href)
            except ValueError:
                continue
            if canon in existing:
                continue
            internal.append({"href": canon, "text": "", "title": ""})
            existing.add(canon)
            added += 1
        if added:
            logger.debug("http link merge +%s hrefs from %s", added, source_url)


def asyncio_isawaitable(value: object) -> bool:
    from inspect import isawaitable

    return isawaitable(value)

"""Crawl orchestration on Crawl4AI."""

from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx
from crawl4ai import AsyncWebCrawler, BrowserConfig, CacheMode, CrawlerRunConfig
from crawl4ai.deep_crawling.filters import FilterChain

from sde_crawler.url_safety import install_crawl4ai_url_guards

install_crawl4ai_url_guards()

from sde_crawler.adaptive import (
    AdaptiveCrawlerStrategy,
    Retry429Transport,
    http_strategy,
    httpx_get_with_retry,
)
from sde_crawler.captcha import is_challenge_page
from sde_crawler.console import JobLog
from sde_crawler.defaults import (
    DEFAULT_CHECKPOINT_PAGES,
    DEFAULT_CHECKPOINT_SECONDS,
    DEFAULT_CONCURRENT_REQUESTS,
    DEFAULT_DELAY,
    DEFAULT_DELAY_BEFORE_RETURN_HTML,
    DEFAULT_FETCH_BUDGET_FACTOR,
    DEFAULT_HOST_FAIL_LIMIT,
    DEFAULT_HTTP_CONNECT_TIMEOUT,
    DEFAULT_HUB_OVERVIEW_ONLY,
    DEFAULT_INCLUDE_SUBDOMAINS,
    DEFAULT_MAX_LABEL_SIBLING_HOSTS,
    DEFAULT_MAX_PAGES,
    DEFAULT_RATE_JAIL_PROBE,
    DEFAULT_RATE_LIMIT_DELAY,
    DEFAULT_RATE_LIMIT_MIN_FAILURES,
    DEFAULT_RATE_LIMIT_SHARE,
    DEFAULT_RATE_LIMIT_TRIGGER,
    DEFAULT_RETRY_URL_TIMEOUT,
    DEFAULT_SEED_SUBDOMAINS,
    DEFAULT_SKIP_API_DUMPS,
    DEFAULT_URL_TIMEOUT,
    DEFAULT_WAIT_FOR_BODY_TEXT,
    DEFAULT_WAIT_FOR_TIMEOUT_MS,
    UNLIMITED_DEPTH,
    UNLIMITED_MAX_PAGES_SENTINEL,
)
from sde_crawler.documents import DocumentLog, write_json_array
from sde_crawler.extract import (
    extract_embedded_state,
    extract_page,
    file_title,
    html_store_content_type,
    office_full_text,
    path_kind,
    pdf_full_text,
    response_kind,
)
from sde_crawler.failures import FailureLog
from sde_crawler.http_bfs import HttpLinkMergeBFS
from sde_crawler.discover import resolve_discover
from sde_crawler.retry import load_document_urls, load_retry_urls
from sde_crawler.robots import RobotsAccountant
from sde_crawler.scope import (
    ApiDumpFilter,
    AssetFilter,
    FeedFilter,
    FtpFilter,
    JunkUrlFilter,
    RobotsObeyFilter,
    SEED_PATH_EXPAND_SKIP_HOSTS,
    SameSiteFilter,
    apex_host,
    canonicalize_url,
    is_api_dump_url,
    is_feed_url,
    normalize_seed,
    path_matches_prefixes,
)

logger = logging.getLogger(__name__)

# Browser-like UA for sites that soft-block datacenter/bot agents (e.g. Task Book on EC2).
DEFAULT_BROWSER_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"
)

def _as_bool(value: Any, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in {"1", "true", "yes", "y", "on"}


def _failure_reason(status: int | None) -> str:
    if status == 404:
        return "http_404"
    if status == 403:
        return "http_403"
    if status in {401, 407}:
        return "http_auth"
    if status in {429, 503}:
        return "http_rate_limit"
    if status is not None and status >= 400:
        return f"http_{status}"
    return "crawl_unsuccessful"


def _safe_extract_page(html, metadata=None) -> tuple[str, str]:
    """One bad page must not abort the job (lxml ParserRejectedMarkup)."""
    try:
        return extract_page(html, metadata)
    except Exception:
        return "", ""


def _safe_embedded_state(html) -> str:
    try:
        return extract_embedded_state(html)
    except Exception:
        return ""


def _content_type_from_meta(meta: dict | None) -> str:
    if not meta:
        return ""
    for key in ("content_type", "content-type"):
        val = meta.get(key)
        if val:
            return str(val)
    headers = meta.get("headers")
    if isinstance(headers, dict):
        return str(headers.get("content-type") or headers.get("Content-Type") or "")
    return ""


class SeedCrawler:
    """Same-site BFS or URL-list crawl: HTML via Chromium; PDF/plain via HTTP."""

    def __init__(self, config: dict):
        urls = config.get("urls") or None
        seed = config.get("seed")
        discover = str(config.get("discover") or "").strip() or None
        if not seed and not urls:
            raise ValueError("Config must include a 'seed' URL or a 'urls' list")

        self.urls: list[str] | None = list(urls) if urls else None
        if seed:
            self.seed = normalize_seed(seed)
        else:
            self.seed = self.urls[0]
        self.apex = apex_host(self.seed)
        # Optional job hook only — the default seed path does not need it.
        self.discover = discover

        raw_max = config.get("max_pages", DEFAULT_MAX_PAGES)
        if raw_max is None or (
            isinstance(raw_max, str)
            and str(raw_max).strip().lower() in {"", "none", "unlimited", "inf"}
        ):
            self.max_pages = None  # uncapped
        else:
            n = int(raw_max)
            if n <= 0:
                self.max_pages = None  # 0 / negative = uncapped
            else:
                self.max_pages = n

        depth = config.get("depth_limit", None)
        if depth is None or depth == "" or str(depth).strip().lower() in {"none", "unlimited", "inf"}:
            self.depth_limit = UNLIMITED_DEPTH
            self.depth_unlimited = True
        else:
            self.depth_limit = int(depth)
            self.depth_unlimited = False
            if self.depth_limit < 0:
                raise ValueError("depth_limit must be >= 0")

        self.delay = float(config.get("delay", DEFAULT_DELAY))
        self.concurrent_requests = max(
            1, int(config.get("concurrent_requests", DEFAULT_CONCURRENT_REQUESTS))
        )
        self.include_subdomains = _as_bool(
            config.get("include_subdomains"), DEFAULT_INCLUDE_SUBDOMAINS
        )
        self.seed_subdomains = _as_bool(
            config.get("seed_subdomains"), DEFAULT_SEED_SUBDOMAINS
        )
        self.allow_label_siblings = _as_bool(config.get("allow_label_siblings"), False)
        self.max_label_sibling_hosts = int(
            config.get("max_label_sibling_hosts", DEFAULT_MAX_LABEL_SIBLING_HOSTS)
        )
        if not self.allow_label_siblings:
            self.max_label_sibling_hosts = 0
        self.sibling_hosts: list[str] = []
        self.path_prefixes = self._resolve_path_prefixes(config)
        # Path pin is host+prefix only — do not also walk *.github.com / label siblings.
        if self.path_prefixes:
            self.include_subdomains = False
            self.seed_subdomains = False
            self.allow_label_siblings = False
            self.max_label_sibling_hosts = 0
        self.hub_overview_only = _as_bool(
            config.get("hub_overview_only"), DEFAULT_HUB_OVERVIEW_ONLY
        )
        self.obey_robots = _as_bool(config.get("obey_robots"), False)
        self.verbose = _as_bool(config.get("verbose"), False)
        self.url_timeout = float(config.get("url_timeout", DEFAULT_URL_TIMEOUT))
        if self.url_timeout <= 0:
            raise ValueError("url_timeout must be > 0")
        self.retry_failures = _as_bool(config.get("retry_failures"), False)
        self.retry_url_timeout = float(config.get("retry_url_timeout", DEFAULT_RETRY_URL_TIMEOUT))
        if self.retry_url_timeout <= 0:
            raise ValueError("retry_url_timeout must be > 0")

        extra = config.get("extra_hosts") or []
        if isinstance(extra, str):
            extra = [extra]
        # Job extras plus seed-admitted subdomain hosts (frozen after the seed page).
        self.extra_hosts = [str(h).strip().lower() for h in extra if str(h).strip()]
        self._seed_hosts_admitted = False
        extra_urls = config.get("extra_urls") or []
        if isinstance(extra_urls, str):
            extra_urls = [extra_urls]
        self._job_extra_urls: list[str] = []
        seed_host = urlparse(self.seed).netloc.lower()
        for raw in extra_urls:
            try:
                canon = canonicalize_url(normalize_seed(str(raw)))
            except ValueError:
                continue
            if not canon or canon in self._job_extra_urls:
                continue
            self._job_extra_urls.append(canon)
            host = urlparse(canon).netloc.lower()
            if host and host != seed_host and host not in self.extra_hosts:
                self.extra_hosts.append(host)
        # Merge SSR HTML hrefs into Playwright discovery (fixes web-component nav loss).
        self.http_link_merge = _as_bool(config.get("http_link_merge"), True)
        # Skip Drupal/WordPress /feed RSS endpoints from discovery + storage.
        self.skip_feeds = _as_bool(config.get("skip_feeds"), True)
        # Skip WordPress /wp-json/... REST dumps (not curated docs).
        # /api/... paths are allowed (docs often live under /api/doc, etc.).
        self.skip_api_dumps = _as_bool(config.get("skip_api_dumps"), DEFAULT_SKIP_API_DUMPS)
        # Fail the job if BFS saved zero documents (empty/bot-block).
        self.require_documents = _as_bool(config.get("require_documents"), True)
        # Opt-in skip-browser. Default is Playwright + automatic HTTP fallback.
        # Also flipped on automatically when a job trips into rate-limit polite mode.
        self.prefer_http = _as_bool(config.get("prefer_http"), False)

        self.wait_for = config.get("wait_for", DEFAULT_WAIT_FOR_BODY_TEXT)
        wait_ms = config.get("wait_for_timeout", DEFAULT_WAIT_FOR_TIMEOUT_MS)
        self.wait_for_timeout = int(wait_ms) if wait_ms is not None else None
        self.delay_before_return_html = float(
            config.get("delay_before_return_html", DEFAULT_DELAY_BEFORE_RETURN_HTML)
        )
        self.user_agent = str(config.get("user_agent") or DEFAULT_BROWSER_UA)
        self.host_fail_limit = max(
            1, int(config.get("host_fail_limit", DEFAULT_HOST_FAIL_LIMIT))
        )
        # Polite mode is off by default; trips on after a cluster of 429/503
        # failures, or when the job opts in via rate_limit_polite (reruns).
        self.rate_limit_trigger = max(
            1, int(config.get("rate_limit_trigger", DEFAULT_RATE_LIMIT_TRIGGER))
        )
        self.rate_limit_delay = float(
            config.get("rate_limit_delay", DEFAULT_RATE_LIMIT_DELAY)
        )
        if self.rate_limit_delay <= 0:
            raise ValueError("rate_limit_delay must be > 0")
        self._rate_limit_mode = False
        self._rate_limit_streak = 0
        self._rate_limit_seen = 0
        self.rate_jail_probe = max(
            1, int(config.get("rate_jail_probe", DEFAULT_RATE_JAIL_PROBE))
        )
        self._jail_streak = 0
        self._rate_jailed = False
        self._sitemap_urls: list[str] = []
        self._seed_extra_urls: list[str] = list(self._job_extra_urls)
        self._seed_extra_prefixes: list[str] = []
        self._seed_page_scoped = False
        self._host_fails: dict[str, int] = {}
        self._host_cooled: set[str] = set()
        self._seed_canon = canonicalize_url(self.seed)

        self.output_path = Path(config.get("output", "output/documents.jsonl"))
        self.failures_log = Path(config.get("failures_log", "logs/failures.jsonl"))
        self.collection_id = str(config.get("collection_id") or "collection")
        base = config.get("crawl4ai_base")
        self.crawl4ai_base = Path(base) if base else Path.cwd() / ".crawl4ai_runtime" / self.collection_id

        self.robots = RobotsAccountant()
        self.failures = FailureLog(self.failures_log)
        log_file = config.get("job_log_file")
        self.joblog = JobLog(verbose=self.verbose, file=log_file)
        self.docs = DocumentLog(
            self.output_path,
            bucket=config.get("s3_bucket") or None,
            s3_key=config.get("s3_documents_key") or None,
            checkpoint_pages=int(config.get("checkpoint_pages", DEFAULT_CHECKPOINT_PAGES)),
            checkpoint_seconds=float(config.get("checkpoint_seconds", DEFAULT_CHECKPOINT_SECONDS)),
            on_checkpoint=lambda n, uri: self.joblog.checkpoint(documents=n, uri=uri),
        )
        self.joblog.docs = self.docs
        self.joblog.failures = self.failures
        self._http: httpx.AsyncClient | None = None
        self._browser: AsyncWebCrawler | None = None
        self._seen_urls: set[str] = set()
        self._site_filter: SameSiteFilter | None = None
        if _as_bool(config.get("rate_limit_polite"), False):
            self._enter_rate_limit_mode(reason="job rate_limit_polite")

    def _resolve_path_prefixes(self, config: dict) -> list[str]:
        from sde_crawler.scope import resolve_path_prefixes

        if config.get("pin_path") is False:
            return []
        raw = config.get("path_prefixes")
        if isinstance(raw, list) and len(raw) == 0 and "path_prefixes" in config:
            return []
        configured: list[str] | None
        if raw is None:
            configured = None
        elif isinstance(raw, str):
            configured = [raw]
        else:
            configured = [str(x) for x in raw if str(x).strip()]
        return resolve_path_prefixes(self.seed, configured)

    def _scope_kwargs(self) -> dict:
        return {
            "include_subdomains": self.include_subdomains,
            "extra_hosts": self.extra_hosts,
            "extra_urls": self._seed_extra_urls,
            "extra_prefixes": self._seed_extra_prefixes,
            "allow_label_siblings": self.allow_label_siblings,
            "path_prefixes": self.path_prefixes,
            "sibling_hosts": self.sibling_hosts,
            "max_label_sibling_hosts": self.max_label_sibling_hosts,
            "hub_overview_only": self.hub_overview_only,
        }

    def _build_filter_chain(self) -> FilterChain:
        self._site_filter = SameSiteFilter(
            self.apex,
            include_subdomains=self.include_subdomains,
            extra_hosts=self.extra_hosts,
            extra_urls=self._seed_extra_urls,
            extra_prefixes=self._seed_extra_prefixes,
            allow_label_siblings=self.allow_label_siblings,
            path_prefixes=self.path_prefixes,
            sibling_hosts=self.sibling_hosts,
            max_label_sibling_hosts=self.max_label_sibling_hosts,
            hub_overview_only=self.hub_overview_only,
            on_sibling_admit=self._note_sibling_admit,
        )
        filters: list = [
            JunkUrlFilter(),
            self._site_filter,
            FtpFilter(),
            AssetFilter(),
        ]
        if self.skip_feeds:
            filters.append(FeedFilter())
        if self.skip_api_dumps:
            filters.append(ApiDumpFilter())
        if self.obey_robots:
            filters.append(RobotsObeyFilter(self.robots.would_disallow))
        return FilterChain(filters)

    def _expand_scope_host(self, host: str, *, reason: str) -> None:
        """v3 does not grow the host set from redirects or in-graph discovery."""
        return

    def _note_sibling_admit(self, host: str) -> None:
        cap = self.max_label_sibling_hosts
        cap_s = "unlimited" if cap < 0 else str(cap)
        self.joblog.note(
            f"  scope +{host} (label sibling {len(self.sibling_hosts)}/{cap_s})"
        )

    def _scope_allows_cross_links(self) -> bool:
        # Crawl4AI drops "external" hrefs before our filter unless include_external.
        return (
            bool(self.extra_hosts)
            or bool(self._seed_extra_urls)
            or self.include_subdomains
            or self.seed_subdomains
            or self.allow_label_siblings
        )

    def _hrefs_from_result(self, result: Any) -> list[str]:
        hrefs: list[str] = []
        links = getattr(result, "links", None) or {}
        if not isinstance(links, dict):
            return hrefs
        for bucket in ("internal", "external"):
            for item in links.get(bucket) or []:
                href = item.get("href") if isinstance(item, dict) else getattr(item, "href", None)
                if href:
                    hrefs.append(str(href))
        return hrefs

    def _on_seed_page(self, result: Any) -> None:
        self._admit_seed_page_paths(result)
        self._admit_seed_hosts_from_result(result)

    def _admit_seed_page_paths(self, result: Any) -> None:
        """Keep same-host seed-page links that leave the prefix (PBS /resource/).

        Skipped on github.com / huggingface.co: their seed pages link site chrome
        (/trending, /marketplace, …). Promoting those as extra prefixes walks the
        whole hub. Org pin alone still covers every repo under the seeded org.
        """
        if self._seed_page_scoped or not self.path_prefixes:
            self._seed_page_scoped = True
            return
        if self.apex in SEED_PATH_EXPAND_SKIP_HOSTS:
            self._seed_page_scoped = True
            self.joblog.note(
                f"  scope     hub pin only ({self.apex}; no seed-page path expand)"
            )
            return
        from sde_crawler.scope import first_content_prefix, seed_page_href_allowed

        added_urls = 0
        added_prefs = 0
        for href in self._hrefs_from_result(result):
            if not seed_page_href_allowed(href, self.apex, self.path_prefixes):
                continue
            try:
                canon = canonicalize_url(href)
            except ValueError:
                continue
            if canon not in self._seed_extra_urls:
                self._seed_extra_urls.append(canon)
                added_urls += 1
            if path_matches_prefixes(href, self.path_prefixes):
                continue
            pref = first_content_prefix(href)
            if pref and pref not in self._seed_extra_prefixes:
                self._seed_extra_prefixes.append(pref)
                added_prefs += 1
                self.joblog.note(f"  scope +{pref} (seed-page path)")
        self._seed_page_scoped = True
        if added_urls:
            self.joblog.note(f"  scope +{added_urls} seed-page link(s) off/on prefix")
        elif added_prefs == 0:
            self.joblog.note("  scope     seed path only (no extra seed-page paths)")

    def _admit_seed_hosts_from_result(self, result: Any) -> None:
        """No-op unless seed_subdomains is on. Then admit seed-page *.apex hosts once."""
        if self._seed_hosts_admitted or not self.seed_subdomains or self.path_prefixes:
            self._seed_hosts_admitted = True
            return
        from sde_crawler.scope import seed_subdomain_hosts

        added = 0
        for host in seed_subdomain_hosts(self._hrefs_from_result(result), self.apex):
            if host == self.apex or host in self.extra_hosts:
                continue
            self.extra_hosts.append(host)
            if self._site_filter is not None:
                self._site_filter.allow_host(host)
            self.joblog.note(f"  scope +{host} (seed subdomain)")
            added += 1
        self._seed_hosts_admitted = True
        if added == 0:
            self.joblog.note("  scope     seed host only (no seed subdomains)")

    def _host_key(self, url: str) -> str:
        return urlparse(url).netloc.lower()

    def _host_is_cooled(self, url: str) -> bool:
        host = self._host_key(url)
        return bool(host) and host in self._host_cooled

    def _note_host_ok(self, url: str) -> None:
        host = self._host_key(url)
        if host:
            self._host_fails[host] = 0
        self._rate_limit_streak = 0
        # A 200 after polite mode means the window recovered — keep going.
        self._jail_streak = 0

    def _enter_rate_limit_mode(self, *, reason: str) -> None:
        """Slow down this job only — leave healthy collections alone."""
        if self._rate_limit_mode:
            return
        self._rate_limit_mode = True
        self.prefer_http = True
        self.concurrent_requests = 1
        if self.delay < self.rate_limit_delay:
            self.delay = self.rate_limit_delay
        # Probe starts after the trip. The 429s that opened polite do not
        # count toward the jail — those were the meter, not the ban.
        self._jail_streak = 0
        self.joblog.note(
            f"  rate-limit polite  {reason}  "
            f"(http-only, delay={self.delay}s, concurrency=1; "
            f"stop if next {self.rate_jail_probe} stay blocked)"
        )

    def _enter_rate_jail(self, *, reason: str) -> None:
        """Polite mode did not bring 200s back — IP/window is still blocked."""
        if self._rate_jailed:
            return
        self._rate_jailed = True
        self.joblog.note(
            f"  rate-limit jail  {reason}  "
            "stopping this job (docs kept). Do not rerun on this IP yet."
        )

    def _is_meter_reason(self, reason: str) -> bool:
        # 409 is Task Book's app throttle, not CloudFront. 403 is a wall —
        # it must not open polite mode (slowing does not un-ban a WAF).
        return reason in {"http_rate_limit", "http_429", "http_503", "http_409"}

    def _is_jail_reason(self, reason: str) -> bool:
        return self._is_meter_reason(reason) or reason == "http_403" or reason.startswith(
            "challenge"
        )

    def _note_jail_signal(self, url: str, reason: str) -> None:
        if not self._rate_limit_mode or self._rate_jailed:
            return
        if not self._is_jail_reason(reason):
            return
        self._jail_streak += 1
        if self._jail_streak >= self.rate_jail_probe:
            host = self._host_key(url) or url
            self._enter_rate_jail(
                reason=f"{self._jail_streak} blocked after polite on {host}"
            )

    def _note_host_fail(self, url: str, reason: str) -> None:
        host = self._host_key(url)
        if not host:
            return
        # Connect drops / empty 408s are retried per URL. Do not freeze the
        # whole host — that is how UAVSAR workshops and My NASA Data basic-pages
        # stopped feeding BFS. One challenge page must not cool the host either
        # (Cosmic DS Artemis Turnstile killed the rest of /projects/). Count
        # toward host_fail_limit, same as other hard fails. Rate limits enter
        # polite mode (slow + HTTP-only) instead of cooling the host off.
        if reason.startswith("challenge"):
            n = self._host_fails.get(host, 0) + 1
            self._host_fails[host] = n
            if n >= self.host_fail_limit and host not in self._host_cooled:
                self._host_cooled.add(host)
                self.joblog.note(f"  cool      {host} (challenge x{n})")
            self._note_jail_signal(url, reason)
            return
        if self._is_meter_reason(reason):
            already_polite = self._rate_limit_mode
            self._rate_limit_seen += 1
            self._rate_limit_streak += 1
            if self._rate_limit_streak >= self.rate_limit_trigger:
                self._enter_rate_limit_mode(
                    reason=f"{self._rate_limit_streak} recent rate-limits on {host}"
                )
            # Never cool a host solely for 429/503/409 — that abandons a meter.
            self._host_fails[host] = 0
            # Jail probe is only the URLs after polite is already on.
            if already_polite:
                self._note_jail_signal(url, reason)
            return
        if reason == "http_403":
            # WAF 403 does not trip polite (that would be theater). If we are
            # already polite and 403s keep coming, the probe treats it as jail.
            self._note_jail_signal(url, reason)

    async def _rate_limit_pause(self, url: str = "") -> None:
        """Extra pacing after polite mode trips; no-op for healthy jobs."""
        if not self._rate_limit_mode or self.delay <= 0:
            return
        await asyncio.sleep(self.delay)

    def _page_timeout_ms(self) -> int:
        budget = int(self.url_timeout * 1000)
        return max(5_000, min(60_000, budget - 5_000))

    def _browser_config(self) -> BrowserConfig:
        return BrowserConfig(
            headless=True,
            verbose=False,
            user_agent=self.user_agent,
        )

    async def _http_get(self, url: str):
        """GET with connect/backoff retries (UAVSAR / My NASA Data drop :443)."""
        assert self._http is not None
        await self._rate_limit_pause(url)
        return await httpx_get_with_retry(self._http, url)

    async def _fetch_html_http(self, url: str) -> tuple[str, str] | None:
        """Raw HTML for link merge (SSR nav). Follows redirects; returns (final_url, html)."""
        if self._http is None:
            return None
        try:
            resp = await self._http_get(url)
            if resp.status_code >= 400:
                return None
            ctype = (resp.headers.get("content-type") or "").lower()
            if "html" not in ctype and "text/" not in ctype and ctype:
                return None
            return str(resp.url), resp.text
        except Exception:
            logger.debug("http html fetch failed for %s", url, exc_info=True)
            return None

    async def _extra_seed_hrefs(self, url: str) -> list[str]:
        try:
            if canonicalize_url(url) != self._seed_canon:
                return []
        except ValueError:
            return []
        return list(self._sitemap_urls) + list(self._seed_extra_urls)

    async def _collect_thin_seed_docs(self) -> None:
        """v3: off-host seed docs are out of scope."""
        return

    async def _collect_sitemap_urls(self) -> None:
        """v3: sitemap inject is out of scope. Discovery is seed HTML + BFS only."""
        return

    def _playwright_crawler(self) -> AsyncWebCrawler:
        browser_cfg = self._browser_config()
        return AsyncWebCrawler(
            crawler_strategy=AdaptiveCrawlerStrategy(
                browser_config=browser_cfg,
                fetch_timeout=self.url_timeout,
                should_skip=self._host_is_cooled,
                prefer_http=lambda: self.prefer_http,
                before_fetch=self._rate_limit_pause,
            ),
            config=browser_cfg,
            base_directory=str(self.crawl4ai_base),
            thread_safe=True,
        )

    def _http_crawler(self) -> AsyncWebCrawler:
        return AsyncWebCrawler(
            crawler_strategy=http_strategy(
                user_agent=self.user_agent,
                max_connections=max(4, self.concurrent_requests),
            ),
            config=self._browser_config(),
            base_directory=str(self.crawl4ai_base),
            thread_safe=True,
        )

    def _run_config_kwargs(self) -> dict[str, Any]:
        kwargs: dict[str, Any] = {
            "cache_mode": CacheMode.BYPASS,
            "wait_until": "domcontentloaded",
            "page_timeout": self._page_timeout_ms(),
            "delay_before_return_html": self.delay_before_return_html,
            "max_range": 0.0,
            "check_robots_txt": self.obey_robots,
            "stream": True,
            "verbose": False,
        }
        if self.wait_for:
            kwargs["wait_for"] = self.wait_for
        if self.wait_for_timeout is not None:
            kwargs["wait_for_timeout"] = self.wait_for_timeout
        return kwargs

    def _build_run_config(self) -> CrawlerRunConfig:
        # Keep cross-host hrefs so SameSiteFilter can accept subdomains / siblings / extras.
        allow_cross = self._scope_allows_cross_links()
        extra_urls = list(self._sitemap_urls) + list(self._seed_extra_urls)
        allow_cross = allow_cross or bool(extra_urls)
        bfs_pages = (
            self.max_pages + 1
            if self.max_pages is not None
            else UNLIMITED_MAX_PAGES_SENTINEL
        )
        max_fetches = (
            self.max_pages * DEFAULT_FETCH_BUDGET_FACTOR
            if self.max_pages is not None
            else None
        )
        strategy = HttpLinkMergeBFS(
            max_depth=self.depth_limit,
            include_external=allow_cross,
            max_pages=bfs_pages,
            filter_chain=self._build_filter_chain(),
            fetch_html=self._fetch_html_http,
            http_link_merge=self.http_link_merge,
            skip_api_dumps=self.skip_api_dumps,
            extra_hrefs=self._extra_seed_hrefs,
            on_seed_links=self._on_seed_page,
            skip_url=self._host_is_cooled,
            max_fetches=max_fetches,
        )
        return CrawlerRunConfig(
            deep_crawl_strategy=strategy,
            mean_delay=self.delay,
            semaphore_count=self.concurrent_requests,
            exclude_external_links=not allow_cross,
            **self._run_config_kwargs(),
        )

    async def _bootstrap_seed_redirect_scope(self) -> None:
        """v3: redirects do not enlarge the admitted-host set."""
        return

    def _build_single_page_config(self) -> CrawlerRunConfig:
        return CrawlerRunConfig(
            mean_delay=0.0,
            semaphore_count=1,
            exclude_external_links=False,
            **self._run_config_kwargs(),
        )

    def _at_cap(self) -> bool:
        if self._rate_jailed:
            return True
        if self.max_pages is None:
            return False
        return self.docs.count >= self.max_pages

    def _log_timeout(self, url: str, detail: str = "") -> None:
        if not url:
            self.joblog.note(f"  waiting: no stream result within {self.url_timeout:.0f}s, continuing...")
            return
        reason_detail = detail or f"exceeded {self.url_timeout:.0f}s"
        self._record_failure(
            url=url,
            reason="url_timeout",
            detail=reason_detail,
            log_status="timeout",
        )

    def _record_failure(
        self,
        *,
        url: str,
        reason: str,
        detail: str = "",
        title: str = "",
        status: int | None = None,
        log_status: str | None = None,
        depth: int | None = None,
    ) -> None:
        if log_status is None:
            if reason == "url_timeout":
                log_status = "timeout"
            elif reason == "empty_extract":
                log_status = "empty"
            elif reason == "skipped_type":
                log_status = "skip"
            elif reason.startswith("challenge"):
                log_status = "challenge"
            else:
                log_status = "fail"
        self.failures.write(
            url=url,
            reason=reason,
            detail=detail,
            title=title,
            status=status,
        )
        self.joblog.page(
            status=log_status,
            url=url or "(unknown)",
            depth=depth,
            detail=detail or reason,
            max_pages=self.max_pages,
        )
        if url:
            self._note_host_fail(url, reason)

    def _emit_document(
        self,
        *,
        url: str,
        title: str,
        full_text: str,
        content_type: str,
        depth: int | None,
        status_label: str = "ok",
        detail: str = "",
    ) -> None:
        if self._at_cap():
            return
        try:
            canon = canonicalize_url(url)
        except ValueError:
            logger.warning("skip unparseable document url %s", url)
            return
        if canon in self._seen_urls:
            return
        self._seen_urls.add(canon)
        self.robots.note_crawl(canon)
        self.docs.write(
            {
                "url": canon,
                "title": title or canon,
                "full_text": full_text,
                "content_type": content_type,
                "seed": self.seed,
                "host": urlparse(canon).netloc.lower(),
                "depth": depth if depth is not None else 0,
            }
        )
        self.joblog.page(
            status=status_label,
            url=canon,
            depth=depth,
            detail=detail,
            max_pages=self.max_pages,
        )
        self._note_host_ok(canon)

    def _skip_if_not_html_document(
        self,
        url: str,
        content_type: str,
        body: bytes,
        depth: int | None,
    ) -> bool:
        """Return True when the response must not be stored as an HTML document."""
        rk = response_kind(url, content_type, body)
        if rk == "html":
            return False
        self._record_failure(
            url=url,
            reason="skipped_type",
            detail=f"payload_kind={rk}",
            depth=depth,
            log_status="skip",
        )
        return True

    async def _download_bytes(self, url: str) -> tuple[bytes, str, int]:
        resp = await self._http_get(url)
        ctype = resp.headers.get("content-type", "")
        return resp.content, ctype, resp.status_code

    async def _emit_file(self, url: str, depth: int | None, preferred_kind: str) -> None:
        """Download PDF/Office file and extract text."""
        if self._at_cap():
            return
        if self.obey_robots and self.robots.would_disallow(url):
            return

        try:
            body, ctype, status = await self._download_bytes(url)
        except Exception as exc:
            self._record_failure(
                url=url,
                reason="download_error",
                detail=repr(exc),
                depth=depth,
            )
            return

        if status >= 400:
            reason = _failure_reason(status)
            self._record_failure(
                url=url,
                reason=reason,
                detail=f"HTTP {status}",
                status=status,
                depth=depth,
            )
            return

        kind = response_kind(url, ctype, body)
        if kind == "skip":
            return

        try:
            if kind == "pdf" or preferred_kind == "pdf":
                text = pdf_full_text(body)
                content_type = "application/pdf"
                label = "pdf"
            elif kind == "office" or preferred_kind == "office":
                text = office_full_text(body)
                content_type = (ctype.split(";")[0].strip() or "application/octet-stream")
                label = "office"
            else:
                return
        except Exception as exc:
            self._record_failure(
                url=url,
                reason="extract_error",
                detail=repr(exc),
                depth=depth,
            )
            return

        if not text:
            self._record_failure(
                url=url,
                reason="empty_extract",
                detail=f"kind={kind or preferred_kind}",
                depth=depth,
                log_status="empty",
            )
            return

        self._emit_document(
            url=url,
            title=file_title(url),
            full_text=text,
            content_type=content_type,
            depth=depth,
            status_label=label,
        )

    async def _emit_html_http(self, url: str, depth: int | None = 0) -> bool:
        """Fetch HTML over HTTP and extract text (no Playwright). Returns True if saved."""
        if self._at_cap() or self._http is None:
            return False
        if self.obey_robots and self.robots.would_disallow(url):
            return False
        try:
            resp = await self._http_get(url)
        except Exception as exc:
            self._record_failure(
                url=url,
                reason="download_error",
                detail=f"http_html {exc!r}",
                depth=depth,
            )
            return False
        if resp.status_code >= 400:
            self._record_failure(
                url=url,
                reason=_failure_reason(resp.status_code),
                detail=f"HTTP {resp.status_code}",
                status=resp.status_code,
                depth=depth,
            )
            return False
        html = resp.text or ""
        if len(html) < 200:
            return False
        title, full_text = _safe_extract_page(html, {"title": ""})
        challenged, _ = is_challenge_page(title, html)
        if challenged:
            return False
        api_title, api_text, api_ctype = await self._same_origin_api_text(url)
        if api_text and len(api_text) > len(full_text or "") + 80:
            self._emit_document(
                url=str(resp.url) or url,
                title=api_title or title or file_title(url),
                full_text=api_text,
                content_type=api_ctype,
                depth=depth if depth is not None else 0,
                status_label="ok",
                detail="http_api",
            )
            return True
        if not full_text or len(full_text) < 40:
            return False
        if self._skip_if_not_html_document(
            url, resp.headers.get("content-type", ""), resp.content, depth
        ):
            return False
        if not title:
            title = file_title(str(resp.url) or url)
        self._emit_document(
            url=str(resp.url) or url,
            title=title or file_title(url),
            full_text=full_text,
            content_type=html_store_content_type(resp.headers.get("content-type", "")),
            depth=depth if depth is not None else 0,
            status_label="ok",
            detail="http_html",
        )
        return True

    async def _same_origin_api_text(self, url: str) -> tuple[str, str, str]:
        """JSON/CSV /api twins are outside the include list."""
        return "", "", ""

    async def _emit_same_origin_api(self, url: str, depth: int | None) -> bool:
        """If the page is a SPA shell, try generic /api + path (and .json) twins."""
        if self._at_cap():
            return False
        title, text, ctype = await self._same_origin_api_text(url)
        if not text:
            return False
        self._emit_document(
            url=url,
            title=title or file_title(url),
            full_text=text,
            content_type=ctype or "application/json",
            depth=depth if depth is not None else 0,
            status_label="ok",
            detail="http_api",
        )
        return True

    async def _process_result(self, result) -> None:
        url = result.url or ""
        status = result.status_code
        html = result.html or result.cleaned_html or ""
        meta = result.metadata or {}
        depth = meta.get("depth")
        kind = path_kind(url)

        if self.skip_feeds and is_feed_url(url):
            self._record_failure(
                url=url,
                reason="skipped_type",
                detail="rss/atom feed endpoint",
                depth=depth,
                log_status="skip",
            )
            return

        if self.skip_api_dumps and is_api_dump_url(url):
            self._record_failure(
                url=url,
                reason="skipped_type",
                detail="api dump endpoint",
                depth=depth,
                log_status="skip",
            )
            return

        if kind in {"pdf", "office"}:
            await self._emit_file(url, depth, preferred_kind=kind)
            return

        if not result.success:
            try:
                body, ctype, http_status = await self._download_bytes(url)
                rk = response_kind(url, ctype, body)
                if rk in {"pdf", "office"} and http_status < 400:
                    await self._emit_file(url, depth, preferred_kind=rk)
                    return
            except Exception:
                pass
            if await self._emit_html_http(url, depth):
                return
            if await self._emit_same_origin_api(url, depth):
                return
            title, _ = _safe_extract_page(html, meta)
            reason = _failure_reason(status)
            self._record_failure(
                url=url,
                reason=reason,
                detail=result.error_message or "",
                title=title,
                status=status,
                depth=depth,
            )
            return

        title, full_text = _safe_extract_page(html, meta)

        challenged, challenge_reason = is_challenge_page(title, html)
        if challenged:
            # Browser interstitial is not a bypass target. Plain HTTP often
            # still returns the public page the SME sees — try that first.
            if await self._emit_html_http(url, depth):
                return
            self._record_failure(
                url=url,
                reason=challenge_reason,
                detail="Challenge page skipped",
                title=title,
                status=status,
                depth=depth,
                log_status="challenge",
            )
            return

        if not full_text or len(full_text) < 40:
            embedded = _safe_embedded_state(html)
            if embedded:
                full_text = embedded
                title = title or file_title(url)
            elif await self._emit_html_http(url, depth):
                return
            elif await self._emit_same_origin_api(url, depth):
                return
            else:
                self._record_failure(
                    url=url,
                    reason="empty_extract",
                    detail="No visible body text",
                    title=title,
                    status=status,
                    depth=depth,
                    log_status="empty",
                )
                return

        api_title, api_text, api_ctype = await self._same_origin_api_text(url)
        if api_text and len(api_text) > len(full_text) + 80:
            self._emit_document(
                url=url,
                title=api_title or title or url,
                full_text=api_text,
                content_type=api_ctype or "application/json",
                depth=depth,
                status_label="ok",
                detail="http_api",
            )
            return

        body_bytes = html.encode("utf-8", errors="replace")
        ctype_hdr = _content_type_from_meta(meta)
        if self._skip_if_not_html_document(url, ctype_hdr, body_bytes, depth):
            return

        self._emit_document(
            url=url,
            title=title or url,
            full_text=full_text,
            content_type=html_store_content_type(ctype_hdr),
            depth=depth,
            status_label="ok",
        )

    async def _consume_results(self, results, *, budget: bool = True) -> None:
        if results is None:
            return

        # Per-page processing budget only. Never wrap deep-crawl __anext__ in
        # wait_for(url_timeout): canceling __anext__ aborts Crawl4AI's BFS
        # generator and ends the crawl early (seen as "waiting: no stream
        # result… Done" after a handful of pages — a regression vs uncapped BFS).
        timeout = self.url_timeout if budget else None

        async def _process(result):
            if timeout is None:
                await self._process_result(result)
                return
            await asyncio.wait_for(self._process_result(result), timeout=timeout)

        if hasattr(results, "__aiter__"):
            aiter = results.__aiter__()
            first = True
            try:
                while True:
                    try:
                        # First page only: if Playwright never returns, fall
                        # through so HTTP BFS can run. Later pages stay uncapped
                        # so we do not abort a healthy Crawl4AI BFS generator.
                        if first:
                            result = await asyncio.wait_for(
                                aiter.__anext__(), timeout=self.url_timeout
                            )
                            first = False
                        else:
                            result = await aiter.__anext__()
                    except StopAsyncIteration:
                        break
                    except asyncio.TimeoutError:
                        self._log_timeout(self.seed, "first fetch")
                        break
                    try:
                        await _process(result)
                    except asyncio.TimeoutError:
                        self._log_timeout(getattr(result, "url", "") or "", "fetch/extract")
                    finally:
                        # Drop page bodies so Crawl4AI + our cache do not stack HTML.
                        if result is not None:
                            result.html = ""
                            if hasattr(result, "cleaned_html"):
                                result.cleaned_html = ""
                    if self._at_cap():
                        break
            finally:
                # Crawl4AI deep-crawl uses a process-wide ContextVar stack. Leaving an
                # open async generator skips its finally and disables deep crawl for
                # every later job in this process.
                aclose = getattr(aiter, "aclose", None) or getattr(results, "aclose", None)
                if aclose is not None:
                    try:
                        await aclose()
                    except Exception:
                        logger.debug("async generator aclose failed", exc_info=True)
                self._reset_deep_crawl_ctx()
            return
        if isinstance(results, (list, tuple)):
            for result in results:
                try:
                    await _process(result)
                except asyncio.TimeoutError:
                    self._log_timeout(getattr(result, "url", "") or "", "fetch/extract")
                if self._at_cap():
                    break
            return
        try:
            for result in results:
                try:
                    await _process(result)
                except asyncio.TimeoutError:
                    self._log_timeout(getattr(result, "url", "") or "", "fetch/extract")
                if self._at_cap():
                    break
        except TypeError:
            try:
                await _process(results)
            except asyncio.TimeoutError:
                self._log_timeout(getattr(results, "url", "") or "", "fetch/extract")

    @staticmethod
    def _reset_deep_crawl_ctx() -> None:
        """Clear Crawl4AI's deep-crawl ContextVar so the next job can deep-crawl.

        Crawl4AI sets deep_crawl_active=True when starting a streamed deep crawl and
        only clears it in the result async-generator's finally. If that generator is
        not fully drained/closed, later jobs in the same process silently fall back
        to single-page crawls.
        """
        try:
            from crawl4ai.deep_crawling.base_strategy import DeepCrawlDecorator

            DeepCrawlDecorator.deep_crawl_active.set(False)
        except Exception:
            logger.debug("deep_crawl_active reset skipped", exc_info=True)

    async def _fetch_listed_url(self, url: str, html_cfg: CrawlerRunConfig) -> None:
        kind = path_kind(url)
        if kind == "skip":
            self._record_failure(
                url=url,
                reason="skipped_type",
                detail="asset/binary extension",
                depth=0,
                log_status="skip",
            )
            return
        if self.obey_robots and self.robots.would_disallow(url):
            return

        async def inner() -> None:
            if kind in {"pdf", "office"}:
                await self._emit_file(url, 0, preferred_kind=kind)
                return
            if self.prefer_http or self._browser is None:
                ok = await self._emit_html_http(url, 0)
                if ok:
                    return
                if await self._emit_same_origin_api(url, 0):
                    return
                if self._browser is None:
                    return
            results = await self._browser.arun(url=url, config=html_cfg)
            await self._consume_results(results, budget=False)

        try:
            await asyncio.wait_for(inner(), timeout=self.url_timeout)
        except asyncio.TimeoutError:
            self._log_timeout(url, "fetch/extract")

    async def _run_url_list(self) -> None:
        assert self.urls is not None
        html_cfg = self._build_single_page_config()
        # Prefer HTTP for Confluence MASTDOCS — Chromium often gets ERR_EMPTY_RESPONSE
        # while plain HTTP returns full SSR HTML (proven on burst-hard).
        need_browser = (not self.prefer_http) and any(
            path_kind(u) == "html" for u in self.urls
        )

        async def one(url: str) -> None:
            if self._at_cap():
                return
            if self.delay:
                await asyncio.sleep(self.delay)
            await self._fetch_listed_url(url, html_cfg)

        async def run_queue() -> None:
            if self.concurrent_requests == 1:
                for url in self.urls:
                    if self._at_cap():
                        break
                    await one(url)
                return
            sem = asyncio.Semaphore(self.concurrent_requests)

            async def bound(url: str) -> None:
                async with sem:
                    if self._at_cap():
                        return
                    await one(url)

            await asyncio.gather(*(bound(u) for u in self.urls))

        if need_browser:
            async with self._playwright_crawler() as crawler:
                self._browser = crawler
                await run_queue()
                self._browser = None
            return
        await run_queue()

    async def _run_deep_crawl(self, *, http_only: bool) -> None:
        """Same-site BFS via Crawl4AI (Playwright+HTTP adaptive, or HTTP strategy)."""
        factory = self._http_crawler if http_only else self._playwright_crawler
        mode = "http_bfs (crawl4ai HTTP)" if http_only else "bfs (playwright + http fallback)"
        self.joblog.note(f"  mode      {mode}")
        async with factory() as crawler:
            self._browser = None if http_only else crawler
            results = await crawler.arun(url=self.seed, config=self._build_run_config())
            await self._consume_results(results)
            self._browser = None

    async def _run_failure_retry(self) -> None:
        skip = load_document_urls(self.output_path)
        urls = load_retry_urls(self.failures_log, skip_urls=skip)
        if not urls:
            return

        self.joblog.note("")
        self.joblog.note("-" * 60)
        self.joblog.note(f"  retry pass  {len(urls)} urls  timeout={self.retry_url_timeout}s")
        self.joblog.note("-" * 60)
        self.joblog.note("")

        saved_timeout = self.url_timeout
        saved_urls = self.urls
        self.url_timeout = self.retry_url_timeout
        self.urls = urls
        try:
            await self._run_url_list()
        finally:
            self.url_timeout = saved_timeout
            self.urls = saved_urls

    async def _checkpoint_ticker(self) -> None:
        while True:
            try:
                await asyncio.wait_for(self._ckpt_stop.wait(), timeout=self.docs.checkpoint_seconds)
                return
            except asyncio.TimeoutError:
                self.docs.flush_if_due()

    async def run(self) -> dict:
        self.output_path.parent.mkdir(parents=True, exist_ok=True)
        self.failures_log.parent.mkdir(parents=True, exist_ok=True)

        self.joblog.banner(
            seed=self.seed,
            depth_limit="unlimited" if self.depth_unlimited else self.depth_limit,
            max_pages="unlimited" if self.max_pages is None else self.max_pages,
            delay=self.delay,
            concurrent=self.concurrent_requests,
            obey_robots=self.obey_robots,
            url_count=len(self.urls) if self.urls else None,
            url_timeout=self.url_timeout,
            retry_failures=self.retry_failures,
            retry_url_timeout=self.retry_url_timeout,
            path_prefixes=self.path_prefixes or None,
            max_label_sibling_hosts=self.max_label_sibling_hosts,
            hub_overview_only=self.hub_overview_only,
        )

        await self.robots.fetch(self.seed)
        if self.robots.robots_fetch_ok:
            self.joblog.robots(ok=True)
        else:
            self.joblog.robots(ok=False)

        self._reset_deep_crawl_ctx()
        self.crawl4ai_base.mkdir(parents=True, exist_ok=True)
        self._ckpt_stop = asyncio.Event()
        ckpt_task = asyncio.create_task(self._checkpoint_ticker()) if self.docs.s3_enabled else None

        try:
            async with httpx.AsyncClient(
                follow_redirects=True,
                timeout=httpx.Timeout(
                    self.url_timeout, connect=DEFAULT_HTTP_CONNECT_TIMEOUT
                ),
                headers={"User-Agent": self.user_agent},
                transport=Retry429Transport(),
            ) as http:
                self._http = http
                if self.discover:
                    # Optional job hook; default seed BFS does not need this.
                    self.joblog.note(f"  discover  {self.discover}")
                    discovered = await resolve_discover(
                        self.discover,
                        client=http,
                        seed=self.seed,
                        max_urls=self.max_pages,
                    )
                    self.urls = discovered
                    self.joblog.note(f"  discovered {len(discovered)} urls")
                if self.urls:
                    await self._run_url_list()
                elif path_kind(self.seed) in {"pdf", "office"}:
                    try:
                        await asyncio.wait_for(
                            self._emit_file(self.seed, 0, path_kind(self.seed)),
                            timeout=self.url_timeout,
                        )
                    except asyncio.TimeoutError:
                        self._log_timeout(self.seed, "fetch/extract")
                else:
                    await self._run_deep_crawl(http_only=self.prefer_http)
                    if not self.prefer_http and self.docs.count <= 0:
                        self.joblog.note("  fallback  crawl4ai HTTP BFS (0 documents from browser path)")
                        await self._run_deep_crawl(http_only=True)
                self._http = None
        finally:
            self._ckpt_stop.set()
            if ckpt_task is not None:
                await ckpt_task
            self.docs.flush_s3(final=True)

        if self.retry_failures and not self._rate_jailed:
            await self._run_failure_retry()

        if (
            self.require_documents
            and self.docs.count <= 0
            and (
                self.discover
                or (
                    not self.urls
                    and path_kind(self.seed) not in {"pdf", "office"}
                )
            )
        ):
            raise RuntimeError(
                f"empty scrape for {self.collection_id!r} (seed={self.seed}): "
                "0 documents saved — refusing DONE (bot-block or failed crawl)"
            )

        array_path = write_json_array(self.output_path, self.output_path.with_suffix(".json"))
        summary = self._write_summary()
        summary_path = self.failures_log.with_name(self.failures_log.stem + "_summary.json")
        self.joblog.footer(
            documents=self.docs.count,
            failures=self.failures.count,
            robots_would_block=summary.get("urls_that_robots_would_disallow", 0),
            output=str(array_path),
            failures_log=str(self.failures_log),
            summary_path=str(summary_path),
            failures_by_bucket=summary.get("failures_by_bucket") or {},
        )
        return summary

    def _write_summary(self) -> dict:
        tallies = self.failures.tallies()
        by_bucket = tallies["failures_by_bucket"] or {}
        rate_limit_failures = int(by_bucket.get("rate_limit", 0))
        failures_logged = self.failures.count
        rate_limit_share = (
            (rate_limit_failures / failures_logged) if failures_logged else 0.0
        )
        rate_limited = bool(self._rate_limit_mode) or (
            failures_logged >= DEFAULT_RATE_LIMIT_MIN_FAILURES
            and rate_limit_share >= DEFAULT_RATE_LIMIT_SHARE
        )
        summary = {
            **self.robots.summary(),
            "documents_scraped": self.docs.count,
            "failures_logged": failures_logged,
            "failures_by_reason": tallies["failures_by_reason"],
            "failures_by_bucket": by_bucket,
            "seed": self.seed,
            "apex_host": self.apex,
            "discover": self.discover,
            "url_list": bool(self.urls),
            "url_count": len(self.urls) if self.urls else None,
            "obey_robots": self.obey_robots,
            "delay": self.delay,
            "concurrent_requests": self.concurrent_requests,
            "url_timeout": self.url_timeout,
            "retry_failures": self.retry_failures,
            "retry_url_timeout": self.retry_url_timeout,
            "http_link_merge": self.http_link_merge,
            "skip_feeds": self.skip_feeds,
            "skip_api_dumps": self.skip_api_dumps,
            "extra_hosts": list(self.extra_hosts),
            "include_subdomains": self.include_subdomains,
            "seed_subdomains": self.seed_subdomains,
            "allow_label_siblings": self.allow_label_siblings,
            "max_label_sibling_hosts": self.max_label_sibling_hosts,
            "sibling_hosts": list(self.sibling_hosts),
            "path_prefixes": list(self.path_prefixes),
            "seed_extra_prefixes": list(self._seed_extra_prefixes),
            "hub_overview_only": self.hub_overview_only,
            "require_documents": self.require_documents,
            "depth_limit": None if self.depth_unlimited else self.depth_limit,
            "max_pages": self.max_pages,
            "prefer_http": self.prefer_http,
            "rate_limit_mode": self._rate_limit_mode,
            "rate_limit_failures": rate_limit_failures,
            "rate_limit_share": round(rate_limit_share, 4),
            "rate_limited": rate_limited,
            "rate_jailed": self._rate_jailed,
            "rerun_hint": (
                "Host did not recover after polite mode. Do not rerun immediately "
                "on this IP. Retry in several hours; keep the existing S3 JSON "
                "(do not wipe). Set rate_limit_polite=true on that later run."
                if self._rate_jailed
                else (
                    "Set rate_limit_polite=true (delay floor applied, HTTP-only, concurrency=1)"
                    if rate_limited
                    else None
                )
            ),
        }
        path = self.failures_log.with_name(self.failures_log.stem + "_summary.json")
        path.write_text(json.dumps(summary, indent=2), encoding="utf-8")
        return summary

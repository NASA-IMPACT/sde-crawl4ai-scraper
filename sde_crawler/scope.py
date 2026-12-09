"""Same-site and asset URL filters."""

from __future__ import annotations

import re
from collections.abc import Callable
from urllib.parse import urlparse, urlunparse

from crawl4ai.deep_crawling.filters import URLFilter

from sde_crawler.extract import path_kind

_FTP_PATH = re.compile(r"(^|/)FTP(/|$)", re.I)


def _hostname(netloc: str) -> str:
    """Host without userinfo or default :80/:443 port (CMR emits :443 links)."""
    host = (netloc or "").lower().split("@")[-1]
    if host.endswith(":443") or host.endswith(":80"):
        host = host.rsplit(":", 1)[0]
    return host


def canonicalize_url(url: str) -> str:
    """Strip default ports and fragments for stable same-site identity."""
    try:
        parsed = urlparse(url.strip())
    except ValueError as exc:
        raise ValueError(f"Unparseable URL: {url}") from exc
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        return url
    netloc = _hostname(parsed.netloc)
    path = parsed.path or "/"
    return urlunparse((parsed.scheme, netloc, path, parsed.params, parsed.query, ""))


def normalize_seed(url: str) -> str:
    url = url.strip()
    if not urlparse(url).scheme:
        url = "https://" + url
    parsed = urlparse(url)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError(f"Invalid seed URL: {url}")
    if is_ftp_url(url):
        raise ValueError(f"FTP URLs are not scraped: {url}")
    return canonicalize_url(url)


def apex_host(url: str) -> str:
    return _hostname(urlparse(url).netloc).removeprefix("www.")


def is_ftp_url(url: str) -> bool:
    try:
        parsed = urlparse(url)
    except ValueError:
        return False
    if parsed.scheme in {"ftp", "ftps"}:
        return True
    host = _hostname(parsed.netloc or "")
    if host.startswith("ftp.") or host.startswith("ftp2."):
        return True
    return bool(_FTP_PATH.search(parsed.path or ""))


def is_same_site(url: str, apex: str, include_subdomains: bool = False) -> bool:
    try:
        parsed = urlparse(url)
    except ValueError:
        return False
    if parsed.scheme not in {"http", "https"}:
        return False
    if is_ftp_url(url):
        return False
    host = _hostname(parsed.netloc)
    apex = _hostname(apex).removeprefix("www.")
    if include_subdomains:
        return host == apex or host.endswith("." + apex) or host.removeprefix("www.") == apex
    bare = host.removeprefix("www.")
    return bare == apex


def extra_host_matches(host: str, allowed: str) -> bool:
    """Exact extra-host match. www is ignored; nested hosts are not implied."""
    h = _hostname(host).removeprefix("www.")
    a = _hostname(allowed).removeprefix("www.")
    return bool(h and a and h == a)


def is_apex_subdomain(host: str, apex: str) -> bool:
    """True for host.apex, not for apex itself, parents, or label siblings."""
    h = _hostname(host).removeprefix("www.")
    a = _hostname(apex).removeprefix("www.")
    return bool(h and a and h != a and h.endswith("." + a))


def seed_subdomain_hosts(hrefs: list[str], apex: str) -> list[str]:
    """Exact *.apex hosts named in seed hrefs. Mega-hosts never auto-admit."""
    apex_bare = _hostname(apex).removeprefix("www.")
    if not apex_bare or apex_bare in PATH_PIN_HOSTS:
        return []
    out: list[str] = []
    seen: set[str] = set()
    for raw in hrefs:
        if not raw:
            continue
        host = _hostname(urlparse(str(raw)).netloc).removeprefix("www.")
        if not is_apex_subdomain(host, apex_bare) or host in seen:
            continue
        seen.add(host)
        out.append(host)
    return out


def is_label_sibling_host(host: str, apex: str) -> bool:
    """True when hosts differ only in the leftmost label (tropo↔croc.gsfc.nasa.gov).

    Requires ≥4 labels so we do NOT treat jpl.nasa.gov ↔ science.nasa.gov as
    siblings (that would pull the entire *.nasa.gov estate into every NASA crawl).
    """
    host = _hostname(host).removeprefix("www.")
    apex = _hostname(apex).removeprefix("www.")
    hp, ap = host.split("."), apex.split(".")
    # tropo.gsfc.nasa.gov = 4 labels; jpl.nasa.gov = 3 → too coarse for siblings
    if len(hp) != len(ap) or len(ap) < 4:
        return False
    return hp[1:] == ap[1:] and hp[0] != ap[0]


# Org-on-a-shared-host: BFS would otherwise walk all of github.com / huggingface.co.
PATH_PIN_HOSTS = frozenset({"github.com", "huggingface.co", "gitlab.com"})
# Do not promote seed-page nav links into extra path prefixes on these hubs.
# GitHub/HF chrome (/trending, /marketplace, …) is same-host but not the org.
# PBS-style off-prefix hops stay enabled for all other hosts.
SEED_PATH_EXPAND_SKIP_HOSTS = frozenset({"github.com", "huggingface.co"})
_HF_HUB_ROOTS = ("datasets", "spaces", "models", "collections", "organizations")
_HF_SKIP_FIRST = frozenset(
    {
        "docs",
        "blog",
        "login",
        "join",
        "chat",
        "pricing",
        "enterprise",
        "models",
        "datasets",
        "spaces",
        "papers",
        "learn",
        "tasks",
        "posts",
        "hardware",
        "languages",
        "inference",
        "inference-endpoints",
        "storage",
        "support",
        "privacy",
        "pro",
    }
)
_GH_SKIP_FIRST = frozenset(
    {
        "login",
        "features",
        "marketplace",
        "topics",
        "explore",
        "settings",
        "apps",
        "pricing",
        "about",
        "organizations",
        "search",
        "notifications",
    }
)

# Shared-host hubs: keep org/repo overview pages; drop UI chrome + history/file trees.
# Applied on github.com / huggingface.co / gitlab.com (see path_pin_overview_allows).
_GH_OVERVIEW_DENY_SEGMENTS = frozenset(
    {
        "issues",
        "issue",
        "pulls",
        "pull",
        "discussions",
        "discussion",
        "commits",
        "commit",
        "compare",
        "blame",
        "blob",
        "raw",
        "tree",
        "actions",
        "runs",
        "checks",
        "deployments",
        "workflows",
        "forks",
        "stargazers",
        "watchers",
        "graphs",
        "network",
        "pulse",
        "insights",
        "hovercard",
        "labels",
        "milestones",
        "security",
        "projects",
        "packages",
        "people",
        "followers",
        "following",
        "sponsors",
        "wiki",
        "wikis",
        "settings",
        "community",
        "activity",
        "branches",
        "tags",
        "search",
        "mentionable-users",
        "show_partial",
    }
)
# releases/ kept — release notes are useful curated content.
_GL_OVERVIEW_DENY_SEGMENTS = frozenset(
    {
        "issues",
        "merge_requests",
        "pipelines",
        "jobs",
        "ci",
        "commits",
        "commit",
        "compare",
        "blame",
        "blob",
        "raw",
        "tree",
        "branches",
        "tags",
        "activity",
        "graphs",
        "network",
        "members",
        "settings",
        "wikis",
        "snippets",
        "hooks",
        "deployments",
        "environments",
        "packages",
        "container_registry",
        "terraform",
        "value_stream_analytics",
        "analytics",
    }
)
_HF_OVERVIEW_DENY_SEGMENTS = frozenset(
    {
        "discussions",
        "commits",
        "commit",
        "tree",
        "blob",
        "raw",
        "resolve",
        "uploads",
        "refs",
        "settings",
        "activity",
        "tensorboard",
        "logs",
    }
)


def path_pin_overview_allows(url: str) -> bool:
    """True if URL is overview-safe on a PATH_PIN hub host.

    Non-hub hosts always allow (caller should not need this). Within github /
    gitlab / huggingface, drop chrome + VCS history / file-browser paths so
    org path-pins do not BFS the entire product UI.
    """
    parsed = urlparse(url)
    host = _hostname(parsed.netloc).removeprefix("www.")
    if host not in PATH_PIN_HOSTS:
        return True
    segs = [s for s in (parsed.path or "/").split("/") if s]
    if not segs:
        return False
    if host == "github.com":
        deny = _GH_OVERVIEW_DENY_SEGMENTS
    elif host == "gitlab.com":
        deny = _GL_OVERVIEW_DENY_SEGMENTS
    else:
        deny = _HF_OVERVIEW_DENY_SEGMENTS
    for seg in segs:
        # GitLab nests under "/-/" — still match the leaf segment.
        if seg == "-":
            continue
        if seg.lower() in deny:
            return False
    return True


def normalize_path_prefix(raw: str) -> str:
    p = (raw or "").strip()
    if not p:
        return ""
    if "://" in p:
        p = urlparse(p).path or "/"
    if not p.startswith("/"):
        p = "/" + p
    return p.rstrip("/") or "/"


def path_matches_prefixes(url: str, prefixes: list[str] | None) -> bool:
    if not prefixes:
        return True
    path = (urlparse(url).path or "/").rstrip("/") or "/"
    path_l = path.lower()
    for pref in prefixes:
        n = (pref or "").rstrip("/") or "/"
        n_l = n.lower()
        if path_l == n_l or path_l.startswith(n_l + "/"):
            return True
    return False


def _hf_org_aliases(org: str) -> list[str]:
    org = org.strip("/")
    if not org:
        return []
    return [
        f"/{org}",
        f"/datasets/{org}",
        f"/spaces/{org}",
        f"/models/{org}",
        f"/collections/{org}",
        f"/organizations/{org}",
    ]


def expand_path_prefixes(host: str, prefixes: list[str]) -> list[str]:
    """Dedup prefixes; add Hugging Face hub aliases and GitHub /orgs/."""
    host = _hostname(host).removeprefix("www.")
    out: list[str] = []
    seen: set[str] = set()

    def add(raw: str) -> None:
        n = normalize_path_prefix(raw)
        key = n.lower()
        if not n or key in seen:
            return
        seen.add(key)
        out.append(n)

    for raw in prefixes:
        n = normalize_path_prefix(raw)
        if not n:
            continue
        add(n)
        segs = [s for s in n.split("/") if s]
        if not segs:
            continue
        if host == "huggingface.co":
            org = segs[1] if segs[0].lower() in _HF_HUB_ROOTS and len(segs) > 1 else segs[0]
            for alias in _hf_org_aliases(org):
                add(alias)
        elif host == "github.com":
            if segs[0].lower() == "orgs" and len(segs) >= 2:
                add(f"/{segs[1]}")
            else:
                add(f"/orgs/{segs[0]}")
    return out


def path_prefixes_from_seed(seed: str) -> list[str]:
    """Pin BFS to the seed path. Hubs keep org aliases; other hosts use the path."""
    seed = normalize_seed(seed)
    host = apex_host(seed)
    segs = [s for s in (urlparse(seed).path or "/").split("/") if s]
    if not segs:
        return []
    if host == "github.com":
        if segs[0].lower() in _GH_SKIP_FIRST:
            return []
        org = segs[1] if segs[0].lower() == "orgs" and len(segs) >= 2 else segs[0]
        return expand_path_prefixes(host, [f"/{org}"])
    if host == "huggingface.co":
        first = segs[0].lower()
        if first in _HF_HUB_ROOTS and len(segs) >= 2:
            return expand_path_prefixes(host, [f"/{segs[1]}"])
        if first in _HF_SKIP_FIRST:
            return []
        return expand_path_prefixes(host, [f"/{segs[0]}"])
    if host == "gitlab.com":
        if segs[0].lower() in _GH_SKIP_FIRST:
            return []
        return expand_path_prefixes(host, [f"/{segs[0]}"])
    return expand_path_prefixes(host, [urlparse(seed).path or "/"])


def resolve_path_prefixes(seed: str, configured: list[str] | None) -> list[str]:
    """Explicit prefixes win; otherwise pin to the seed path (and hub aliases)."""
    host = apex_host(normalize_seed(seed))
    if configured:
        return expand_path_prefixes(host, configured)
    return path_prefixes_from_seed(seed)


# Auth / cart — never documents, even when the seed is the site root.
_ALWAYS_DENY_FIRST = frozenset(
    {
        "login",
        "signin",
        "signup",
        "register",
        "logout",
        "account",
        "auth",
        "oauth",
        "sso",
        "cart",
        "checkout",
        "password",
        "forgot-password",
        "forgotpassword",
    }
)
# Site-wide chrome that turns a subpath seed into a full-catalog crawl.
_SUBPATH_CHROME_FIRST = frozenset(
    {
        "subjects",
        "subject",
        "search",
        "explore",
        "browse",
        "topics",
        "topic",
        "tags",
        "tag",
        "categories",
        "category",
        "print",
        "share",
        "mailto",
    }
)
_GALLERY_DOWNLOAD_LEAVES = frozenset({"download", "thumbnail", "thumb", "preview"})


def url_path_segments(url: str) -> list[str]:
    return [s for s in (urlparse(url).path or "/").split("/") if s]


def is_always_deny_path(url: str) -> bool:
    segs = url_path_segments(url)
    if segs and segs[0].lower() in _ALWAYS_DENY_FIRST:
        return True
    return False


def is_gallery_download_url(url: str) -> bool:
    """Extensionless /download (and thumbs) — LROC gallery binaries, not docs."""
    segs = url_path_segments(url)
    if not segs:
        return False
    if segs[-1].lower() not in _GALLERY_DOWNLOAD_LEAVES:
        return False
    return path_kind(url) not in {"pdf", "office"}


def is_ancestor_of_prefixes(url: str, prefixes: list[str] | None) -> bool:
    """True when URL path is `/` or a parent of a pinned seed prefix."""
    if not prefixes:
        return False
    path = (urlparse(url).path or "/").rstrip("/") or "/"
    path_l = path.lower()
    if path_l == "/":
        return True
    for pref in prefixes:
        n = (pref or "").rstrip("/") or "/"
        n_l = n.lower()
        if n_l == "/":
            continue
        if n_l.startswith(path_l + "/") and path_l != n_l:
            return True
    return False


def is_sibling_section(url: str, prefixes: list[str] | None) -> bool:
    """`/collection/other` when the seed is `/collection/npls`."""
    if not prefixes:
        return False
    url_segs = [s.lower() for s in url_path_segments(url)]
    if len(url_segs) < 1:
        return False
    for pref in prefixes:
        pref_segs = [s.lower() for s in (pref or "").split("/") if s]
        if len(pref_segs) < 2:
            continue
        if url_segs[0] != pref_segs[0]:
            continue
        if len(url_segs) < 2 or url_segs[1] != pref_segs[1]:
            return True
    return False


def is_subpath_chrome(url: str, prefixes: list[str] | None) -> bool:
    """Site catalog chrome — only when the seed is already a subpath."""
    if not prefixes:
        return False
    if path_matches_prefixes(url, prefixes):
        return False
    segs = url_path_segments(url)
    return bool(segs) and segs[0].lower() in _SUBPATH_CHROME_FIRST


def first_content_prefix(url: str) -> str:
    """First path segment as a prefix, if it is not chrome."""
    segs = url_path_segments(url)
    if not segs:
        return ""
    first = segs[0].lower()
    if first in _ALWAYS_DENY_FIRST or first in _SUBPATH_CHROME_FIRST:
        return ""
    return "/" + segs[0]


def url_in_list(url: str, listed: list[str] | None) -> bool:
    if not listed:
        return False
    try:
        canon = canonicalize_url(url)
    except ValueError:
        canon = url
    for raw in listed:
        try:
            if canon == canonicalize_url(raw):
                return True
        except ValueError:
            if url == raw:
                return True
    return False


def seed_page_href_allowed(
    url: str,
    apex: str,
    path_prefixes: list[str] | None,
) -> bool:
    """Same-host seed-page link that is not back-navigation or site chrome."""
    if not is_same_site(url, apex, False):
        return False
    if is_junk_url(url) or is_ftp_url(url) or is_feed_url(url) or is_api_dump_url(url):
        return False
    if path_kind(url) == "skip" or is_gallery_download_url(url) or is_always_deny_path(url):
        return False
    if path_prefixes:
        if is_ancestor_of_prefixes(url, path_prefixes):
            return False
        if is_sibling_section(url, path_prefixes):
            return False
        if is_subpath_chrome(url, path_prefixes):
            return False
    if not path_pin_overview_allows(url):
        return False
    return True


def is_feed_url(url: str) -> bool:
    """Drupal/WordPress-style RSS endpoints (not useful as curated docs)."""
    try:
        path = (urlparse(url).path or "").rstrip("/").lower()
    except ValueError:
        return False
    if path == "/feeds" or path.endswith("/feeds"):
        return True
    if path.endswith("/feed") or path.endswith("/rss") or path.endswith("/atom"):
        return True
    return False


def is_api_dump_url(url: str) -> bool:
    """WordPress REST dumps under `/wp-json/...` (not useful as curated docs).

    `/api/...` paths are allowed — many sites put real docs under `/api/doc`
    or similar. JSON/CSV responses are still skipped later by response_kind.
    """
    try:
        path = (urlparse(url).path or "/").lower()
    except ValueError:
        return False
    segs = [s for s in path.split("/") if s]
    if not segs:
        return False
    return "wp-json" in segs


def is_junk_url(url: str) -> bool:
    raw = (url or "").strip()
    low = raw.lower()
    if not raw:
        return True
    if low.startswith(("javascript:", "mailto:", "tel:", "data:", "about:")):
        return True
    if "__cf_chl" in low:
        return True
    try:
        parsed = urlparse(raw)
    except ValueError:
        # urllib rejects bracketed hosts that are not real IPv6. Skip them.
        return True
    host = _hostname(parsed.netloc)
    if parsed.scheme in {"http", "https"} and (not host or " " in host or "%" in host[:8]):
        return True
    return False


def is_allowed_host(
    url: str,
    apex: str,
    *,
    include_subdomains: bool = False,
    extra_hosts: list[str] | None = None,
    extra_urls: list[str] | None = None,
    extra_prefixes: list[str] | None = None,
    allow_label_siblings: bool = False,
    path_prefixes: list[str] | None = None,
    sibling_hosts: list[str] | None = None,
    max_label_sibling_hosts: int = 0,
    hub_overview_only: bool = True,
) -> bool:
    host_ok = False
    if is_same_site(url, apex, include_subdomains):
        host_ok = True
    else:
        host = _hostname(urlparse(url).netloc).removeprefix("www.")
        apex_bare = _hostname(apex).removeprefix("www.")
        for raw in extra_hosts or []:
            if extra_host_matches(host, str(raw)):
                host_ok = True
                break
        if not host_ok and allow_label_siblings and is_label_sibling_host(host, apex_bare):
            admitted = sibling_hosts if sibling_hosts is not None else []
            if host in admitted:
                host_ok = True
            elif max_label_sibling_hosts < 0 or len(admitted) < max_label_sibling_hosts:
                admitted.append(host)
                host_ok = True
    if not host_ok:
        return False
    if is_always_deny_path(url) or is_gallery_download_url(url):
        return False
    if path_prefixes:
        if is_ancestor_of_prefixes(url, path_prefixes):
            return False
        if is_sibling_section(url, path_prefixes):
            return False
        if is_subpath_chrome(url, path_prefixes) and not url_in_list(url, extra_urls):
            return False
        kind = path_kind(url)
        path_ok = (
            path_matches_prefixes(url, path_prefixes)
            or url_in_list(url, extra_urls)
            or (bool(extra_prefixes) and path_matches_prefixes(url, extra_prefixes))
            or kind in {"pdf", "office"}
        )
        if not path_ok:
            return False
    if hub_overview_only and not path_pin_overview_allows(url):
        return False
    return True


class SameSiteFilter(URLFilter):
    def __init__(
        self,
        apex: str,
        include_subdomains: bool = False,
        extra_hosts: list[str] | None = None,
        extra_urls: list[str] | None = None,
        extra_prefixes: list[str] | None = None,
        allow_label_siblings: bool = False,
        path_prefixes: list[str] | None = None,
        sibling_hosts: list[str] | None = None,
        max_label_sibling_hosts: int = 0,
        hub_overview_only: bool = True,
        on_sibling_admit: Callable[[str], None] | None = None,
    ):
        super().__init__(name="SameSiteFilter")
        self.apex = apex.lower()
        self.include_subdomains = include_subdomains
        self.allow_label_siblings = allow_label_siblings
        self.path_prefixes = list(path_prefixes or [])
        self.max_label_sibling_hosts = int(max_label_sibling_hosts)
        self.hub_overview_only = bool(hub_overview_only)
        self._on_sibling_admit = on_sibling_admit
        # Keep a mutable list (same object the crawler can append redirect hosts to).
        if extra_hosts is None:
            self.extra_hosts: list[str] = []
        else:
            # Prefer caller's list so redirect bootstrap can mutate it in place.
            self.extra_hosts = extra_hosts
            for i, h in enumerate(list(self.extra_hosts)):
                self.extra_hosts[i] = str(h).strip().lower()
        self.sibling_hosts: list[str] = sibling_hosts if sibling_hosts is not None else []
        self.extra_urls: list[str] = extra_urls if extra_urls is not None else []
        self.extra_prefixes: list[str] = extra_prefixes if extra_prefixes is not None else []

    def allow_host(self, host: str) -> bool:
        """Add a host to extra_hosts. Returns True if newly added."""
        h = _hostname(host).removeprefix("www.")
        if not h or h in self.extra_hosts:
            return False
        self.extra_hosts.append(h)
        return True

    def apply(self, url: str) -> bool:
        before = set(self.sibling_hosts)
        try:
            passed = is_allowed_host(
                url,
                self.apex,
                include_subdomains=self.include_subdomains,
                extra_hosts=self.extra_hosts,
                extra_urls=self.extra_urls,
                extra_prefixes=self.extra_prefixes,
                allow_label_siblings=self.allow_label_siblings,
                path_prefixes=self.path_prefixes,
                sibling_hosts=self.sibling_hosts,
                max_label_sibling_hosts=self.max_label_sibling_hosts,
                hub_overview_only=self.hub_overview_only,
            )
        except ValueError:
            passed = False
        if self._on_sibling_admit is not None:
            for host in self.sibling_hosts:
                if host not in before:
                    self._on_sibling_admit(host)
        self._update_stats(passed)
        return passed


class JunkUrlFilter(URLFilter):
    """Drop javascript:/mailto:/broken hosts before Crawl4AI fetches them."""

    def __init__(self):
        super().__init__(name="JunkUrlFilter")

    def apply(self, url: str) -> bool:
        passed = not is_junk_url(url)
        self._update_stats(passed)
        return passed


class FtpFilter(URLFilter):
    def __init__(self):
        super().__init__(name="FtpFilter")

    def apply(self, url: str) -> bool:
        passed = not is_ftp_url(url)
        self._update_stats(passed)
        return passed


class AssetFilter(URLFilter):
    def apply(self, url: str) -> bool:
        passed = path_kind(url) != "skip" and not is_gallery_download_url(url)
        self._update_stats(passed)
        return passed


class FeedFilter(URLFilter):
    """Drop RSS/Atom feed index URLs from BFS discovery."""

    def __init__(self):
        super().__init__(name="FeedFilter")

    def apply(self, url: str) -> bool:
        passed = not is_feed_url(url)
        self._update_stats(passed)
        return passed


class ApiDumpFilter(URLFilter):
    """Drop WordPress /wp-json/... REST dumps from BFS discovery."""

    def __init__(self):
        super().__init__(name="ApiDumpFilter")

    def apply(self, url: str) -> bool:
        passed = not is_api_dump_url(url)
        self._update_stats(passed)
        return passed


class RobotsObeyFilter(URLFilter):
    def __init__(self, would_disallow: Callable[[str], bool]):
        super().__init__(name="RobotsObeyFilter")
        self._would_disallow = would_disallow

    def apply(self, url: str) -> bool:
        passed = not self._would_disallow(url)
        self._update_stats(passed)
        return passed

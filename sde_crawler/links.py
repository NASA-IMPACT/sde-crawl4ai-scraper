"""HTML href extraction for discovery (HTTP SSR fallback alongside Playwright)."""

from __future__ import annotations

import re
from urllib.parse import urljoin, urlparse

from sde_crawler.scope import canonicalize_url

_HREF_RE = re.compile(r"""href\s*=\s*["']([^"']+)["']""", re.I)


def extract_html_hrefs(html: str, base_url: str) -> list[str]:
    """Collect absolute http(s) hrefs from raw HTML (no JS)."""
    if not html:
        return []
    out: list[str] = []
    seen: set[str] = set()
    for raw in _HREF_RE.findall(html):
        href = raw.strip()
        if not href or href.startswith(("#", "mailto:", "javascript:", "tel:", "data:")):
            continue
        _add_abs(href, base_url, seen, out)
    return out


_API_PATH_RE = re.compile(r"""['"](/api/[A-Za-z0-9._~:/?#[\]@!$&'()*+,;=%-]+)['"]""")
# Quoted site paths in JS/JSON (SPA routers): "/help/api", "/docs/guide".
_SCRIPT_PATH_RE = re.compile(
    r"""['"](/(?:[A-Za-z][A-Za-z0-9._~-]*/){1,}[A-Za-z0-9._~-]*)['"]"""
)


def extract_api_hrefs(html: str, base_url: str) -> list[str]:
    """Same-origin /api/... paths quoted in HTML or JS (SPA catalogs)."""
    if not html:
        return []
    out: list[str] = []
    seen: set[str] = set()
    for raw in _API_PATH_RE.findall(html):
        path = raw.split("\\u002F")[0].replace("\\/", "/")
        if any(x in path.lower() for x in (".css", ".js", ".png", ".jpg", ".woff")):
            continue
        _add_abs(path, base_url, seen, out)
    return out


def extract_script_paths(html: str, base_url: str) -> list[str]:
    """Same-origin page paths quoted in scripts (not assets)."""
    if not html:
        return []
    out: list[str] = []
    seen: set[str] = set()
    skip = (".css", ".js", ".mjs", ".png", ".jpg", ".jpeg", ".gif", ".svg", ".woff", ".map")
    for raw in _SCRIPT_PATH_RE.findall(html):
        path = raw.split("\\u002F")[0].replace("\\/", "/")
        low = path.lower()
        if any(low.endswith(ext) for ext in skip):
            continue
        if any(p in low for p in ("/node_modules/", "/static/", "/assets/", "/dist/")):
            continue
        _add_abs(path, base_url, seen, out)
    return out


_DOC_PATH_MARKS = (
    "/docs",
    "/doc/",
    "/help",
    "/guide",
    "/wiki",
    "/about",
    "/readme",
    "/manual",
    "/userguide",
    "/user-guide",
)
_MEGA_HOSTS = {
    "github.com",
    "huggingface.co",
    "gitlab.com",
    "bitbucket.org",
    "google.com",
    "youtube.com",
    "youtu.be",
    "twitter.com",
    "x.com",
    "facebook.com",
    "linkedin.com",
    "instagram.com",
    "wikipedia.org",
    "wikimedia.org",
}


def is_mega_host(host: str) -> bool:
    h = (host or "").lower().removeprefix("www.")
    return any(h == m or h.endswith("." + m) for m in _MEGA_HOSTS)


def looks_like_doc_url(url: str) -> bool:
    """Off-host seed links that still look like documentation, not social/legal."""
    parsed = urlparse(url)
    if parsed.scheme not in {"http", "https"}:
        return False
    host = parsed.netloc.lower()
    path = (parsed.path or "").lower()
    if any(x in path for x in ("/login", "/signup", "/privacy", "/terms", "/cookies")):
        return False
    if host.endswith(".github.io") or host.endswith(".gitlab.io"):
        return True
    if any(m in path for m in _DOC_PATH_MARKS):
        return True
    if path.endswith((".md", ".rst", ".pdf")):
        return True
    return False


def _add_abs(href: str, base_url: str, seen: set[str], out: list[str]) -> None:
    try:
        absolute = urljoin(base_url, href)
        parsed = urlparse(absolute)
    except ValueError:
        return
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        return
    try:
        canon = canonicalize_url(absolute)
    except ValueError:
        return
    if canon in seen:
        return
    seen.add(canon)
    out.append(canon)

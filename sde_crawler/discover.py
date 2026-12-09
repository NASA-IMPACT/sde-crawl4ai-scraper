"""Optional job-level URL expanders (discover=...).

The default crawler is seed → BFS and does not need these. They remain so an
existing job can still pre-list URLs. Prefer leaving discover unset.
"""

from __future__ import annotations

import logging
import re
import xml.etree.ElementTree as ET
from collections.abc import Awaitable, Callable
from typing import Any
from urllib.parse import urlparse

import httpx

from sde_crawler.scope import canonicalize_url, normalize_seed

logger = logging.getLogger(__name__)

DiscoverFn = Callable[[httpx.AsyncClient, str, int | None], Awaitable[list[str]]]

_SITEMAP_NS = {"sm": "http://www.sitemaps.org/schemas/sitemap/0.9"}


def _dedupe(urls: list[str]) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for raw in urls:
        try:
            u = canonicalize_url(normalize_seed(raw))
        except ValueError:
            continue
        if u not in seen:
            seen.add(u)
            out.append(u)
    return out


def _cap(urls: list[str], max_urls: int | None) -> list[str]:
    if max_urls is not None and max_urls > 0:
        return urls[:max_urls]
    return urls


async def discover_techport_api(
    client: httpx.AsyncClient,
    seed: str,
    max_urls: int | None,
) -> list[str]:
    """List all TechPort project pages via public /api/projects (full ID dump)."""
    # Prefer same-origin API (no NASA api_key required).
    resp = await client.get("https://techport.nasa.gov/api/projects")
    resp.raise_for_status()
    data = resp.json()
    projects = data.get("projects") if isinstance(data, dict) else data
    if not isinstance(projects, list):
        raise RuntimeError("techport_api: unexpected /api/projects payload")

    # Projects first so max_pages smokes hit real API content, not SPA shells.
    urls: list[str] = []
    for row in projects:
        if not isinstance(row, dict):
            continue
        pid = row.get("projectId") or row.get("id")
        if pid is None:
            continue
        urls.append(f"https://techport.nasa.gov/projects/{int(pid)}")
    urls.append(seed.rstrip("/") + "/" if seed else "https://techport.nasa.gov/")
    for path in ("/help", "/help/api", "/advancedSearch", "/collaborators"):
        urls.append("https://techport.nasa.gov" + path)
    return _cap(_dedupe(urls), max_urls)


async def discover_worldview_docs(
    client: httpx.AsyncClient,
    seed: str,
    max_urls: int | None,
) -> list[str]:
    """Worldview map UI is not a doc graph — scrape README + github doc/*.md + seed."""
    urls = [
        seed or "https://worldview.earthdata.nasa.gov/",
        "https://worldview.earthdata.nasa.gov/",
        "https://raw.githubusercontent.com/nasa-gibs/worldview/main/README.md",
        "https://raw.githubusercontent.com/nasa-gibs/worldview/main/LICENSE.md",
        "https://github.com/nasa-gibs/worldview",
    ]
    try:
        tree = await client.get(
            "https://api.github.com/repos/nasa-gibs/worldview/git/trees/main?recursive=1",
            headers={"Accept": "application/vnd.github+json"},
        )
        if tree.status_code == 200:
            for item in (tree.json().get("tree") or []):
                path = item.get("path") or ""
                if path.startswith("doc/") and path.endswith(".md"):
                    urls.append(
                        f"https://raw.githubusercontent.com/nasa-gibs/worldview/main/{path}"
                    )
    except Exception:
        logger.warning("worldview_docs: github tree fetch failed", exc_info=True)
    return _cap(_dedupe(urls), max_urls)


async def _sitemap_locs(client: httpx.AsyncClient, sitemap_url: str) -> list[str]:
    resp = await client.get(sitemap_url)
    if resp.status_code >= 400:
        return []
    try:
        root = ET.fromstring(resp.text)
    except ET.ParseError:
        return []
    locs: list[str] = []
    for el in root.findall(".//{http://www.sitemaps.org/schemas/sitemap/0.9}loc"):
        if el.text:
            locs.append(el.text.strip())
    if not locs:
        for el in root.findall(".//loc"):
            if el.text:
                locs.append(el.text.strip())
    return locs


async def discover_helioviewer_docs(
    client: httpx.AsyncClient,
    seed: str,
    max_urls: int | None,
) -> list[str]:
    """Viewer shell + project docs site (sitemap) + API docs."""
    urls = [
        seed or "https://gs671-suske.ndc.nasa.gov/",
        "https://gs671-suske.ndc.nasa.gov/",
        "https://helioviewer.org/",
        "https://helioviewer-project.github.io/",
        "https://api.helioviewer.org/docs/v2/",
        "https://gs671-suske.ndc.nasa.gov/api/docs/v2/",
    ]
    try:
        urls.extend(
            await _sitemap_locs(
                client, "https://helioviewer-project.github.io/sitemap.xml"
            )
        )
    except Exception:
        logger.warning("helioviewer_docs: sitemap fetch failed", exc_info=True)
    return _cap(_dedupe(urls), max_urls)


async def discover_tike_public(
    client: httpx.AsyncClient,
    seed: str,
    max_urls: int | None,
) -> list[str]:
    """TIKE app is JupyterHub-gated — scrape public MAST/TIKE docs + hub entry."""
    urls = [
        seed or "https://timeseries.science.stsci.edu/",
        "https://timeseries.science.stsci.edu/",
        "https://timeseries.science.stsci.edu/hub/login",
        # Public documentation about TIKE (Confluence)
        "https://outerspace.stsci.edu/spaces/MASTDOCS/pages/183797544/TIKE",
        "https://outerspace.stsci.edu/display/MASTDOCS/TIKE",
    ]
    # Pull same-host + MASTDOCS links from the TIKE docs page when reachable.
    for doc in list(urls[3:]):
        try:
            resp = await client.get(doc, follow_redirects=True)
            if resp.status_code >= 400 or "html" not in (resp.headers.get("content-type") or ""):
                continue
            from sde_crawler.links import extract_html_hrefs

            for href in extract_html_hrefs(resp.text, str(resp.url)):
                host = urlparse(href).netloc.lower()
                if "stsci.edu" in host or "timeseries.science.stsci.edu" in host:
                    if "MASTDOCS" in href or "tike" in href.lower() or "TIKE" in href:
                        urls.append(href)
        except Exception:
            logger.debug("tike_public: expand %s failed", doc, exc_info=True)
    return _cap(_dedupe(urls), max_urls)


async def discover_mastdocs(
    client: httpx.AsyncClient,
    seed: str,
    max_urls: int | None,
) -> list[str]:
    """MAST Confluence docs via HTTP (Playwright often gets ERR_EMPTY_RESPONSE).

    Prior successful hard8 scrapes (~9–10k docs) used Portal Guide BFS. Chromium
    now fails on this host, but HTTP SSR HTML works — expand from collector +
    listpages indexes over multiple hops (not a single seed fetch).
    """
    # None / non-positive = uncapped discovery (still de-duped).
    cap = max_urls if max_urls and max_urls > 0 else 10**9
    start = [
        seed or "https://outerspace.stsci.edu/display/MASTDOCS/Portal+Guide",
        "https://outerspace.stsci.edu/display/MASTDOCS/Portal+Guide",
        "https://outerspace.stsci.edu/display/MASTDOCS",
        "https://outerspace.stsci.edu/spaces/MASTDOCS/overview",
        "https://outerspace.stsci.edu/collector/pages.action?key=MASTDOCS",
        "https://outerspace.stsci.edu/pages/listpages-dirview.action?key=MASTDOCS",
        "https://outerspace.stsci.edu/pages/listpages-dirview.action?key=MASTDOCS&startsWith=",
        "https://outerspace.stsci.edu/spaces/MASTDOCS/pages/",
    ]
    from sde_crawler.links import extract_html_hrefs

    def _keep(href: str) -> bool:
        host = urlparse(href).netloc.lower()
        if "outerspace.stsci.edu" not in host:
            return False
        path = (urlparse(href).path or "").lower()
        low = href.lower()
        if any(
            bad in low
            for bad in (
                "login.action",
                "{1}",
                "$generalutil",
                "/label/",
                "logout",
                "signup",
                "editpage",
                "createpage",
                "diffpages",
                ".css",
                ".js",
            )
        ):
            return False
        return (
            "mastdocs" in low
            or "mastdata" in low
            or "/display/mast" in path
            or "/spaces/mast" in path
            or "listpages" in path
            or "collector/pages" in path
        )

    def _is_index(href: str) -> bool:
        low = href.lower()
        return any(
            x in low
            for x in (
                "listpages",
                "collector/pages",
                "/overview",
                "viewspacesummary",
                "listpages-dirview",
                "display/mastdocs",
                "spaces/mastdocs/pages/",
            )
        )

    seen: set[str] = set()
    out: list[str] = []
    queue: list[str] = []
    for s in start:
        try:
            u = canonicalize_url(normalize_seed(s))
        except ValueError:
            continue
        if u not in seen:
            seen.add(u)
            queue.append(u)
            out.append(u)

    # Multi-hop HTTP expansion (index pages first), capped.
    while queue and len(out) < cap:
        page = queue.pop(0)
        try:
            resp = await client.get(page)
            if resp.status_code >= 400:
                continue
            ctype = (resp.headers.get("content-type") or "").lower()
            if "html" not in ctype and "text/" not in ctype:
                continue
            for href in extract_html_hrefs(resp.text, str(resp.url)):
                if not _keep(href):
                    continue
                try:
                    u = canonicalize_url(normalize_seed(href))
                except ValueError:
                    continue
                if u in seen:
                    continue
                seen.add(u)
                out.append(u)
                if _is_index(u) and len(queue) < 500:
                    queue.append(u)
                if len(out) >= cap:
                    break
        except Exception:
            logger.debug("mastdocs: expand %s failed", page, exc_info=True)
    return _cap(_dedupe(out), max_urls)


DISCOVERERS: dict[str, DiscoverFn] = {
    "techport_api": discover_techport_api,
    "worldview_docs": discover_worldview_docs,
    "helioviewer_docs": discover_helioviewer_docs,
    "tike_public": discover_tike_public,
    "mastdocs": discover_mastdocs,
}


async def resolve_discover(
    name: str,
    *,
    client: httpx.AsyncClient,
    seed: str,
    max_urls: int | None = None,
) -> list[str]:
    key = (name or "").strip().lower()
    fn = DISCOVERERS.get(key)
    if fn is None:
        known = ", ".join(sorted(DISCOVERERS))
        raise ValueError(f"Unknown discover={name!r}; choose one of: {known}")
    urls = await fn(client, seed, max_urls)
    if not urls:
        raise RuntimeError(f"discover={name!r} returned no URLs")
    return urls


_TECHPORT_PROJECT = re.compile(
    r"^https?://techport\.nasa\.gov/projects/(\d+)/?$", re.I
)


def techport_project_id(url: str) -> int | None:
    m = _TECHPORT_PROJECT.match(url.strip())
    return int(m.group(1)) if m else None


def techport_project_full_text(project: dict[str, Any]) -> tuple[str, str]:
    """Build (title, full_text) from TechPort API project object."""
    from bs4 import BeautifulSoup

    def strip_html(val: Any) -> str:
        if val is None:
            return ""
        s = str(val).strip()
        if not s:
            return ""
        if "<" in s and ">" in s:
            return BeautifulSoup(s, "lxml").get_text(" ", strip=True)
        return s

    title = strip_html(project.get("title")) or f"TechPort project {project.get('projectId')}"
    parts: list[str] = [title]
    for key in (
        "description",
        "benefits",
        "statusDescription",
        "status",
        "releaseStatus",
        "startDateString",
        "endDateString",
    ):
        chunk = strip_html(project.get(key))
        if chunk:
            parts.append(f"{key}: {chunk}")
    prog = project.get("program")
    if isinstance(prog, dict):
        acr = strip_html(prog.get("acronym") or prog.get("title") or "")
        desc = strip_html(prog.get("description") or "")
        if acr or desc:
            parts.append(f"program: {acr} {desc}".strip())
    lead = project.get("leadOrganization")
    if isinstance(lead, dict):
        name = strip_html(lead.get("organizationName") or lead.get("name") or "")
        if name:
            parts.append(f"leadOrganization: {name}")
    text = re.sub(r"\s+", " ", "\n".join(parts)).strip()
    return title, text

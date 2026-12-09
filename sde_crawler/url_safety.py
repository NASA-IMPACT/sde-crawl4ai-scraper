"""Skip hrefs that urllib cannot parse, instead of failing the crawl.

Python raises ValueError('Invalid IPv6 URL') when a host is wrapped in
brackets but is not a real IPv6 address. Crawl4AI's BFS calls
normalize_url_for_deep_crawl once per href and does not catch that, so one
bad link ends the whole collection. The guard makes those normalizers return
None. Callers already treat None as "skip this href".
"""

from __future__ import annotations

_GUARDED = "_sde_url_guard"


def _guard(fn):
    if getattr(fn, _GUARDED, False):
        return fn

    def wrapped(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except ValueError:
            return None

    setattr(wrapped, _GUARDED, True)
    return wrapped


def install_crawl4ai_url_guards() -> None:
    """Patch Crawl4AI's URL normalizers in place. Safe to call more than once."""
    import crawl4ai.utils as utils
    from crawl4ai.deep_crawling import bff_strategy, bfs_strategy, dfs_strategy

    for module, name in (
        (utils, "normalize_url"),
        (utils, "normalize_url_for_deep_crawl"),
        (utils, "efficient_normalize_url_for_deep_crawl"),
        (bfs_strategy, "normalize_url_for_deep_crawl"),
        (dfs_strategy, "normalize_url_for_deep_crawl"),
        (bff_strategy, "normalize_url_for_deep_crawl"),
    ):
        current = getattr(module, name)
        setattr(module, name, _guard(current))

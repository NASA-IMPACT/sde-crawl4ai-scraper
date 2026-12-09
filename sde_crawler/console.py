"""Crawl progress on stdout."""

from __future__ import annotations

import sys
from typing import TYPE_CHECKING
from urllib.parse import urlparse

if TYPE_CHECKING:
    from sde_crawler.documents import DocumentLog
    from sde_crawler.failures import FailureLog


def _short_url(url: str, max_len: int = 72) -> str:
    if len(url) <= max_len:
        return url
    return url[: max_len - 1] + "..."


class JobLog:
    def __init__(
        self,
        *,
        verbose: bool = False,
        file=None,
        docs: DocumentLog | None = None,
        failures: FailureLog | None = None,
    ):
        self.verbose = verbose
        self._out = file or sys.stdout
        self.docs = docs
        self.failures = failures
        self.seen = 0

    def _write(self, line: str = "") -> None:
        print(line, file=self._out, flush=True)

    def note(self, line: str = "") -> None:
        self._write(line)

    def banner(
        self,
        *,
        seed: str,
        depth_limit: int | str,
        max_pages: int | str,
        delay: float,
        concurrent: int,
        obey_robots: bool,
        url_count: int | None = None,
        url_timeout: float = 180.0,
        retry_failures: bool = False,
        retry_url_timeout: float = 300.0,
        path_prefixes: list[str] | None = None,
        max_label_sibling_hosts: int | None = None,
        hub_overview_only: bool = False,
    ) -> None:
        host = urlparse(seed).netloc
        self._write()
        self._write("-" * 60)
        self._write("  SDE Crawl4AI crawler v3")
        self._write("-" * 60)
        if url_count is not None:
            self._write(f"  mode        url_list ({url_count} urls)")
        self._write(f"  seed        {seed}")
        self._write(f"  host        {host}")
        if url_count is None:
            self._write(f"  depth_limit {depth_limit}")
        self._write(f"  max_pages   {max_pages}")
        self._write(f"  delay       {delay}s   concurrency {concurrent}")
        self._write(f"  url_timeout {url_timeout}s")
        if retry_failures:
            self._write(f"  retry       after pass  timeout={retry_url_timeout}s")
        self._write(f"  obey_robots {obey_robots}")
        if path_prefixes:
            self._write(f"  path_pin    {', '.join(path_prefixes)}")
            if hub_overview_only:
                self._write(
                    "  hub_overview only (skip issues/PRs/discussions/commits/blob/tree chrome)"
                )
        if max_label_sibling_hosts is not None:
            cap = "unlimited" if max_label_sibling_hosts < 0 else str(max_label_sibling_hosts)
            self._write(f"  sibling_cap {cap}")
        self._write("-" * 60)
        self._write()

    def robots(self, *, ok: bool, detail: str = "") -> None:
        if ok:
            self._write(f"  robots      loaded{('  (' + detail + ')') if detail else ''}")
        else:
            self._write(f"  robots      unavailable{('  (' + detail + ')') if detail else ''}")
        self._write()
        self._write(f"  {'#':<5} {'status':<10} {'depth':<6} url")
        self._write(f"  {'-'*5} {'-'*10} {'-'*6} {'-'*40}")

    def page(
        self,
        *,
        status: str,
        url: str,
        depth: int | None = None,
        detail: str = "",
        max_pages: int | str,
    ) -> None:
        self.seen += 1
        depth_s = "-" if depth is None else str(depth)
        line = f"  {self.seen:<5} {status:<10} {depth_s:<6} {_short_url(url)}"
        self._write(line)
        if detail and (self.verbose or status not in {"ok", "pdf", "office", "plain"}):
            self._write(f"        {detail}")

        docs = self.docs.count if self.docs else 0
        if status in {"ok", "pdf", "office", "plain"} and docs > 0 and docs % 25 == 0:
            failures = self.failures.count if self.failures else 0
            cap = "unlimited" if max_pages in (None, "unlimited") else max_pages
            self._write(f"  ... {docs} docs / {failures} failures logged  (cap {cap})")

    def checkpoint(self, *, documents: int, uri: str) -> None:
        self._write(f"  checkpoint  {documents} docs -> {uri}")

    def footer(
        self,
        *,
        documents: int,
        failures: int,
        robots_would_block: int,
        output: str,
        failures_log: str,
        summary_path: str,
        failures_by_bucket: dict | None = None,
    ) -> None:
        self._write()
        self._write("-" * 60)
        self._write("  Done")
        self._write("-" * 60)
        self._write(f"  documents   {documents}")
        self._write(f"  failures    {failures}")
        self._write(f"  robots would-disallow  {robots_would_block}")
        if failures_by_bucket:
            self._write("  failure buckets:")
            for name, n in failures_by_bucket.items():
                self._write(f"    {name:<16} {n}")
        self._write()
        self._write(f"  documents -> {output}")
        self._write(f"  failures  -> {failures_log}")
        self._write(f"  summary   -> {summary_path}")
        self._write("-" * 60)
        self._write()

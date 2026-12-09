"""Shared crawl defaults."""

DEFAULT_DELAY = 0.2
DEFAULT_CONCURRENT_REQUESTS = 2
# None = uncapped (no document ceiling). Jobs may still set an explicit int.
DEFAULT_MAX_PAGES = None
# Only used when wiring Crawl4AI's BFS, which requires a finite int.
UNLIMITED_MAX_PAGES_SENTINEL = 10**9
UNLIMITED_DEPTH = 1_000_000
DEFAULT_URL_TIMEOUT = 180.0
DEFAULT_RETRY_URL_TIMEOUT = 300.0
DEFAULT_CHECKPOINT_PAGES = 100
DEFAULT_CHECKPOINT_SECONDS = 300.0
# Skip mid-run JSON-array rebuilds once local jsonl is this large (bytes).
DEFAULT_CHECKPOINT_ARRAY_MAX_BYTES = 80 * 1024 * 1024
# HTTP HTML used only for link-merge on the current / next page — not the whole crawl.
DEFAULT_HTML_CACHE_MAX = 24
# IMPACT / Sinequa default: seed hostname + www only. Other hosts only if
# the job lists them in extra_hosts (or a second seed).
DEFAULT_INCLUDE_SUBDOMAINS = False
# Off: do not auto-admit *.apex hosts linked from the seed page.
DEFAULT_SEED_SUBDOMAINS = False
# Generic JS settle: wait until the body has text, not a per-host map.
DEFAULT_DELAY_BEFORE_RETURN_HTML = 0.5
DEFAULT_WAIT_FOR_TIMEOUT_MS = 8_000
DEFAULT_WAIT_FOR_BODY_TEXT = (
    "js:() => !!(document.body && document.body.innerText "
    "&& document.body.innerText.length > 80)"
)
DEFAULT_SITEMAP_URL_CAP = 2_000
# Stop spending the whole job on one dead/slow host (timeouts, challenges).
DEFAULT_HOST_FAIL_LIMIT = 5
# After this many recent rate-limit failures, enter polite mode for that job only.
DEFAULT_RATE_LIMIT_TRIGGER = 3
# Floor delay (seconds) once polite rate-limit mode is active.
DEFAULT_RATE_LIMIT_DELAY = 1.5
# After polite mode: this many further 429/503/403/409 with no 200 → jail, stop.
# Same IP is still blocked; do not keep crawling or rerun immediately.
DEFAULT_RATE_JAIL_PROBE = 20
# Mark summary.rate_limited when rate_limit share of failures reaches this
# (and at least DEFAULT_RATE_LIMIT_MIN_FAILURES failures exist).
DEFAULT_RATE_LIMIT_SHARE = 0.25
DEFAULT_RATE_LIMIT_MIN_FAILURES = 10
# BFS fetch attempts (ok + fail) vs document cap — prevents timeout loops.
DEFAULT_FETCH_BUDGET_FACTOR = 3
DEFAULT_HTTP_CONNECT_TIMEOUT = 10.0
# Label siblings are off. One collection (tropo↔croc) is not enough to
# walk *.jpl.nasa.gov / *.gsfc.nasa.gov. Use job extra_hosts for a known neighbor.
DEFAULT_MAX_LABEL_SIBLING_HOSTS = 0
# On github.com / huggingface.co / gitlab.com: keep org/repo overview pages;
# drop issues/PRs/discussions/commits/blob/tree and other hub chrome.
DEFAULT_HUB_OVERVIEW_ONLY = True
# Skip WordPress /wp-json/... REST dumps in BFS. /api/... paths are allowed
# (docs often live under /api/doc etc.). Non-HTML MIME types are still dropped
# later by response_kind.
DEFAULT_SKIP_API_DUMPS = True

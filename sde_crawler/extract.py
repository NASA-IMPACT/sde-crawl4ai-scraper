"""URL classification and text extraction."""

from __future__ import annotations

import re
import zipfile
from io import BytesIO
from urllib.parse import urlparse
from xml.etree import ElementTree as ET

from bs4 import BeautifulSoup
from pypdf import PdfReader

# IMPACT-style include list. Extensionless paths are treated as HTML.
# pptx is the OOXML form of ppt (almost all modern decks).
_INCLUDED_EXT = {
    "html": "html",
    "htm": "html",
    "pdf": "pdf",
    "xlsx": "office",
    "xls": "office",
    "xlsm": "office",
    "doc": "office",
    "docx": "office",
    "ppt": "office",
    "pptx": "office",
}

_OFFICE_CTYPE = (
    "application/msword",
    "application/vnd.ms-excel",
    "application/vnd.ms-powerpoint",
    "application/vnd.openxmlformats-officedocument.wordprocessingml",
    "application/vnd.openxmlformats-officedocument.spreadsheetml",
    "application/vnd.openxmlformats-officedocument.presentationml",
    "application/vnd.ms-excel.sheet.macroenabled",
)

# Known non-include file types: skip before fetch. Keep SKIP_EXT and
# _SKIP_EXT_NAMES in sync. Do NOT add .php/.asp/.jsp — those are often HTML.
# Unknown dotted suffixes (gov.nasa.eosdis) are HTML candidates, not this set.
_SKIP_EXT_NAMES = frozenset(
    {
        # archives / packages
        "zip",
        "rar",
        "gz",
        "tgz",
        "7z",
        "tar",
        "bz",
        "bz2",
        "xz",
        "lz",
        "lz4",
        "lzma",
        "zst",
        "zstd",
        "cab",
        "exe",
        "dmg",
        "iso",
        "msi",
        "deb",
        "rpm",
        "pkg",
        "jar",
        "war",
        "ear",
        "apk",
        "appimage",
        "snap",
        "torrent",
        "crx",
        # images
        "png",
        "jpg",
        "jpeg",
        "jpe",
        "jfif",
        "gif",
        "svg",
        "svgz",
        "webp",
        "ico",
        "bmp",
        "tif",
        "tiff",
        "avif",
        "heic",
        "heif",
        "apng",
        "psd",
        "ai",
        "eps",
        "raw",
        "cr2",
        "nef",
        "orf",
        "rw2",
        # audio / video
        "mp3",
        "mp4",
        "m4a",
        "m4v",
        "avi",
        "mov",
        "wmv",
        "webm",
        "mkv",
        "wav",
        "mpg",
        "mpeg",
        "mpe",
        "mp2",
        "au",
        "flac",
        "ogg",
        "oga",
        "ogv",
        "opus",
        "aac",
        "wma",
        "mid",
        "midi",
        "flv",
        "3gp",
        "3g2",
        "ts",
        "m3u",
        "m3u8",
        "m4s",
        "f4v",
        "swf",
        "asx",
        "asf",
        # web assets / fonts / source maps
        "css",
        "scss",
        "sass",
        "less",
        "js",
        "mjs",
        "cjs",
        "jsx",
        "ts",
        "tsx",
        "map",
        "wasm",
        "woff",
        "woff2",
        "ttf",
        "eot",
        "otf",
        "sfnt",
        # tabular / text / markup data (not curated HTML docs)
        "csv",
        "tsv",
        "psv",
        "json",
        "jsonl",
        "ndjson",
        "geojson",
        "topojson",
        "xml",
        "xsl",
        "xslt",
        "xsd",
        "wsdl",
        "dtd",
        "txt",
        "text",
        "md",
        "markdown",
        "rst",
        "rtf",
        "yaml",
        "yml",
        "toml",
        "ini",
        "cfg",
        "conf",
        "properties",
        "log",
        # science / geospatial / binary data
        "cdf",
        "nc",
        "nc4",
        "cdf4",
        "hdf",
        "hdf5",
        "h5",
        "h5ad",
        "fits",
        "fit",
        "fts",
        "grib",
        "grb",
        "grb2",
        "zarr",
        "parquet",
        "arrow",
        "feather",
        "orc",
        "avro",
        "sqlite",
        "db",
        "gdb",
        "gpkg",
        "shp",
        "shx",
        "dbf",
        "prj",
        "sbn",
        "sbx",
        "cpg",
        "npy",
        "npz",
        "pkl",
        "pickle",
        "mat",
        "sav",
        "dta",
        "sas7bdat",
        "rda",
        "rds",
        "ps",
        "epub",
        "mobi",
        "azw",
        "azw3",
        "glb",
        "gltf",
        "stl",
        "obj",
        "fbx",
        "dae",
        "3ds",
        "srt",
        "vtt",
        "ass",
        "ssa",
        "kmz",
        "kml",
        "gpx",
        "bsp",
        "dat",
        "bin",
        "img",
        "toast",
        "vmdk",
        "qcow2",
        # code / scripts / bytecode (not HTML endpoints)
        "tcl",
        "sh",
        "bash",
        "zsh",
        "fish",
        "bat",
        "cmd",
        "ps1",
        "csh",
        "py",
        "pyc",
        "pyo",
        "rb",
        "go",
        "rs",
        "java",
        "kt",
        "scala",
        "c",
        "cc",
        "cpp",
        "cxx",
        "h",
        "hh",
        "hpp",
        "cs",
        "swift",
        "m",
        "mm",
        "r",
        "jl",
        "lua",
        "pl",
        "pm",
        "jnlp",
        "class",
        "so",
        "dll",
        "dylib",
        "o",
        "a",
        "lib",
    }
)

# Regex kept for callers that still import SKIP_EXT; built from the name set.
SKIP_EXT = re.compile(
    r"\.(" + "|".join(sorted(re.escape(x) for x in _SKIP_EXT_NAMES)) + r")(\?|$)",
    re.I,
)

PDF_EXT = re.compile(r"\.pdf(\?|$)", re.I)


def _path_ext(path: str) -> str | None:
    name = (path or "/").rsplit("/", 1)[-1]
    if "?" in name:
        name = name.split("?", 1)[0]
    if "." not in name or name.startswith("."):
        return None
    return name.rsplit(".", 1)[-1].lower()


def path_kind(url: str) -> str:
    """Classify URL path against the include list.

    - Include-list extension (html/pdf/office) → that kind
    - No extension → HTML candidate (response_kind checks the payload)
    - Known non-include file types (js/zip/png/…) → skip before fetch
    - Unknown dotted suffix (e.g. …/gov.nasa.eosdis) → HTML candidate, not a
      real file extension; response_kind still drops non-include payloads
    """
    try:
        path = urlparse(url).path or "/"
    except ValueError:
        return "skip"
    ext = _path_ext(path)
    if ext is None:
        return "html"
    if ext in _INCLUDED_EXT:
        return _INCLUDED_EXT[ext]
    if ext in _SKIP_EXT_NAMES:
        return "skip"
    return "html"


_PRE_OPEN_RE = re.compile(r"(?is)<pre[^>]*>")
_PRE_INNER_RE = re.compile(r"(?is)<pre[^>]*>(.*?)</pre>")
# Visible page chrome before <pre> — Chromium content viewers lack these.
_HTML_CHROME_BEFORE_PRE = (
    "<p",
    "<div",
    "<article",
    "<section",
    "<nav",
    "<header",
    "<main",
    "<h1",
    "<h2",
    "<table",
    "<ul",
    "<ol",
    "<a ",
)


def _chromium_viewer_pre_inner(text: str) -> str | None:
    """Return <pre> text when body is Chromium/Playwright's non-HTML viewer shell.

    For application/json, text/plain, text/xml, etc. the browser does not show a
    real page — page.content() is roughly html/head/body/<pre>…raw…</pre>.
    Real curated HTML has page chrome (p/div/nav/…) before any <pre>.
    """
    head = text[:16384]
    low_head = head.lower()
    if "<body" not in low_head:
        return None
    if "<html" not in low_head and "<!doctype" not in low_head:
        return None
    m = _PRE_OPEN_RE.search(head)
    if not m:
        return None
    before = low_head[: m.start()]
    if any(tag in before for tag in _HTML_CHROME_BEFORE_PRE):
        return None
    inner_m = _PRE_INNER_RE.search(text[:200_000])
    if inner_m:
        return inner_m.group(1)
    # Huge payloads may omit </pre> within the sample — take the rest.
    return text[m.end() :]


def _inner_payload_include_kind(inner: str, content_type: str = "") -> str:
    """Classify unwrapped viewer text against the include list (html/pdf/office)."""
    raw = (inner or "").lstrip()
    if not raw:
        return "skip"
    ctype = (content_type or "").lower()
    head = raw.encode("utf-8", errors="replace")[:8]
    if head.startswith(b"%PDF") or "application/pdf" in ctype:
        return "pdf"
    if any(t in ctype for t in _OFFICE_CTYPE):
        return "office"
    low = raw[:64].lower()
    if low.startswith("<!doctype html") or low.startswith("<html"):
        return "html"
    # XML/SVG/etc. are not on the include list.
    return "skip"


_HTML_MARKERS = (
    b"<!doctype html",
    b"<html",
    b"<body",
    b"<head",
    b"<div",
    b"<p ",
    b"<p>",
    b"<table",
    b"<article",
    b"<main",
    b"<section",
    b"<h1",
    b"<ul",
    b"<ol",
    b"<nav",
    b"<header",
)


def _looks_like_html_markup(body: bytes) -> bool:
    """True for real HTML, including comment/BOM before <html> and SPA shells."""
    sample = (body or b"").lstrip()[:8192].lower()
    if not sample:
        return False
    return any(m in sample for m in _HTML_MARKERS)


def _is_non_html_xml(body: bytes) -> bool:
    """XML/RSS/Atom/SVG dumps — not XHTML (those contain <html>)."""
    sample = (body or b"").lstrip()[:4096].lower()
    if not sample:
        return False
    if b"<html" in sample or b"<!doctype html" in sample:
        return False
    if sample.startswith(b"<?xml"):
        return True
    return sample.startswith((b"<rss", b"<feed", b"<urlset", b"<svg"))


def _is_media_ctype(ctype: str) -> bool:
    return ctype.startswith(("image/", "audio/", "video/", "font/"))


def _office_magic(body: bytes) -> bool:
    """OLE Compound File, or OOXML zip that names a Word/Excel/PPT part."""
    if not body:
        return False
    if body.startswith(b"\xd0\xcf\x11\xe0"):
        return True
    if body.startswith(b"PK") and any(
        m in body[:4096] for m in (b"word/", b"xl/", b"ppt/", b"[Content_Types].xml")
    ):
        return True
    return False


def looks_like_data_payload(body: bytes) -> bool:
    """Bodies that are not include-list docs (JSON/CSV/XML/plain, incl. browser shells)."""
    if not body:
        return False
    sample = body[:8192].lstrip()
    if sample.startswith((b"{", b"[")):
        return True
    try:
        # Viewer shell detection needs a bit more than 8KiB of head markup.
        text = body[:65536].lstrip().decode("utf-8", errors="replace")
    except Exception:
        return False
    # Chromium wraps non-HTML MIME types in an HTML <pre> shell — not curated HTML.
    inner = _chromium_viewer_pre_inner(text)
    if inner is not None and _inner_payload_include_kind(inner) == "skip":
        return True
    if _looks_like_html_markup(body):
        return False
    sample_text = sample.decode("utf-8", errors="replace")
    if "<" in sample_text[:2048]:
        return False
    lines = sample_text.splitlines()[:3]
    if not lines:
        return False
    head = lines[0]
    if head.count(",") >= 2 and len(lines) > 1 and lines[1].count(",") >= 2:
        return True
    if head.count("\t") >= 2 and len(lines) > 1 and lines[1].count("\t") >= 2:
        return True
    return False


def html_store_content_type(content_type: str) -> str:
    ct = (content_type or "").split(";")[0].strip().lower()
    if "html" in ct:
        return "text/html"
    return "text/html"


def response_kind(url: str, content_type: str, body: bytes) -> str:
    kind = path_kind(url)
    if kind == "skip":
        return "skip"

    ctype = (content_type or "").lower()
    head = body[:8] if body else b""
    raw = body.lstrip() if body else b""

    if kind == "pdf" or "application/pdf" in ctype or head.startswith(b"%PDF"):
        return "pdf"
    if kind == "office" or any(t in ctype for t in _OFFICE_CTYPE) or _office_magic(body):
        return "office"

    if not raw:
        return "skip"

    # Prefer classifying Chromium viewer shells by their *inner* payload, not the
    # HTML wrapper (otherwise JSON/XML/plain look like include-list HTML).
    try:
        text = raw[:65536].decode("utf-8", errors="replace")
    except Exception:
        text = ""
    if text:
        inner = _chromium_viewer_pre_inner(text)
        if inner is not None:
            return _inner_payload_include_kind(inner, ctype)

    if looks_like_data_payload(body):
        return "skip"
    if _is_non_html_xml(body):
        return "skip"
    if _is_media_ctype(ctype):
        return "skip"

    if "html" in ctype or _looks_like_html_markup(body):
        return "html"
    if "json" in ctype or "csv" in ctype or "geo+json" in ctype or "javascript" in ctype:
        return "skip"
    if ctype.startswith("text/") and "html" not in ctype:
        return "skip"
    if "xml" in ctype and "openxmlformats" not in ctype and "msword" not in ctype:
        return "skip"
    return "skip"


def _coerce_html(html: object) -> str:
    """Normalize fetch bodies so lxml never sees raw bytes or broken UTF-8."""
    if html is None:
        return ""
    if isinstance(html, bytes):
        return html.decode("utf-8", errors="replace")
    if not isinstance(html, str):
        html = str(html)
    return html.encode("utf-8", "replace").decode("utf-8").replace("\x00", "")


def _soup(html: str):
    """Parse HTML without raising. One bad page must not abort the crawl."""
    if not html:
        return None
    for parser in ("lxml", "html.parser"):
        try:
            return BeautifulSoup(html, parser)
        except Exception:
            continue
    return None


def extract_page(html: str, metadata: dict | None = None) -> tuple[str, str]:
    html = _coerce_html(html)
    if not html:
        return _title_from_metadata(metadata), ""

    soup = _soup(html)
    if soup is None:
        return _title_from_metadata(metadata), ""
    title = _title_from_metadata(metadata)
    if not title and soup.title and soup.title.string:
        title = soup.title.string.strip()

    for tag in soup(["script", "style", "noscript", "template"]):
        tag.decompose()

    body = soup.body or soup
    text = body.get_text(separator=" ", strip=True)
    full_text = re.sub(r"\s+", " ", text).strip()
    return title, full_text


_MIN_VISIBLE = 40

# Framework / SEO payloads that SMEs never "see" as HTML, but hold the page text.
_EMBEDDED_SCRIPT_IDS = {
    "__NEXT_DATA__",
    "__NUXT_DATA__",
    "__NUXT__",
}


def extract_embedded_state(html: str) -> str:
    """Text from JSON-LD and common SPA payloads when the visible body is a shell."""
    html = _coerce_html(html)
    if not html or "<" not in html:
        return ""
    soup = _soup(html)
    if soup is None:
        return ""
    chunks: list[str] = []

    for tag in soup.find_all("script", type=re.compile(r"ld\+json", re.I)):
        raw = (tag.string or tag.get_text() or "").strip()
        if raw:
            chunks.append(_json_to_text(raw))

    for tag in soup.find_all("script"):
        sid = (tag.get("id") or "").strip()
        if sid in _EMBEDDED_SCRIPT_IDS:
            raw = (tag.string or tag.get_text() or "").strip()
            if raw:
                chunks.append(_json_to_text(raw))

    # window.__INITIAL_STATE__ = {...};
    for match in re.finditer(
        r"__(?:INITIAL_STATE|PRELOADED_STATE|APOLLO_STATE)__\s*=\s*(\{.+?\})\s*;",
        html,
        re.S,
    ):
        chunks.append(_json_to_text(match.group(1)))

    text = re.sub(r"\s+", " ", " ".join(c for c in chunks if c)).strip()
    return text if len(text) >= _MIN_VISIBLE else ""


def same_origin_api_urls(page_url: str) -> list[str]:
    """Generic REST twins of a document URL (path → /api/path, path.json)."""
    parsed = urlparse(page_url)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        return []
    path = parsed.path or "/"
    if path in {"/", ""}:
        return []
    origin = f"{parsed.scheme}://{parsed.netloc}"
    trimmed = path.rstrip("/")
    out: list[str] = []
    seen: set[str] = set()
    for candidate in (
        f"{origin}/api{trimmed}",
        f"{origin}/api{trimmed}/",
        f"{origin}{trimmed}.json",
        f"{origin}/api{trimmed}.json",
    ):
        if candidate not in seen:
            seen.add(candidate)
            out.append(candidate)
    return out


def _json_to_text(raw: str) -> str:
    import json

    try:
        data = json.loads(raw)
    except Exception:
        return ""
    parts: list[str] = []

    def walk(node) -> None:
        if isinstance(node, dict):
            for key, val in node.items():
                if str(key).lower() in {"__typename", "typename", "hash", "id"} and not isinstance(
                    val, (dict, list)
                ):
                    continue
                walk(val)
        elif isinstance(node, list):
            for item in node:
                walk(item)
        elif isinstance(node, str):
            s = node.strip()
            if len(s) >= 12 and not s.startswith(("http://", "https://", "/", "#")):
                parts.append(s)

    walk(data)
    return " ".join(parts)


def pdf_full_text(body: bytes) -> str:
    reader = PdfReader(BytesIO(body))
    chunks = [page.extract_text() or "" for page in reader.pages]
    return re.sub(r"\s+", " ", " ".join(chunks)).strip()


def office_full_text(body: bytes) -> str:
    """Visible text from OOXML (docx/xlsx/pptx). Legacy OLE .doc/.xls/.ppt is skipped."""
    if not body or body[:2] != b"PK":
        return ""
    chunks: list[str] = []
    try:
        with zipfile.ZipFile(BytesIO(body)) as zf:
            for name in zf.namelist():
                if not name.endswith(".xml"):
                    continue
                if not name.startswith(("word/", "xl/", "ppt/")):
                    continue
                if "/_rels/" in name:
                    continue
                raw = zf.read(name)
                try:
                    root = ET.fromstring(raw)
                except ET.ParseError:
                    continue
                text = " ".join(t.strip() for t in root.itertext() if t and t.strip())
                if text:
                    chunks.append(text)
    except zipfile.BadZipFile:
        return ""
    return re.sub(r"\s+", " ", " ".join(chunks)).strip()


def plain_full_text(body: bytes) -> str:
    for enc in ("utf-8", "latin-1"):
        try:
            return body.decode(enc).strip()
        except UnicodeDecodeError:
            continue
    return body.decode("utf-8", errors="replace").strip()


def file_title(url: str) -> str:
    name = urlparse(url).path.rsplit("/", 1)[-1]
    return name or url


def _title_from_metadata(metadata: dict | None) -> str:
    if not metadata:
        return ""
    title = metadata.get("title") or metadata.get("og:title")
    return str(title).strip() if title else ""

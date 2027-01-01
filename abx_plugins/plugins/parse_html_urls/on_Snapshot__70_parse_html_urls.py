#!/usr/bin/env -S abxpkg run --script python3
# /// script
# requires-python = ">=3.12"
# ///
#
# Parse HTML files and extract href URLs.
#
# This is a standalone extractor that can run without ArchiveBox.
# It reads HTML/text content and extracts all <a href="..."> URLs.
#
# Usage: ./on_Snapshot__70_parse_html_urls.py --url=<url>
# Output: Appends discovered URLs to SNAP_DIR/parse_html_urls/urls.jsonl
#
# Examples:
#     ./on_Snapshot__70_parse_html_urls.py --url=https://example.com/page.html

import sys
import json
import os
import re
from html import unescape
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urljoin, urlparse, urlunparse

from abx_plugins.plugins.base.url_cleaning import (
    SCHEMA_URL_REGEX,
    STYLESHEET_URL_REGEX,
    URL_REGEX,
    fix_url_from_markdown,
    sanitize_extracted_url,
)
from abx_plugins.plugins.base.filesystem import resolve_contained_file
from abx_plugins.plugins.base.utils import (
    emit_archive_result_record,
    emit_snapshot_record,
    build_request,
    has_failed_source_navigation,
    has_binary_source_navigation,
    iri_to_uri,
    load_config,
    read_file_url_text,
    write_text_atomic,
)
from abx_plugins.plugins.parse_txt_urls.document_sources import is_structured_input
from abx_plugins.plugins.staticfile.utils import iter_staticfile_text_inputs

import rich_click as click

PLUGIN_NAME = "parse_html_urls"
PLUGIN_DIR = Path(__file__).resolve().parent.name
CONFIG = load_config()
SNAP_DIR = Path(CONFIG.SNAP_DIR or ".").resolve()
OUTPUT_DIR = SNAP_DIR / PLUGIN_DIR
OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
os.chdir(OUTPUT_DIR)

URLS_FILE = Path("urls.jsonl")
NORESULTS_OUTPUT = "0 URLs parsed"


READ_CHUNK_SIZE = 262144
URL_SCAN_OVERLAP = 8192
HTTP_PREFIXES = ("http://", "https://")
URL_EDGE_STRIP_CHARS = " \t\r\n\"''<>[]()"
URL_TRAILING_ARTIFACTS = ".,;:!?)\\'\""


class Links(dict[str, str]):
    def __init__(self, depth: int):
        super().__init__()
        self.depth = depth

    def add(self, url: str, resource_type: str) -> None:
        # Keep embedded resources searchable without streaming them as pages.
        # The raw scan also sees absolute src URLs after handle_starttag.
        if url not in self:
            self[url] = resource_type
            if not resource_type and not STYLESHEET_URL_REGEX.match(url):
                emit_snapshot_record(
                    {"url": url, "plugin": PLUGIN_NAME, "depth": self.depth},
                )


class HrefParser(HTMLParser):
    """Extract href URLs and explicit absolute URLs while streaming one HTML source."""

    def __init__(self, *, root_url: str, urls_found: Links):
        super().__init__()
        self.root_url = root_url
        # root_url is usually Chrome's encoded URI (/%C3%BCber) while hrefs
        # stay IRIs (/über); compare both in URI form to spot self-links.
        self.root_uri = iri_to_uri(root_url)
        self.urls_found = urls_found
        self.raw_tail = ""

    def feed(self, data: str) -> None:
        super().feed(data)
        if self.cdata_elem not in ("script", "style") or not self.rawdata:
            return
        # HTMLParser buffers raw text until its closing tag, copying and
        # rescanning it on every feed. We don't consume handle_data; absolute
        # URLs are scanned separately from every original chunk below. Keep
        # only a possible closing-tag prefix for the next feed.
        consumed = len(self.rawdata)
        opening = self.rawdata.rfind("<")
        if opening >= 0:
            tail = self.rawdata[opening:]
            if tail == "<":
                consumed = opening
            elif tail.startswith("</"):
                name = tail[2:].lstrip().lower()
                tag = self.cdata_elem
                if tag.startswith(name) or (
                    name.startswith(tag)
                    and name[len(tag) : len(tag) + 1]
                    in (" ", "\t", "\r", "\n", "\f", "/", ">")
                ):
                    consumed = opening
        self.updatepos(0, consumed)
        self.rawdata = self.rawdata[consumed:]

    def _add_url(self, url: str, resource_type: str = "") -> None:
        try:
            normalized = normalize_url(url, root_url=self.root_url)
            if not normalized.lower().startswith(HTTP_PREFIXES):
                return
            normalized_uri = iri_to_uri(normalized)
        except ValueError:
            # One malformed href or prose URL must not discard other links.
            return
        if normalized_uri != self.root_uri:
            self.urls_found.add(
                unescape(normalized) if "&" in normalized else normalized,
                resource_type,
            )

    def handle_starttag(self, tag, attrs):
        if tag not in ("a", "img", "script", "link"):
            return
        values = dict(attrs)
        url = values.get("src" if tag in ("img", "script") else "href")
        if not url or url.startswith("data:"):
            return
        # Tag context identifies assets even on extensionless CDN paths.
        if tag == "link":
            rel = (values.get("rel") or "").lower().split()
            preload = values.get("as") if "preload" in rel else None
            if "stylesheet" in rel or preload == "style":
                self._add_url(url, "stylesheet")
            elif "icon" in rel:
                self._add_url(url, "image")
            elif preload in ("font", "image", "script"):
                self._add_url(url, preload)
        else:
            self._add_url(url, {"a": "", "img": "image", "script": "script"}[tag])

    def scan_raw_chunk(self, chunk: str, *, final: bool = False) -> None:
        text = self.raw_tail + chunk
        scan_limit = len(text) if final else max(0, len(text) - URL_SCAN_OVERLAP)
        carry_start = scan_limit
        # SingleFile embeds megabytes of image data between URLs. Let the
        # literal search skip those bytes instead of running a case-insensitive
        # lookahead at every character. Check each separator independently:
        # a query string can itself contain another absolute URL.
        for separator in re.finditer("://", text):
            colon = separator.start()
            for start in range(max(0, colon - len("webcals")), colon - len("http") + 1):
                if match := URL_REGEX.match(text, start):
                    break
            else:
                continue
            end = match.end(1)
            if not final and start >= scan_limit:
                break
            if not final and end > scan_limit:
                carry_start = min(carry_start, start)
                continue
            if SCHEMA_URL_REGEX.match(match.group(1)):
                continue
            self._add_url(
                fix_url_from_markdown(
                    match.group(1),
                    preceding_text=text[max(0, start - 6) : start],
                ),
            )
        # Retain the quote before a URL that begins at the next scan boundary.
        self.raw_tail = "" if final else text[max(0, carry_start - 6) :]


def did_urljoin_misbehave(root_url: str, relative_path: str, final_url: str) -> bool:
    """Check if urljoin incorrectly stripped // from sub-URLs."""
    relative_path = relative_path.lower()
    if relative_path.startswith("http://") or relative_path.startswith("https://"):
        relative_path = relative_path.split("://", 1)[-1]

    original_path_had_suburl = "://" in relative_path
    original_root_had_suburl = "://" in root_url[8:]
    final_joined_has_suburl = "://" in final_url[8:]

    return (
        original_root_had_suburl or original_path_had_suburl
    ) and not final_joined_has_suburl


def fix_urljoin_bug(url: str, nesting_limit=5) -> str:
    """Fix broken sub-URLs where :// was changed to :/."""
    input_url = url
    for _ in range(nesting_limit):
        url = re.sub(
            r"(?P<root>.+?)"
            r"(?P<separator>[-=/_&+%$#@!*\(\\])"
            r"(?P<subscheme>[a-zA-Z0-9+_-]{1,32}?):/"
            r"(?P<suburl>[^/\\]+)",
            r"\1\2\3://\4",
            input_url,
            flags=re.IGNORECASE | re.UNICODE,
        )
        if url == input_url:
            break
        input_url = url
    return url


def normalize_url(url: str, root_url: str | None = None) -> str:
    """Normalize a URL, resolving relative paths if root_url provided."""
    url = clean_url_candidate(url)
    if not root_url:
        return _normalize_trailing_slash(url)

    if url.lower().startswith(HTTP_PREFIXES):
        return normalize_base_fragment_url(url, root_url=root_url)

    # Resolve relative URL
    resolved = urljoin(root_url, url)

    # Fix urljoin bug with sub-URLs
    if did_urljoin_misbehave(root_url, url, resolved):
        resolved = fix_urljoin_bug(resolved)

    return _normalize_trailing_slash(
        normalize_base_fragment_url(resolved, root_url=root_url),
    )


def normalize_base_fragment_url(url: str, *, root_url: str) -> str:
    parsed = urlparse(url)
    root = urlparse(root_url)
    if (
        parsed.scheme in ("http", "https")
        and root.scheme in ("http", "https")
        and parsed.netloc != root.netloc
        and (parsed.fragment or url.endswith("#"))
        and parsed.path in ("", "/")
        and not parsed.params
        and not parsed.query
        and root.path not in ("", "/")
    ):
        return urlunparse(
            (root.scheme, root.netloc, root.path, "", root.query, parsed.fragment),
        )
    return url


def _normalize_trailing_slash(url: str) -> str:
    """Drop trailing slash for non-root paths when no query/fragment."""
    if not url.endswith("/") or "?" in url or "#" in url:
        return url
    try:
        parsed = urlparse(url)
        path = parsed.path or ""
        if (
            path != "/"
            and path.endswith("/")
            and not parsed.query
            and not parsed.fragment
        ):
            path = path.rstrip("/")
            return urlunparse(
                (
                    parsed.scheme,
                    parsed.netloc,
                    path,
                    parsed.params,
                    parsed.query,
                    parsed.fragment,
                ),
            )
    except Exception:
        pass
    return url


def clean_url_candidate(url: str) -> str:
    """Strip obvious surrounding/trailing punctuation from extracted URLs."""
    if _is_obviously_clean_url(url):
        return url

    cleaned = sanitize_extracted_url(url)
    if not cleaned:
        return cleaned

    # Strip common wrappers
    cleaned = cleaned.strip(" \t\r\n")
    cleaned = cleaned.strip('"<>[]')

    # Strip trailing punctuation and escape artifacts
    cleaned = cleaned.rstrip('.,;:!?\\"')
    cleaned = cleaned.rstrip('"')

    # Strip leading punctuation artifacts
    cleaned = cleaned.lstrip("(\"'<")

    return fix_url_from_markdown(cleaned)


def _is_obviously_clean_url(url: str) -> bool:
    """Fast-path URLs that the cleanup logic would return unchanged."""
    return bool(
        url
        and url[0] not in URL_EDGE_STRIP_CHARS
        and url[-1] not in (URL_EDGE_STRIP_CHARS + URL_TRAILING_ARTIFACTS)
        and '"' not in url
        and "'" not in url
        and "`" not in url
        and "&" not in url
        and "“" not in url
        and "”" not in url
        and "‘" not in url
        and "’" not in url,
    )


def emit_result(status: str, output_str: str) -> None:
    """Emit final ArchiveResult JSONL plus a short stderr summary."""
    emit_archive_result_record(status, output_str)
    if output_str:
        click.echo(output_str, err=True)


def persist_records(records: list[dict]) -> tuple[str, str]:
    """Write extracted URLs when present, otherwise clear stale output after success."""
    if records:
        write_text_atomic(
            URLS_FILE,
            "\n".join(json.dumps(record) for record in records) + "\n",
        )
        return "succeeded", f"{len(records)} URLs parsed"

    URLS_FILE.unlink(missing_ok=True)
    return "noresults", NORESULTS_OUTPUT


def iter_html_source_paths(url: str):
    """Yield HTML source files from other extractors in the snapshot directory."""
    search_patterns = [
        "readability/content.html",
        "*_readability/content.html",
        "mercury/content.html",
        "*_mercury/content.html",
        "singlefile/singlefile.html",
        "*_singlefile/singlefile.html",
        "singlefile/*.html",
        "*_singlefile/*.html",
        "dom/output.html",
        "*_dom/output.html",
        "dom/*.html",
        "*_dom/*.html",
    ]

    seen_paths: set[Path] = set()
    for source_path in iter_staticfile_text_inputs(SNAP_DIR, url):
        resolved = source_path.resolve()
        if resolved not in seen_paths:
            seen_paths.add(resolved)
            yield resolved

    # Do not parse wget mirror HTML for crawl discovery. Wget rewrites links
    # for offline browsing, including anchors and query-bearing local filenames
    # like index.html@query.html, so those files are archive outputs rather
    # than canonical page inputs.
    for base in (Path.cwd(), Path.cwd().parent):
        for pattern in search_patterns:
            for match in base.glob(pattern):
                if not match.is_file() or match.stat().st_size == 0:
                    continue
                resolved = match.resolve()
                if resolved in seen_paths:
                    continue
                seen_paths.add(resolved)
                yield resolved


def extract_urls_from_reader(reader, *, root_url: str, urls_found: Links) -> None:
    parser = HrefParser(root_url=root_url, urls_found=urls_found)
    chunk = reader.read(READ_CHUNK_SIZE)
    if is_structured_input(chunk):
        return
    while chunk:
        parser.feed(chunk)
        parser.scan_raw_chunk(chunk)
        chunk = reader.read(READ_CHUNK_SIZE)
    parser.close()
    parser.scan_raw_chunk("", final=True)


def get_final_url_from_json(data: dict) -> str | None:
    final_url = (
        data.get("final_url") or data.get("response_url") or data.get("finalUrl")
    )
    if isinstance(final_url, str) and final_url.lower().startswith(HTTP_PREFIXES):
        return final_url
    to_url = data.get("to_url") or data.get("url")
    if isinstance(to_url, str) and to_url.lower().startswith(HTTP_PREFIXES):
        return to_url
    return None


def resolve_root_url(url: str) -> str:
    for path in (
        SNAP_DIR / "headers" / "headers.json",
        SNAP_DIR / "chrome" / "navigation.json",
    ):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        final_url = get_final_url_from_json(data)
        if final_url:
            return final_url

    redirects_jsonl = SNAP_DIR / "redirects" / "redirects.jsonl"
    try:
        redirects = [
            get_final_url_from_json(json.loads(line))
            for line in redirects_jsonl.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
    except (OSError, json.JSONDecodeError):
        redirects = []
    for final_url in reversed(redirects):
        if final_url:
            return final_url

    return url


@click.command(
    context_settings={"ignore_unknown_options": True, "allow_extra_args": True},
)
@click.option("--url", required=True, help="HTML URL to parse")
@click.option("--source", type=click.Path(path_type=Path))
@click.option("--source-index", type=int)
@click.option("--depth", type=int, default=0, help="Current depth level")
def main(
    url: str,
    source: Path | None = None,
    source_index: int | None = None,
    depth: int = 0,
):
    """Parse HTML and extract href URLs."""
    if not CONFIG.PARSE_HTML_URLS_ENABLED:
        emit_archive_result_record("skipped", "PARSE_HTML_URLS_ENABLED=False")
        return

    root_url = resolve_root_url(url)

    urls_found = Links(depth + 1)
    if source:
        # Prefer the document before wget converted links for offline use.
        relative = source.relative_to(SNAP_DIR)
        if relative.parts[0] == "wget":
            for original in (
                Path(str(relative) + ".orig"),
                relative.with_suffix(".orig"),
            ):
                if (SNAP_DIR / original).is_file():
                    relative = original
                    break
        with (
            resolve_contained_file(SNAP_DIR, relative) as (page, _),
            page.open(encoding="utf-8", errors="replace") as reader,
        ):
            extract_urls_from_reader(reader, root_url=root_url, urls_found=urls_found)
        if source_index is None:
            return
        # The runner serializes sources for this hook. Start each attempt
        # fresh, then merge pages and embedded resources into one sorted file.
        if source_index and URLS_FILE.is_file():
            with URLS_FILE.open(encoding="utf-8") as previous:
                for line in previous:
                    record = json.loads(line)
                    link = record["url"]
                    if link not in urls_found or not record.get("resourceType"):
                        urls_found[link] = record.get("resourceType", "")
    else:
        source_paths = tuple(iter_html_source_paths(url))
        print(
            f"parsing {len(source_paths) if source_paths else 1} files for urls...",
            file=sys.stderr,
        )
        try:
            if source_paths:
                for source_path in source_paths:
                    with source_path.open(encoding="utf-8", errors="replace") as reader:
                        extract_urls_from_reader(
                            reader,
                            root_url=root_url,
                            urls_found=urls_found,
                        )
            elif (file_content := read_file_url_text(url)) is not None:
                import io

                with io.StringIO(file_content) as reader:
                    extract_urls_from_reader(
                        reader,
                        root_url=root_url,
                        urls_found=urls_found,
                    )
            elif url.startswith(
                ("http://", "https://"),
            ) and not (
                has_failed_source_navigation(url, SNAP_DIR)
                or has_binary_source_navigation(url, SNAP_DIR)
            ):
                timeout = CONFIG.TIMEOUT
                user_agent = CONFIG.USER_AGENT

                import io
                import urllib.request

                # IRIs (/über) and URL credentials need the shared request builder.
                req = build_request(url, headers={"User-Agent": user_agent})
                response = urllib.request.urlopen(req, timeout=timeout)
                final_url = response.geturl()
                if isinstance(final_url, str) and final_url.lower().startswith(
                    HTTP_PREFIXES,
                ):
                    root_url = final_url
                reader_cm = io.TextIOWrapper(
                    response,
                    encoding="utf-8",
                    errors="replace",
                )
                with reader_cm as reader:
                    extract_urls_from_reader(
                        reader,
                        root_url=root_url,
                        urls_found=urls_found,
                    )
            else:
                pass
        except Exception as e:
            if not source_paths and url.startswith(("http://", "https://")):
                # Snapshot URL fetching is only a fallback when no staticfile import
                # artifact exists. Normal webpages, blocked requests, or transient
                # network errors should not make this parser hook look broken.
                status, output_str = persist_records([])
                emit_result(status, output_str)
                sys.exit(0)
            emit_result("failed", f"Failed to fetch {url}: {e}")
            sys.exit(1)

    # Keep the saved byte order stable regardless of discovery order.
    records = []
    for found_url in sorted(urls_found):
        record = {
            "type": "Snapshot",
            "url": found_url,
            "plugin": PLUGIN_NAME,
            "depth": depth + 1,
        }

        if resource_type := urls_found[found_url]:
            record["resourceType"] = resource_type
        records.append(record)

    # Emit ArchiveResult record to mark completion
    status, output_str = persist_records(records)
    emit_result(status, output_str)
    sys.exit(0)


if __name__ == "__main__":
    main()

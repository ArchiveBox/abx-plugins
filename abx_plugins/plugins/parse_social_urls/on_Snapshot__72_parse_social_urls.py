#!/usr/bin/env -S abxpkg run --script python3
# /// script
# requires-python = ">=3.12"
# ///
"""
Discover social media links in saved HTML/text inputs or a standalone URL.

This is a standalone extractor that can run without ArchiveBox. It reads
saved HTML/text content and extracts links whose host is a known social or
community site, and emits the same Snapshot records and ArchiveResult stdout
contract as the other URL parsers.

Usage: ./on_Snapshot__72_parse_social_urls.py --url=<url>
Output: Appends discovered URLs to SNAP_DIR/parse_social_urls/urls.jsonl

Examples:
    ./on_Snapshot__72_parse_social_urls.py --url=https://example.com/page.html
"""

import sys
import json
import os
import re
from html import unescape
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urljoin, urlparse, urlunparse

from abx_plugins.plugins.base.url_cleaning import (
    URL_REGEX,
    fix_url_from_markdown,
    sanitize_extracted_url,
)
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

PLUGIN_NAME = "parse_social_urls"
PLUGIN_DIR = Path(__file__).resolve().parent.name
CONFIG = load_config()
SNAP_DIR = Path(CONFIG.SNAP_DIR or ".").resolve()
OUTPUT_DIR = SNAP_DIR / PLUGIN_DIR
OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
os.chdir(OUTPUT_DIR)

URLS_FILE = Path("urls.jsonl")
NORESULTS_OUTPUT = "0 social links parsed"

READ_CHUNK_SIZE = 262144
URL_SCAN_OVERLAP = 8192
HTTP_PREFIXES = ("http://", "https://")

# Cheap hardcoded host list (~100 widely used social/community sites plus
# link-in-bio and shortlink hosts). Host suffix matching is intentional:
# subdomains such as old.reddit.com and x.com.evil.test are both handled by
# the same boundary check, so "notfacebook.com" never matches "facebook.com".
SOCIAL_HOSTS = (
    "facebook.com",
    "fb.com",
    "fb.me",
    "instagram.com",
    "x.com",
    "twitter.com",
    "linkedin.com",
    "tiktok.com",
    "reddit.com",
    "redd.it",
    "youtube.com",
    "youtu.be",
    "youtube-nocookie.com",
    "pinterest.com",
    "pin.it",
    "threads.net",
    "threads.com",
    "bsky.app",
    "bsky.social",
    "tumblr.com",
    "flickr.com",
    "vimeo.com",
    "soundcloud.com",
    "mixcloud.com",
    "last.fm",
    "twitch.tv",
    "bilibili.com",
    "weibo.com",
    "weibo.cn",
    "vk.com",
    "vk.ru",
    "odnoklassniki.ru",
    "ok.ru",
    "telegram.org",
    "t.me",
    "telegram.dog",
    "telegram.me",
    "wa.me",
    "whatsapp.com",
    "snapchat.com",
    "quora.com",
    "dev.to",
    "medium.com",
    "substack.com",
    "stackoverflow.com",
    "stackexchange.com",
    "superuser.com",
    "serverfault.com",
    "askubuntu.com",
    "news.ycombinator.com",
    "lobste.rs",
    "pastebin.com",
    "paste.rs",
    "ix.io",
    "dpaste.com",
    "hastebin.com",
    "ghostbin.com",
    "imgur.com",
    "ibb.co",
    "deviantart.com",
    "artstation.com",
    "behance.net",
    "dribbble.com",
    "500px.com",
    "9gag.com",
    "4chan.org",
    "letterboxd.com",
    "goodreads.com",
    "dailymotion.com",
    "meetup.com",
    "wordpress.com",
    "wordpress.org",
    "blogger.com",
    "blogspot.com",
    "livejournal.com",
    "discord.com",
    "discord.gg",
    "mastodon.social",
    "mastodon.online",
    "mastodon.art",
    "mastodon.cloud",
    "mastodon.world",
    "mstdn.social",
    "mas.to",
    "fosstodon.org",
    "linktr.ee",
    "linktree.com",
    "bio.link",
    "lnk.bio",
    "beacons.ai",
    "allmylinks.com",
    "linkin.bio",
    "click.bio",
    "lio.to",
    "mint.do",
    "lnkd.in",
    "bit.ly",
    "tinyurl.com",
    "t.co",
    "ow.ly",
    "buff.ly",
    "is.gd",
    "shorturl.at",
    "rb.gy",
    "short.io",
    "v.gd",
    "bl.ink",
    "cutt.ly",
    "rebrand.ly",
    "tiny.cc",
)

SOCIAL_HOST_SET = frozenset(SOCIAL_HOSTS)


def host_matches_social(host: str) -> bool:
    host = host.lower().rstrip(".")
    if not host:
        return False
    return any(
        host == domain or host.endswith("." + domain) for domain in SOCIAL_HOST_SET
    )


def normalize_url(url: str, root_url: str | None = None) -> str:
    """Normalize a URL, resolving relative paths if root_url provided."""
    url = sanitize_extracted_url(url)
    if not url:
        return ""
    if root_url:
        if url.lower().startswith(HTTP_PREFIXES):
            resolved = url
        else:
            resolved = urljoin(root_url, url)
    else:
        resolved = url
    # Resolve relative URLs and drop fragments; query strings are preserved.
    try:
        parsed = urlparse(resolved)
    except ValueError:
        return ""
    if parsed.scheme.lower() not in ("http", "https"):
        return ""
    if not parsed.netloc:
        return ""
    # Drop fragment; keep query and path.
    return urlunparse(
        (
            parsed.scheme.lower(),
            parsed.netloc.lower(),
            parsed.path or "/",
            parsed.params,
            parsed.query,
            "",
        ),
    )


def is_social_url(url: str) -> bool:
    try:
        parsed = urlparse(url)
    except ValueError:
        return False
    host = parsed.hostname or ""
    return host_matches_social(host)


BASE_HREF_REGEX = re.compile(
    r'<base\s[^>]*?href\s*=\s*(?:"([^"]*)"|\'([^\']*)\'|([^\s>]+))',
    re.IGNORECASE,
)


def find_base_href(text):
    """Return the document's <base href>, if any, from the first bytes of the source."""
    match = BASE_HREF_REGEX.search(text)
    if not match:
        return None
    return match.group(1) or match.group(2) or match.group(3) or None


def peek_base_href(path, limit=65536):
    try:
        with path.open("rb") as reader:
            head = reader.read(limit)
    except OSError:
        return None
    return find_base_href(head.decode("utf-8", errors="replace"))


def resolve_base_url(base_href, root_url):
    """Resolve the document <base href> against the document URL."""
    if not base_href:
        return root_url
    base_href = base_href.strip()
    if not base_href:
        return root_url
    try:
        resolved = urljoin(root_url, base_href)
    except ValueError:
        return root_url
    if resolved.lower().startswith(HTTP_PREFIXES):
        return resolved
    return root_url


class HrefParser(HTMLParser):
    """Extract href URLs and explicit absolute URLs while streaming one HTML source."""

    def __init__(
        self,
        *,
        root_url: str,
        urls_found: set[str],
        base_url: str | None = None,
    ):
        super().__init__()
        self.root_url = root_url
        # root_url is usually Chrome's encoded URI (/%C3%BCber) while hrefs
        # stay IRIs (/über); compare both in URI form to spot self-links.
        # Normalize the root the same way as candidates so slash/case/fragment
        # differences do not leak the page's own URL into the results.
        self.root_uri = iri_to_uri(normalize_url(root_url))
        # Relative links resolve against the document <base href> when one
        # is present, matching browser behavior; otherwise the root URL.
        self.base_url = base_url or root_url
        self.urls_found = urls_found
        self.raw_tail = ""

    def feed(self, data: str) -> None:
        super().feed(data)
        if self.cdata_elem not in ("script", "style") or not self.rawdata:
            return
        # HTMLParser buffers raw text until its closing tag, copying and
        # rescanning it on every feed. Absolute URLs are scanned separately
        # from the original chunk below, so keep only a possible closing-tag
        # prefix for the next feed.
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

    def _add_url(self, url: str) -> None:
        try:
            normalized = normalize_url(url, root_url=self.base_url)
            if not normalized.lower().startswith(HTTP_PREFIXES):
                return
            if not is_social_url(normalized):
                return
            normalized_uri = iri_to_uri(normalized)
        except ValueError:
            # One malformed href or prose URL must not discard other links.
            return
        if normalized_uri != self.root_uri:
            self.urls_found.add(
                unescape(normalized) if "&" in normalized else normalized,
            )

    def handle_starttag(self, tag, attrs):
        if tag == "a":
            for attr, value in attrs:
                if attr == "href" and value:
                    self._add_url(value)

    def scan_raw_chunk(self, chunk: str, *, final: bool = False) -> None:
        text = self.raw_tail + chunk
        scan_limit = len(text) if final else max(0, len(text) - URL_SCAN_OVERLAP)
        carry_start = scan_limit
        if "://" not in text:
            self.raw_tail = "" if final else text[scan_limit:]
            return
        for match in URL_REGEX.finditer(text):
            start = match.start(1)
            end = match.end(1)
            if not final and start >= scan_limit:
                break
            if not final and end > scan_limit:
                carry_start = min(carry_start, start)
                continue
            self._add_url(
                fix_url_from_markdown(
                    match.group(1),
                    preceding_text=text[max(0, start - 6) : start],
                ),
            )
        # Retain the quote before a URL that begins at the next scan boundary.
        self.raw_tail = "" if final else text[max(0, carry_start - 6) :]


def extract_urls_from_reader(
    reader,
    *,
    root_url: str,
    urls_found: set[str],
    base_href: str | None = None,
) -> None:
    # Reuse the first bounded read for the document base. A live response
    # can be arbitrarily large and cannot be rewound after inspecting its head.
    chunk = reader.read(READ_CHUNK_SIZE)
    if is_structured_input(chunk):
        return
    base_url = resolve_base_url(base_href or find_base_href(chunk[:65536]), root_url)
    parser = HrefParser(root_url=root_url, base_url=base_url, urls_found=urls_found)
    while chunk:
        parser.feed(chunk)
        parser.scan_raw_chunk(chunk)
        chunk = reader.read(READ_CHUNK_SIZE)
    parser.close()
    parser.scan_raw_chunk("", final=True)


def _within_snap_dir(resolved: Path) -> bool:
    try:
        resolved.relative_to(SNAP_DIR)
    except ValueError:
        return False
    return True


def iter_html_source_paths(url: str):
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
        if not _within_snap_dir(resolved):
            # Globbed/imported inputs must not follow symlinks outside SNAP_DIR.
            continue
        if resolved not in seen_paths:
            seen_paths.add(resolved)
            yield resolved

    for base in (Path.cwd(), Path.cwd().parent):
        for pattern in search_patterns:
            for match in base.glob(pattern):
                if not match.is_file() or match.stat().st_size == 0:
                    continue
                resolved = match.resolve()
                if not _within_snap_dir(resolved):
                    continue
                if resolved in seen_paths:
                    continue
                seen_paths.add(resolved)
                yield resolved


def get_final_url_from_json(data: dict) -> str | None:
    if not isinstance(data, dict):
        return None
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


def emit_result(status: str, output_str: str) -> None:
    emit_archive_result_record(status, output_str)
    if output_str:
        click.echo(output_str, err=True)


def persist_records(records: list[dict]) -> tuple[str, str]:
    if records:
        write_text_atomic(
            URLS_FILE,
            "\n".join(json.dumps(record) for record in records) + "\n",
        )
        return "succeeded", f"{len(records)} social links parsed"

    URLS_FILE.unlink(missing_ok=True)
    return "noresults", NORESULTS_OUTPUT


@click.command(
    context_settings={"ignore_unknown_options": True, "allow_extra_args": True},
)
@click.option("--url", required=True, help="URL to parse")
@click.option("--source", type=click.Path(exists=True, dir_okay=False, path_type=Path))
@click.option("--source-index", type=int)
@click.option("--depth", type=int, default=0, help="Current depth level")
def main(
    url: str,
    source: Path | None = None,
    source_index: int | None = None,
    depth: int = 0,
):
    """Parse HTML and extract social media links."""
    if not CONFIG.PARSE_SOCIAL_URLS_ENABLED:
        print(
            "Skipping parse_social_urls (PARSE_SOCIAL_URLS_ENABLED=False)",
            file=sys.stderr,
        )
        emit_archive_result_record("skipped", "PARSE_SOCIAL_URLS_ENABLED=False")
        sys.exit(0)

    urls_found = set()
    source_paths = (source,) if source else tuple(iter_html_source_paths(url))
    root_url = resolve_root_url(url)
    print(
        f"parsing {len(source_paths) if source_paths else 1} files for social links...",
        file=sys.stderr,
    )
    try:
        if source_paths:
            for source_path in source_paths:
                base_href = peek_base_href(source_path)
                with source_path.open(encoding="utf-8", errors="replace") as reader:
                    extract_urls_from_reader(
                        reader,
                        root_url=root_url,
                        base_href=base_href,
                        urls_found=urls_found,
                    )
        elif (file_content := read_file_url_text(url)) is not None:
            import io

            with io.StringIO(file_content) as reader:
                extract_urls_from_reader(
                    reader,
                    root_url=root_url,
                    base_href=find_base_href(file_content[:65536]),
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

            req = build_request(url, headers={"User-Agent": user_agent})
            with urllib.request.urlopen(req, timeout=timeout) as response:
                final_url = response.geturl()
                if isinstance(final_url, str) and final_url.lower().startswith(
                    HTTP_PREFIXES,
                ):
                    root_url = final_url
                with io.TextIOWrapper(
                    response,
                    encoding="utf-8",
                    errors="replace",
                ) as reader:
                    extract_urls_from_reader(
                        reader,
                        root_url=root_url,
                        urls_found=urls_found,
                    )
        else:
            pass
    except Exception as e:
        if not source_paths and url.startswith(("http://", "https://")):
            status, output_str = persist_records([])
            emit_result(status, output_str)
            sys.exit(0)
        emit_result("failed", f"Failed to fetch {url}: {e}")
        sys.exit(1)

    # The runner serializes matching inputs. Emit each link once and keep
    # the complete, sorted set on disk for the collection viewer.
    previous = set()
    if source_index and URLS_FILE.is_file():
        with URLS_FILE.open(encoding="utf-8") as existing:
            previous = {json.loads(line)["url"] for line in existing}
    records = []
    for found_url in sorted(urls_found | previous):
        record = {
            "type": "Snapshot",
            "url": found_url,
            "plugin": PLUGIN_NAME,
            "depth": depth + 1,
        }
        records.append(record)
        if found_url not in previous:
            emit_snapshot_record(record)

    status, output_str = persist_records(records)
    emit_result(status, output_str)
    sys.exit(0)


if __name__ == "__main__":
    main()

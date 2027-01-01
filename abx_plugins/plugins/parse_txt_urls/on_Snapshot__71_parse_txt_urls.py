#!/usr/bin/env -S abxpkg run --script python3
# /// script
# requires-python = ">=3.12"
# ///
"""
Parse plain text inputs and extract URLs.

This is a standalone extractor that can run without ArchiveBox.
It discovers saved text and Office documents across SNAP_DIR, or fetches an HTTP
URL when no saved inputs exist, and extracts visible URLs and embedded links.

Usage: ./on_Snapshot__71_parse_txt_urls.py --url=<url>
Output: Appends discovered URLs to SNAP_DIR/parse_txt_urls/urls.jsonl

Examples:
    ./on_Snapshot__71_parse_txt_urls.py --url=https://example.com/urls.txt
"""

import sys
import os
import json
import re
import io
import csv
import zipfile
import xml.etree.ElementTree as ET
from pathlib import Path
from urllib.parse import urlparse, unquote

from abx_plugins.plugins.base.url_cleaning import (
    SCHEMA_URL_REGEX,
    STYLESHEET_URL_REGEX,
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
    load_config,
    read_file_url_text,
    write_text_atomic,
)
from abx_plugins.plugins.parse_rss_urls.utils import looks_like_feed
from abx_plugins.plugins.parse_txt_urls.document_sources import (
    OFFICE_EXTENSIONS,
    iter_delimited_content,
    iter_document_content,
    iter_document_sources,
)
from abx_plugins.plugins.parse_jsonl_urls.utils import (
    iter_json_records,
    json_object_to_entry,
    structured_input_format,
)

import rich_click as click

PLUGIN_NAME = "parse_txt_urls"
PLUGIN_DIR = Path(__file__).resolve().parent.name
URLS_FILENAME = "urls.jsonl"
NORESULTS_OUTPUT = "0 URLs parsed"

SANITIZE_TRIGGER_CHARS = ('"', "'", "`", "&", "“", "”", "‘", "’")
READ_CHUNK_SIZE = 262144
URL_SCAN_OVERLAP = 8192


def split_comma_separated_urls(url: str):
    """Split combined matches like https://a,https://b without breaking balanced symbol handling."""
    if "," not in url:
        yield 0, url
        return

    offset = 0
    while True:
        http_index = url.find("http://", 1)
        https_index = url.find("https://", 1)
        next_indices = [idx for idx in (http_index, https_index) if idx != -1]
        if not next_indices:
            yield offset, url
            return

        next_index = min(next_indices)
        if url[next_index - 1] != ",":
            yield offset, url
            return

        yield offset, url[: next_index - 1]
        offset += next_index
        url = url[next_index:]


def get_output_file() -> Path:
    config = load_config()
    snap_dir = Path(config.SNAP_DIR or ".").resolve()
    output_dir = snap_dir / PLUGIN_DIR
    output_dir.mkdir(parents=True, exist_ok=True)
    return output_dir / URLS_FILENAME


def emit_result(status: str, output_str: str) -> None:
    """Emit final ArchiveResult JSONL plus a short stderr summary."""
    emit_archive_result_record(status, output_str)
    if output_str:
        click.echo(output_str, err=True)


def persist_records(records: list[dict], urls_file: Path) -> tuple[str, str]:
    """Write extracted URLs when present, otherwise clear stale output after success."""
    if records:
        write_text_atomic(
            urls_file,
            "\n".join(json.dumps(record) for record in records) + "\n",
        )
        return "succeeded", f"{len(records)} URLs parsed"

    urls_file.unlink(missing_ok=True)
    return "noresults", NORESULTS_OUTPUT


def add_urls_from_text_chunk(
    chunk: str,
    *,
    carry: str,
    final: bool,
    source_url: str,
    urls_found: set[str],
) -> str:
    text = carry + chunk
    scan_limit = len(text) if final else max(0, len(text) - URL_SCAN_OVERLAP)
    carry_start = scan_limit
    for match in re.finditer(URL_REGEX, text):
        start = match.start(1)
        end = match.end(1)
        if not final and start >= scan_limit:
            break
        if not final and end > scan_limit:
            carry_start = min(carry_start, start)
            continue

        matched_url = fix_url_from_markdown(
            match.group(1),
            preceding_text=text[max(0, start - 6) : start],
        )

        for _, found_url in split_comma_separated_urls(matched_url):
            if any(char in found_url for char in SANITIZE_TRIGGER_CHARS):
                cleaned_url = sanitize_extracted_url(found_url)
            else:
                cleaned_url = found_url.strip()
            if (
                cleaned_url
                and cleaned_url != source_url
                and not SCHEMA_URL_REGEX.match(cleaned_url)
            ):
                urls_found.add(cleaned_url)
    # Keep the opening quote (including &apos;) for a URL at the next boundary.
    return "" if final else text[max(0, carry_start - 6) :]


def extract_urls_from_reader(reader, *, source_url: str, urls_found: set[str]) -> None:
    carry = ""
    while chunk := reader.read(READ_CHUNK_SIZE):
        carry = add_urls_from_text_chunk(
            chunk,
            carry=carry,
            final=False,
            source_url=source_url,
            urls_found=urls_found,
        )
    add_urls_from_text_chunk(
        "",
        carry=carry,
        final=True,
        source_url=source_url,
        urls_found=urls_found,
    )


def extract_urls_from_document(
    content,
    *,
    source_url: str,
    urls_found: set[str],
) -> None:
    for kind, value in content:
        if kind == "url":
            if (
                value.lower().startswith(("http://", "https://"))
                and value != source_url
            ):
                urls_found.add(value)
        else:
            add_urls_from_text_chunk(
                value,
                carry="",
                final=True,
                source_url=source_url,
                urls_found=urls_found,
            )


@click.command(
    context_settings={"ignore_unknown_options": True, "allow_extra_args": True},
)
@click.option("--url", required=True, help="URL to parse")
@click.option("--depth", type=int, default=0, help="Current depth level")
def main(
    url: str,
    depth: int = 0,
):
    """Parse plain text and extract URLs."""
    config = load_config()
    if not config.PARSE_TXT_URLS_ENABLED:
        emit_archive_result_record("skipped", "PARSE_TXT_URLS_ENABLED=False")
        return

    urls_file = get_output_file()
    urls_found = set()
    snapshots = {}
    limit = (
        int(os.environ.get("CRAWL_MAX_URLS") or 0) if url.startswith("file://") else 0
    )
    source_paths = tuple(iter_document_sources(urls_file.parent.parent))
    input_path = (
        Path(unquote(urlparse(url).path)).resolve()
        if url.startswith("file://")
        else None
    )
    print(
        f"parsing {len(source_paths) if source_paths else 1} files for urls...",
        file=sys.stderr,
    )
    try:
        if source_paths:
            readers = []
            for source_path in source_paths:
                if input_path == source_path.resolve():
                    continue
                try:
                    if source_path.suffix.lower() in OFFICE_EXTENSIONS | {
                        ".csv",
                        ".tsv",
                    }:
                        extract_urls_from_document(
                            iter_document_content(source_path),
                            source_url=url,
                            urls_found=urls_found,
                        )
                    else:
                        with source_path.open(
                            encoding="utf-8",
                            errors="replace",
                        ) as reader:
                            extract_urls_from_reader(
                                reader,
                                source_url=url,
                                urls_found=urls_found,
                            )
                except (
                    ValueError,
                    csv.Error,
                    zipfile.BadZipFile,
                    ET.ParseError,
                    RuntimeError,
                ) as error:
                    print(f"Cannot parse {source_path}: {error}", file=sys.stderr)
        # An explicit local input is authoritative even when other plugins have
        # already saved text. Saved titles/documents must not hide its URLs.
        if (file_content := read_file_url_text(url)) is not None:
            assert input_path is not None
            parser = config.PARSER.lower()
            input_format = parser
            if input_format not in {"csv", "tsv"}:
                input_format = input_path.suffix.lower().lstrip(".")
            structured_format = structured_input_format(file_content)
            if structured_format:
                for record in iter_json_records(file_content):
                    if limit and len(snapshots) >= limit:
                        break
                    if not isinstance(record, dict) or not (
                        entry := json_object_to_entry(record)
                    ):
                        continue
                    entry["format"] = structured_format
                    snapshots[entry["url"]] = entry
                    if (
                        structured_format == "json"
                        and parser in {"auto", "txt"}
                        and "://" in entry["url"].partition("://")[2]
                        and input_format
                        not in {"csv", "tsv", "json", "jsonl", "ndjson"}
                        and not (
                            record.get("type") == "Snapshot"
                            and record.get("schema_version")
                        )
                    ):
                        # Pasted loose URL records still support wrapper links.
                        # Scan only the URL field, never Snapshot metadata.
                        extract_urls_from_reader(
                            io.StringIO(entry["url"]),
                            source_url=url,
                            urls_found=urls_found,
                        )
            if structured_format == "csv" or snapshots:
                urls_found.update(snapshots)
                readers = []
            elif looks_like_feed(file_content):
                # Reader links, private feed URLs and article content are
                # part of the feed, not a pasted list of URLs.
                readers = []
            elif input_format in {"csv", "tsv"}:
                extract_urls_from_document(
                    iter_delimited_content(
                        io.StringIO(file_content),
                        delimiter="\t" if input_format == "tsv" else ",",
                    ),
                    source_url=url,
                    urls_found=urls_found,
                )
                readers = []
            else:
                readers = [io.StringIO(file_content)]
        elif (
            not source_paths
            and url.startswith(("http://", "https://"))
            # Like the other importers, use saved documents first and avoid
            # repeating a failed capture's request just to find more links.
            and not has_failed_source_navigation(url, urls_file.parent.parent)
            and not has_binary_source_navigation(url, urls_file.parent.parent)
        ):
            timeout = config.TIMEOUT
            user_agent = config.USER_AGENT

            import urllib.request

            # IRIs (/über) and URL credentials need the shared request builder.
            req = build_request(url, headers={"User-Agent": user_agent})
            response = urllib.request.urlopen(req, timeout=timeout)
            readers = [io.TextIOWrapper(response, encoding="utf-8", errors="replace")]
        else:
            readers = []

        for reader in readers:
            with reader:
                extract_urls_from_reader(reader, source_url=url, urls_found=urls_found)
    except Exception as e:
        if not source_paths and url.startswith(("http://", "https://")):
            # Snapshot URL fetching is only a fallback when no saved text or
            # document exists. Normal webpages, blocked requests, or transient
            # network errors should not make this parser hook look broken.
            status, output_str = persist_records([], urls_file)
            emit_result(status, output_str)
            sys.exit(0)
        message = f"Failed to fetch {url}: {e}"
        emit_result("failed", message)
        sys.exit(1)

    # Emit Snapshot records to stdout (JSONL)
    records = []
    for found_url in sorted(urls_found):
        if limit and len(records) >= limit:
            break
        record = {
            "type": "Snapshot",
            "url": found_url,
            "plugin": PLUGIN_NAME,
            "depth": depth + 1,
        }
        if found_url in snapshots:
            record.update(
                {
                    key: value
                    for key, value in snapshots[found_url].items()
                    if key in {"title", "tags", "bookmarked_at", "format"}
                },
            )
        records.append(record)
        # Preserve stylesheet references for link search without scheduling them.
        if not STYLESHEET_URL_REGEX.match(found_url):
            emit_snapshot_record(record)

    # Emit ArchiveResult record to mark completion
    status, output_str = persist_records(records, urls_file)
    emit_result(status, output_str)
    sys.exit(0)


if __name__ == "__main__":
    main()

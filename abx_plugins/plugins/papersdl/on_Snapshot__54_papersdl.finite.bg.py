#!/usr/bin/env -S abxpkg run --script --deps-from=./config.json:required_binaries python3
# /// script
# requires-python = ">=3.12"
# ///
# ruff: noqa: E402
"""
Download scientific papers from a URL or its article citations using papers-dl.

Usage: on_Snapshot__papersdl.py --url=<url>
Output: Downloads paper PDFs to $PWD/

Environment variables:
    PAPERSDL_BINARY: Path to papers-dl binary
    PAPERSDL_TIMEOUT: Timeout in seconds (default: 300 for paper downloads)
    PAPERSDL_ARGS: Default papers-dl arguments (JSON array, default: ["fetch"])
    PAPERSDL_ARGS_EXTRA: Extra arguments to append (JSON array)

    # papers-dl feature toggles
    SAVE_PAPERSDL: Enable papers-dl paper extraction (default: True)

    # Fallback to ARCHIVING_CONFIG values if PAPERSDL_* not set:
    TIMEOUT: Fallback timeout
"""

import signal
import sys

# Snapshot cleanup sends SIGTERM to the whole hook process group as the polite
# shutdown signal before the hard SIGKILL deadline. This hook is a finite
# downloader, so treating SIGTERM as "stop now" corrupts the normal contract:
# an in-flight download becomes a failed ArchiveResult even though cleanup would
# have allowed it to finish within the hook timeout. Installing SIG_IGN before
# any heavy imports or subprocess creation also makes downloader children inherit
# the same disposition across exec, so the whole process group either finishes
# its work and exits normally or is stopped by the later SIGKILL deadline.
signal.signal(signal.SIGTERM, signal.SIG_IGN)

if any(arg == "--url" or arg.startswith("--url=") for arg in sys.argv[1:]):
    print("papers-dl search started", flush=True)

import os
import json
import re
import subprocess
import threading
import time
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import unquote, urlsplit
from urllib.request import urlopen

from abx_plugins.plugins.base.download_cache import DownloadCache
from abx_plugins.plugins.base.utils import (
    emit_archive_result_record,
    find_article_html_source,
    has_failed_source_navigation,
    build_request,
    is_non_html_document,
    load_config,
)

import rich_click as click


# Extractor metadata
PLUGIN_NAME = "papersdl"
BIN_NAME = "papers-dl"
PLUGIN_DIR = Path(__file__).resolve().parent.name
PATCHES_DIR = Path(__file__).resolve().with_name("papers-dl-patches")
PAPERSDL_ENV = {
    **os.environ,
    "PYTHONPATH": os.pathsep.join(
        [
            str(PATCHES_DIR),
            *filter(None, os.environ.get("PYTHONPATH", "").split(os.pathsep)),
        ],
    ),
}
CONFIG = load_config()
SNAP_DIR = Path(CONFIG.SNAP_DIR or ".").resolve()
OUTPUT_DIR = SNAP_DIR / PLUGIN_DIR
OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
os.chdir(OUTPUT_DIR)
ARXIV_ID = r"(?:\d{4}\.\d{4,5}|[a-z-]+(?:\.[a-z]+)?/\d{7})(?:v\d+)?"


def extract_doi_from_url(url: str) -> str | None:
    """Extract DOI from common paper URLs."""
    # Match DOI pattern in URL
    doi_pattern = r"10\.\d{4,}/[^\s]+"
    match = re.search(doi_pattern, unquote(urlsplit(url).path))
    if match:
        return match.group(0)
    return None


def extract_arxiv_id_from_doi(doi: str) -> str | None:
    """Extract arXiv identifier from arXiv DOI format."""
    match = re.fullmatch(rf"10\.48550/arXiv\.({ARXIV_ID})", doi, re.IGNORECASE)
    if not match:
        return None
    return match.group(1)


def extract_arxiv_id_from_url(url: str) -> str | None:
    """Extract arXiv identifier from common arxiv.org URL paths."""
    match = re.search(
        rf"arxiv\.org/(?:abs|pdf|html)/({ARXIV_ID})",
        unquote(url),
        re.IGNORECASE,
    )
    if not match:
        return None
    return match.group(1)


class PaperReferences(HTMLParser):
    """Collect article text and citation links without script/style contents."""

    # Keep inline tags contiguous (e.g. a DOI containing <em>), but do not
    # join adjacent blocks into a fabricated citation.
    BLOCK_TAGS = {"p", "div", "li", "td", "dt", "dd", "h1", "h2", "h3"}

    def __init__(self):
        super().__init__()
        self.references: list[str] = []
        self.text: list[str] = []
        self.ignored_tag: str | None = None

    def handle_starttag(self, tag, attrs):
        if tag in {"script", "style"}:
            self.ignored_tag = tag
        if self.ignored_tag:
            return
        attrs = dict(attrs)
        href = attrs.get("href")
        if tag in {"a", "link"} and href:
            self.references.append(unquote(href))
        if tag == "meta":
            name = (attrs.get("name") or attrs.get("property") or "").lower()
            value = attrs.get("content") or ""
            if name == "citation_arxiv_id":
                self.references.append(f"arXiv:{value}")
            elif name in {
                "citation_doi",
                "dc.identifier",
                "dc.identifier.doi",
                "prism.doi",
            }:
                self.references.append(value)
        if tag == "br" or tag in self.BLOCK_TAGS:
            self.text.append("\n")

    def handle_endtag(self, tag):
        if tag == self.ignored_tag:
            self.ignored_tag = None
        if not self.ignored_tag and tag in self.BLOCK_TAGS:
            self.text.append("\n")

    def handle_data(self, data):
        if not self.ignored_tag:
            self.text.append(data)


def normalize_identifier(identifier: str) -> str:
    """Remove citation punctuation and unify arXiv DOI/URL/text references."""
    identifier = identifier.strip().rstrip(".,;:")
    while identifier.endswith(")") and identifier.count(")") > identifier.count("("):
        identifier = identifier[:-1].rstrip(".,;:")
    arxiv_id = extract_arxiv_id_from_doi(identifier)
    if arxiv_id:
        return f"arXiv:{arxiv_id.lower()}"
    return identifier.lower()


def find_paper_identifiers(url: str, binary: str, deadline: float) -> list[str]:
    """Keep direct paper URLs fast; otherwise discover citations in article HTML."""
    # Preserve an explicitly requested bioRxiv/medRxiv version in its URL.
    if (urlsplit(url).hostname or "").removeprefix("www.") in {
        "biorxiv.org",
        "medrxiv.org",
    }:
        if extract_doi_from_url(url):
            return [url]
    doi = extract_doi_from_url(url)
    arxiv_id = extract_arxiv_id_from_url(url)
    if doi or arxiv_id:
        return [normalize_identifier(doi or f"arXiv:{arxiv_id}")]

    source = find_article_html_source()
    if source:
        content = Path(source).read_text(encoding="utf-8", errors="replace")
    elif is_non_html_document() or has_failed_source_navigation(url, SNAP_DIR):
        return []
    else:
        # IRIs (/über) and URL credentials need the shared request builder.
        request = build_request(url, headers={"User-Agent": CONFIG.USER_AGENT})
        with urlopen(
            request,
            timeout=max(0.001, deadline - time.monotonic()),
        ) as response:
            if response.headers.get_content_type() not in {
                "text/html",
                "application/xhtml+xml",
            }:
                return []
            content = response.read().decode(
                response.headers.get_content_charset() or "utf-8",
                errors="replace",
            )

    parser = PaperReferences()
    parser.feed(content)
    text = "\n".join([*parser.references, "".join(parser.text)])
    # papers-dl's parser recognizes arXiv: identifiers, but not arxiv.org links.
    text = re.sub(
        rf"(?:https?://)?(?:www\.)?arxiv\.org/(?:abs|pdf|html)/({ARXIV_ID})(?:\.pdf)?",
        r"arXiv:\1",
        text,
        flags=re.IGNORECASE,
    )
    text = re.sub(r"arxiv:\s+", "arXiv:", text, flags=re.IGNORECASE)
    parsed = subprocess.run(
        [binary, "parse", "--match", "doi", "--match", "arxiv", "--format", "jsonl"],
        input=text,
        capture_output=True,
        text=True,
        env=PAPERSDL_ENV,
        timeout=max(0.001, deadline - time.monotonic()),
        check=True,
    )
    identifiers = {}
    for line in parsed.stdout.splitlines():
        # Dependency warnings and the CLI's "No papers found" are not identifiers.
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(record, dict) or record.get("type") not in {"doi", "arxiv"}:
            continue
        identifier = normalize_identifier(record["id"])
        if identifier:
            identifiers.setdefault(identifier.casefold(), identifier)
    return list(identifiers.values())


def pdf_file_versions(output_dir: Path) -> dict[Path, tuple[int, int]]:
    """Record PDF writes, including replacements of a previous capture's files.

    Scandir reuses directory-entry metadata and avoids repeatedly resolving
    every archived path through a potentially remote filesystem.
    """
    versions = {}
    with os.scandir(output_dir) as entries:
        for entry in entries:
            if not entry.name.lower().endswith(".pdf") or not entry.is_file():
                continue
            info = entry.stat()
            if info.st_size:
                versions[Path(entry.path)] = (info.st_mtime_ns, info.st_size)
    return versions


def save_paper(
    identifier: str,
    binary: str,
    deadline: float,
    cache: DownloadCache,
) -> tuple[bool, int, str]:
    """
    Download paper using papers-dl.

    Returns: (success, downloaded_file_count, error_message)
    """
    # Get config from env
    config = load_config()
    papersdl_args = config.PAPERSDL_ARGS
    papersdl_args_extra = config.PAPERSDL_ARGS_EXTRA
    timed_out = (False, 0, f"Timed out after {config.PAPERSDL_TIMEOUT} seconds")

    # Output directory is current directory (hook already runs in output dir)
    output_dir = Path(OUTPUT_DIR)
    files_before = pdf_file_versions(output_dir)

    # Build command - papers-dl <args> <identifier> -o <output_dir>
    cmd = [binary, *papersdl_args, identifier, "-o", str(output_dir)]

    if papersdl_args_extra:
        cmd.extend(papersdl_args_extra)
    elif identifier.lower().startswith("arxiv:"):
        cmd.extend(["--providers", "arxiv"])

    try:
        if time.monotonic() >= deadline:
            return timed_out
        print(f"Downloading paper: {identifier}", file=sys.stderr)
        output_lines: list[str] = []
        if time.monotonic() >= deadline:
            return timed_out
        process = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
            env={**PAPERSDL_ENV, "UNPAYWALL_EMAIL": config.PAPERSDL_UNPAYWALL_EMAIL},
        )

        def _read_output() -> None:
            if not process.stdout:
                return
            for line in process.stdout:
                output_lines.append(line)
                sys.stderr.write(line)

        reader = threading.Thread(target=_read_output, daemon=True)
        reader.start()

        try:
            # Inventory and child startup already spent part of the hook budget.
            process.wait(timeout=max(0.0, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()
            reader.join(timeout=1)
            # Keep any bytes for inspection, but a killed writer may have left
            # only the beginning of a PDF. Never promote that to success.
            return timed_out

        reader.join(timeout=1)
        combined_output = "".join(output_lines)
        downloaded_files = [
            path
            for path, version in pdf_file_versions(output_dir).items()
            if files_before.get(path) != version
        ]

        if downloaded_files:
            if process.returncode:
                return (
                    False,
                    0,
                    f"papers-dl exited with code {process.returncode}; "
                    f"retained {len(downloaded_files)} incomplete or unverified PDF file(s): "
                    f"{combined_output[-300:]}",
                )
            cache.remember(downloaded_files)
            return True, len(downloaded_files), ""
        else:
            stderr = combined_output
            stdout = combined_output

            # A clean empty search is noresults; text in a failed command must
            # not hide its exit status (e.g. a DNS host "not found" error).
            if process.returncode == 0:
                return (
                    True,
                    0,
                    "",
                )  # papers-dl exited cleanly, just no paper - success

            return False, 0, f"papers-dl error: {stderr[-300:] or stdout[-300:]}"

    except subprocess.TimeoutExpired:
        return timed_out
    except Exception as e:
        return False, 0, f"{type(e).__name__}: {e}"


@click.command(
    context_settings={"ignore_unknown_options": True, "allow_extra_args": True},
)
@click.option("--url", required=True, help="URL to download paper from")
def main(url: str):
    """Download scientific paper from a URL using papers-dl."""
    downloaded_count = 0
    error = ""

    try:
        # Check if papers-dl is enabled
        config = load_config()

        if not config.PAPERSDL_ENABLED:
            print("Skipping papers-dl (PAPERSDL_ENABLED=False)", file=sys.stderr)
            emit_archive_result_record("skipped", "PAPERSDL_ENABLED=False")
            sys.exit(0)

        binary = config.PAPERSDL_BINARY

        deadline = time.monotonic() + config.PAPERSDL_TIMEOUT
        identifiers = find_paper_identifiers(url, binary, deadline)
        errors = []
        already_archived = 0
        for identifier in identifiers:
            if time.monotonic() >= deadline:
                errors.append(f"Timed out after {config.PAPERSDL_TIMEOUT} seconds")
                break
            # Re-scan citations on every visit. Only the individual paper is reusable.
            cache = DownloadCache(
                OUTPUT_DIR,
                config.PAPERSDL_CACHE_TTL,
                identifier,
                config.PAPERSDL_ARGS,
                config.PAPERSDL_ARGS_EXTRA,
            )
            if reused := cache.restore():
                downloaded_count += len(reused)
                continue
            if cache.same_schedule:
                already_archived += 1
                continue
            success, count, error = save_paper(identifier, binary, deadline, cache)
            downloaded_count += count
            if not success:
                errors.append(f"{identifier}: {error}")

        if not errors:
            # Success - emit ArchiveResult
            pdfs = sorted(path.name for path in OUTPUT_DIR.glob("*.pdf"))
            status = "noresults" if downloaded_count == 0 else "succeeded"
            # Cited papers whose PDF no provider could supply are not absent.
            cited = ", ".join(identifiers[:3]) + (
                ", ..." if len(identifiers) > 3 else ""
            )
            emit_archive_result_record(
                status,
                (
                    f"{PLUGIN_DIR}/{pdfs[0]}"
                    if len(pdfs) == 1
                    else f"{downloaded_count} PDFs downloaded"
                    if downloaded_count
                    else f"Already archived {already_archived} of {len(identifiers)} papers"
                    if already_archived
                    else f"Found {len(identifiers)} paper{'' if len(identifiers) == 1 else 's'}, none downloadable: {cited}"
                    if identifiers
                    else "No papers found"
                ),
            )
            sys.exit(0)
        else:
            error = "; ".join(errors)
            print(f"ERROR: {error}", file=sys.stderr)
            emit_archive_result_record("failed", error or "")
            sys.exit(1)

    except Exception as e:
        error = f"{type(e).__name__}: {e}"
        print(f"ERROR: {error}", file=sys.stderr)
        emit_archive_result_record("failed", error)
        sys.exit(1)


if __name__ == "__main__":
    main()

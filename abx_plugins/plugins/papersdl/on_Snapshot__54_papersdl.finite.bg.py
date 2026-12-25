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
import tempfile
import hashlib
import filecmp
from concurrent.futures import ThreadPoolExecutor
import time
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import unquote

from abx_plugins.plugins.papersdl import (
    ARXIV_ID,
    direct_paper_identifier,
    is_acl_anthology_paper,
    normalize_identifier,
)
from urllib.request import urlopen

from abx_plugins.plugins.base.download_cache import DownloadCache, detach_shared_files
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


class PaperReferences(HTMLParser):
    """Collect article text and citation links without script/style contents."""

    # NIST follows each DOI with an SVG accessibility label. ACM puts
    # the DOI, volume, pages and publication date in adjacent spans.
    # Separate citation fields but preserve inline emphasis within a DOI.
    BLOCK_TAGS = {
        "p",
        "div",
        "li",
        "td",
        "dt",
        "dd",
        "h1",
        "h2",
        "h3",
        "h4",
        "h5",
        "h6",
        "a",
        "svg",
        "title",
        "desc",
        "text",
        "span",
        "sup",
        "sub",
        "label",
        "button",
        "cite",
        "pre",
        "figcaption",
        "section",
        "article",
        "th",
    }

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
        # Split labels even in unstyled spans. A span immediately after
        # the DOI prefix, however, can contain the suffix itself.
        if tag == "span" and self.text and re.search(r"10\.\d{4,9}/$", self.text[-1]):
            return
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


def find_paper_identifiers(url: str, binary: str, deadline: float) -> list[str]:
    """Keep direct paper URLs fast; otherwise discover citations in article HTML."""
    if identifier := direct_paper_identifier(url):
        return [identifier]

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
    # Only DOI and arXiv matches are requested below. After rewriting
    # arxiv.org links, every pattern in papers-dl starts with one of
    # these prefixes. Keep its permissive DOI separator and leave all
    # candidate validation to the provider.
    if not re.search(r"10.\d{4,9}/|arxiv:", text, re.IGNORECASE):
        return []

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


publish_lock = threading.Lock()


def publish_papers(directory: Path) -> list[Path]:
    # Each fetch writes and renames files independently. A before/after scan
    # of the shared output would mix up cache entries for overlapping papers
    # and rescan an entire bibliography for every citation.
    files = []
    for path in directory.iterdir():
        # Publisher titles can wrap across lines. Common ZIP tools drop
        # newlines on extraction, leaving the saved preview pointing nowhere.
        target = OUTPUT_DIR / re.sub(r"\s*[\r\n\t]\s*", " ", path.name)
        # Different DOIs can have the same title. Keep both, using the
        # downloader's content-based filename when the title is taken.
        # Serialize only publication, never provider requests or PDF parsing.
        with publish_lock:
            if target.exists() and not filecmp.cmp(path, target, shallow=False):
                with path.open("rb") as stream:
                    digest = hashlib.file_digest(stream, "md5").hexdigest()
                target = OUTPUT_DIR / f"{digest}{path.suffix}"
            path.replace(target)
        if target.suffix.lower() == ".pdf" and target.stat().st_size:
            files.append(target)
    directory.rmdir()
    return files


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
    papersdl_args = CONFIG.PAPERSDL_ARGS
    papersdl_args_extra = CONFIG.PAPERSDL_ARGS_EXTRA
    timed_out = (False, 0, f"Timed out after {CONFIG.PAPERSDL_TIMEOUT} seconds")

    if time.monotonic() >= deadline:
        return timed_out
    output_dir = Path(tempfile.mkdtemp(dir=OUTPUT_DIR))

    # Build command - papers-dl <args> <identifier> -o <output_dir>
    cmd = [binary, *papersdl_args, identifier, "-o", str(output_dir)]

    if papersdl_args_extra:
        cmd.extend(papersdl_args_extra)
    elif is_acl_anthology_paper(identifier) and not any(
        arg == "--providers" or arg.startswith(("--providers=", "-p"))
        for arg in papersdl_args
    ):
        # The Anthology hosts the authoritative PDF, even without a DOI.
        cmd.extend(["--providers", "publisher"])
    elif identifier.lower().startswith("arxiv:"):
        cmd.extend(["--providers", "arxiv"])

    try:
        # One write keeps concurrent citation diagnostics on separate lines.
        sys.stderr.write(f"Downloading paper: {identifier}\n")
        output_tail = ""
        process = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
            env={**PAPERSDL_ENV, "UNPAYWALL_EMAIL": CONFIG.PAPERSDL_UNPAYWALL_EMAIL},
        )

        def _read_output() -> None:
            nonlocal output_tail
            if not process.stdout:
                return
            for line in process.stdout:
                output_tail = (output_tail + line)[-300:]
                sys.stderr.write(line)

        reader = threading.Thread(target=_read_output, daemon=True)
        reader.start()

        try:
            # Every citation shares the original discovery and download deadline.
            process.wait(timeout=max(0.0, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()
            reader.join(timeout=1)
            publish_papers(output_dir)
            # Keep any bytes for inspection, but a killed writer may have left
            # only the beginning of a PDF. Never promote that to success.
            return timed_out

        reader.join(timeout=1)
        downloaded_files = publish_papers(output_dir)

        if downloaded_files:
            if process.returncode:
                return (
                    False,
                    0,
                    f"papers-dl exited with code {process.returncode}; "
                    f"retained {len(downloaded_files)} incomplete or unverified PDF file(s): "
                    f"{output_tail}",
                )
            cache.remember(downloaded_files)
            return True, len(downloaded_files), ""

        # A provider's "not found" error must not hide its nonzero exit.
        if process.returncode:
            return False, 0, f"papers-dl error: {output_tail}"
        return True, 0, ""

    except subprocess.TimeoutExpired:
        return timed_out
    except Exception as e:
        # A failed exec leaves an empty staging directory. Preserve any
        # unpublished files if the underlying failure was a filesystem error.
        if output_dir.exists() and not any(output_dir.iterdir()):
            output_dir.rmdir()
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

        if not CONFIG.PAPERSDL_ENABLED:
            print("Skipping papers-dl (PAPERSDL_ENABLED=False)", file=sys.stderr)
            emit_archive_result_record("skipped", "PAPERSDL_ENABLED=False")
            sys.exit(0)

        binary = CONFIG.PAPERSDL_BINARY

        deadline = time.monotonic() + CONFIG.PAPERSDL_TIMEOUT
        identifiers = find_paper_identifiers(url, binary, deadline)
        errors = []
        detach_shared_files(OUTPUT_DIR)
        pending = {}
        for identifier in identifiers:
            if time.monotonic() >= deadline:
                errors.append(f"Timed out after {CONFIG.PAPERSDL_TIMEOUT} seconds")
                break
            # Re-scan citations on every visit. Only the individual paper is reusable.
            cache = DownloadCache(
                OUTPUT_DIR,
                CONFIG.PAPERSDL_CACHE_TTL,
                identifier,
                CONFIG.PAPERSDL_ARGS,
                CONFIG.PAPERSDL_ARGS_EXTRA,
            )
            if reused := cache.restore():
                downloaded_count += len(reused)
                continue
            pending[identifier] = cache

        # Large articles can cite dozens of papers. Overlap network waits,
        # but avoid launching one full papers-dl interpreter per citation at
        # once alongside Chrome. Restore cache hits before publishing files.
        with ThreadPoolExecutor(max_workers=4) as pool:
            jobs = {
                identifier: pool.submit(save_paper, identifier, binary, deadline, cache)
                for identifier, cache in pending.items()
            }
            for identifier, job in jobs.items():
                success, count, error = job.result()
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

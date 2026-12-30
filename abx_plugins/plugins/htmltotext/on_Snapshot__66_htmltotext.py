#!/usr/bin/env -S abxpkg run --script python3
# /// script
# requires-python = ">=3.12"
# ///
#
# Convert HTML to plain text for search indexing.
# Reads HTML from other extractors (wget, singlefile, dom) and converts to plain text for full-text search.
#
# Usage:
#     ./on_Snapshot__66_htmltotext.py --url=<url> > events.jsonl

import sys
import os
import re
from html.parser import HTMLParser
from pathlib import Path

from abx_plugins.plugins.base.utils import (
    emit_archive_result_record,
    find_html_source,
    is_non_html_document,
    load_config,
    write_text_atomic,
)
from abx_plugins.plugins.staticfile.utils import has_staticfile_output

import rich_click as click


# Extractor metadata
PLUGIN_NAME = "htmltotext"
PLUGIN_DIR = Path(__file__).resolve().parent.name
CONFIG = load_config()
SNAP_DIR = Path(CONFIG.SNAP_DIR or ".").resolve()
OUTPUT_DIR = SNAP_DIR / PLUGIN_DIR
OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
os.chdir(OUTPUT_DIR)
OUTPUT_FILE = "htmltotext.txt"


class HTMLTextExtractor(HTMLParser):
    """Extract text content from HTML, ignoring scripts/styles."""

    def __init__(self):
        super().__init__()
        self.result = []
        self.skip_tags = {"script", "style", "head", "meta", "link", "noscript"}
        self.current_tag = None

    def handle_starttag(self, tag, attrs):
        self.current_tag = tag.lower()

    def handle_endtag(self, tag):
        self.current_tag = None

    def handle_data(self, data):
        if self.current_tag not in self.skip_tags:
            text = data.strip()
            if text:
                self.result.append(text)

    def get_text(self) -> str:
        return " ".join(self.result)


def html_to_text(source: Path) -> str:
    """Convert HTML to plain text."""
    parser = HTMLTextExtractor()
    try:
        # One emoji can widen hundreds of MB of inline SingleFile CSS to
        # four bytes per character. Feed the parser incrementally at tags:
        # handle_data strips and joins text, so cutting a word adds a space.
        pending = []
        with source.open(errors="ignore") as page:
            while chunk := page.read(1024**2):
                # Finish the current tag, including any large inline style,
                # before splitting. Otherwise HTMLParser retains its unfinished
                # data while the next block is being decoded.
                if pending and (end := chunk.rfind("><")) >= 0:
                    pending.append(chunk[: end + 1])
                    block = "".join(pending)
                    pending.clear()
                    parser.feed(block)
                    del block
                    chunk = chunk[end + 1 :]
                pending.append(chunk)
        block = "".join(pending)
        pending.clear()
        parser.feed(block)
        # HTMLParser buffers a trailing character reference until EOF.
        parser.close()
        return parser.get_text()
    except OSError:
        raise
    except Exception:
        # Only malformed markup needs the whole document for regex fallback.
        html = source.read_text(errors="ignore")
        text = re.sub(
            r"<script[^>]*>.*?</script>",
            "",
            html,
            flags=re.DOTALL | re.IGNORECASE,
        )
        text = re.sub(
            r"<style[^>]*>.*?</style>",
            "",
            text,
            flags=re.DOTALL | re.IGNORECASE,
        )
        text = re.sub(r"<[^>]+>", " ", text)
        text = re.sub(r"\s+", " ", text)
        return text.strip()


def extract_htmltotext(url: str) -> tuple[str, str]:
    """
    Extract plain text from HTML sources.

    Returns: (success, output_path, error_message)
    """
    if has_staticfile_output():
        return "noresults", "staticfile already handled"
    if is_non_html_document():
        return "noresults", "Browser document is not HTML"

    # Find HTML source from other extractors
    source = find_html_source()
    if not source:
        from abx_plugins.plugins.base.wacz import find_wacz_html_source

        source = find_wacz_html_source(url)
    if not source or not Path(source).stat().st_size:
        return "noresults", "No HTML source found"

    # Convert HTML to text
    text = html_to_text(Path(source))

    if not text or len(text) < 10:
        return "noresults", "No meaningful text extracted"

    # Output directory is current directory (hook already runs in output dir)
    output_dir = Path(OUTPUT_DIR)
    output_path = output_dir / OUTPUT_FILE
    write_text_atomic(output_path, text)

    return "succeeded", f"{PLUGIN_DIR}/{OUTPUT_FILE}"


@click.command(
    context_settings={"ignore_unknown_options": True, "allow_extra_args": True},
)
@click.option("--url", required=True, help="URL that was archived")
def main(url: str):
    """Convert HTML to plain text for search indexing."""
    if not CONFIG.HTMLTOTEXT_ENABLED:
        emit_archive_result_record("skipped", "HTMLTOTEXT_ENABLED=False")
        return

    try:
        # Run extraction
        print("HTML-to-text extraction started", file=sys.stderr, flush=True)
        status, output = extract_htmltotext(url)
        if status == "failed":
            print(f"ERROR: {output}", file=sys.stderr)
        emit_archive_result_record(status, output)
        sys.exit(0 if status != "failed" else 1)

    except Exception as e:
        error = f"{type(e).__name__}: {e}"
        print(f"ERROR: {error}", file=sys.stderr)
        emit_archive_result_record("failed", error)
        sys.exit(1)


if __name__ == "__main__":
    main()

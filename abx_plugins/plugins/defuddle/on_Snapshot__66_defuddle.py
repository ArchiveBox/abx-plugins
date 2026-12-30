#!/usr/bin/env -S abxpkg run --script --deps-from=./config.json:required_binaries python3
# /// script
# requires-python = ">=3.12"
# ///
#
# Extract article content using Defuddle.

import sys
import argparse
import html
import json
import os
import re
import shutil
import subprocess
from pathlib import Path

from abx_plugins.plugins.base.utils import (
    load_config,
    emit_archive_result_record,
    is_non_html_document,
    write_text_atomic,
    find_article_html_source,
    preserve_article_image_dimensions,
)
from abx_plugins.plugins.staticfile.utils import has_staticfile_output

PLUGIN_DIR = Path(__file__).resolve().parent.name
# The shebang provisions Defuddle. Parsing saved HTML needs neither the
# browser binaries inherited from DOM nor the persona's HTTP identity.
CONFIG = load_config(hydrate_binaries=False, hydrate_user_agent=False)
SNAP_DIR = Path(CONFIG.SNAP_DIR or ".").resolve()
OUTPUT_DIR = SNAP_DIR / PLUGIN_DIR
OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
os.chdir(OUTPUT_DIR)
HTML_FILE = "content.html"
TEXT_FILE = "content.txt"
MARKDOWN_FILE = "content.md"
METADATA_FILE = "article.json"

_PARSER_API_SCRIPT = r"""
import fs from 'node:fs';
import {createRequire} from 'node:module';
import {Defuddle} from 'defuddle/node';
// Use the hook's NODE_PATH for the declared package. ESM import ignores it.
const {parseHTML} = createRequire(import.meta.url)('linkedom');
const {document} = parseHTML(fs.readFileSync(process.argv[1], 'utf8'));
// Saved linkedom documents have no URL. Give the parser the original address
// so its own resolver preserves relative links, base elements and fragments.
Defuddle(document, process.argv[2], {separateMarkdown: true, removeSmallImages: false})
    .then(result => {
        const parsed = parseHTML(`<html><body>${result.content}</body></html>`);
        if (!parsed.document.body.textContent?.trim()) {
            throw new Error('No content could be extracted');
        }
        process.stdout.write(JSON.stringify(result));
    })
    .catch(error => {
        console.error(error && error.stack ? error.stack : error);
        process.exitCode = 1;
    });
"""


def extract_defuddle(url: str, binary: str) -> tuple[str, str]:
    if has_staticfile_output():
        return "noresults", "staticfile already handled"
    if is_non_html_document():
        return "noresults", "Browser document is not HTML"

    config = CONFIG
    timeout = config.DEFUDDLE_TIMEOUT
    defuddle_args = config.DEFUDDLE_ARGS
    defuddle_args_extra = config.DEFUDDLE_ARGS_EXTRA
    output_dir = Path(OUTPUT_DIR)
    html_source = find_article_html_source(url)
    if not html_source:
        return "noresults", "No HTML source found"

    try:
        if defuddle_args or defuddle_args_extra:
            cmd = [binary, *defuddle_args, "parse", html_source, *defuddle_args_extra]
            if "--json" not in cmd and "-j" not in cmd:
                cmd.append("--json")
        else:
            node = shutil.which(os.path.expanduser(config.NODE_BINARY))
            if not node:
                raise RuntimeError("Node.js is unavailable for captured HTML parsing")
            # The CLI cannot disable small-image removal, which treats percentage
            # widths as pixels and discards valuable images from saved articles.
            cmd = [
                node,
                "--input-type=module",
                "-e",
                _PARSER_API_SCRIPT,
                html_source,
                url,
            ]
        result = subprocess.run(
            cmd,
            capture_output=True,
            timeout=max(1, timeout - 5),
            text=True,
            cwd=Path(binary).resolve().parent
            if not (defuddle_args or defuddle_args_extra)
            else None,
        )

        if result.returncode != 0:
            err = (result.stderr or "").strip()
            if "Invalid string length" in err or "No content could be extracted" in err:
                return "noresults", "No content extracted"
            if err:
                return "failed", f"defuddle failed (exit={result.returncode}): {err}"
            return "failed", f"defuddle failed (exit={result.returncode})"

        raw_output = result.stdout.strip()
        html_content = ""
        text_content = ""
        metadata: dict[str, object] = {}

        try:
            parsed = json.loads(raw_output)
        except json.JSONDecodeError:
            parsed = None

        if isinstance(parsed, dict):
            html_content = str(parsed.get("content") or parsed.get("html") or "")
            text_content = str(
                parsed.get("textContent")
                or parsed.get("text")
                or parsed.get("markdown")
                or "",
            )
            metadata = {
                key: value
                for key, value in parsed.items()
                if key
                not in {
                    "content",
                    "html",
                    "textContent",
                    "text",
                    "markdown",
                    "contentMarkdown",
                }
            }
        elif raw_output:
            text_content = raw_output

        if text_content and not html_content:
            html_content = f"<pre>{html.escape(text_content)}</pre>"

        if not text_content and html_content:
            text_content = re.sub(r"<[^>]+>", " ", html_content)
            text_content = " ".join(text_content.split())

        if not text_content and not html_content:
            return "noresults", "No content extracted"

        html_content = preserve_article_image_dimensions(
            html_content,
            Path(html_source).read_text(encoding="utf-8", errors="replace"),
            url,
        )
        write_text_atomic(output_dir / HTML_FILE, html_content)
        write_text_atomic(output_dir / TEXT_FILE, text_content)
        if isinstance(parsed, dict) and parsed.get("contentMarkdown"):
            title = " ".join(str(parsed.get("title") or "").split())
            markdown = (f"# {title}\n\n" if title else "") + parsed["contentMarkdown"]
            write_text_atomic(output_dir / MARKDOWN_FILE, markdown)
        else:
            (output_dir / MARKDOWN_FILE).unlink(missing_ok=True)
        write_text_atomic(output_dir / METADATA_FILE, json.dumps(metadata, indent=2))
        from abx_plugins.plugins.jsonld import article_document

        write_text_atomic(
            output_dir / "Article.jsonld",
            json.dumps(article_document(url, metadata), ensure_ascii=False),
        )

        return "succeeded", f"{PLUGIN_DIR}/{HTML_FILE}"
    except subprocess.TimeoutExpired:
        return "failed", f"defuddle timed out after {max(1, timeout - 5)} seconds"
    except Exception as e:
        return "failed", f"{type(e).__name__}: {e}"


def main():
    try:
        parser = argparse.ArgumentParser()
        parser.add_argument("--url", required=True, help="URL to extract article from")
        args, _unknown = parser.parse_known_args()

        config = CONFIG

        if not config.DEFUDDLE_ENABLED:
            print("Skipping defuddle (DEFUDDLE_ENABLED=False)", file=sys.stderr)
            emit_archive_result_record("skipped", "DEFUDDLE_ENABLED=False")
            sys.exit(0)

        binary = shutil.which(config.DEFUDDLE_BINARY) or config.DEFUDDLE_BINARY
        print("Defuddle extraction started", file=sys.stderr, flush=True)
        status, output = extract_defuddle(args.url, binary)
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

#!/usr/bin/env -S abxpkg run --script python3
# /// script
# requires-python = ">=3.12"
# ///
"""
Sonic search backend - indexes snapshot content in Sonic server.

This hook runs after all extractors and indexes text content in Sonic.
Skipped when SEARCH_BACKEND_SONIC_ENABLED=False.

Usage: on_Snapshot__99_index_sonic.py --url=<url>

Environment variables:
    SEARCH_BACKEND_HOST_NAME: Sonic server host (default: 127.0.0.1)
    SEARCH_BACKEND_PORT: Sonic server port (default: 1491)
    SEARCH_BACKEND_PASSWORD: Sonic server password (default: SecretPassword)
    SONIC_COLLECTION: Collection name (default: archivebox)
    SONIC_BUCKET: Bucket name (default: snapshots)
"""

import sys
import json
import argparse
import os
import stat
import re
from importlib import import_module
from importlib.util import find_spec
from pathlib import Path
from typing import Any

from abx_plugins.plugins.base.search_text import clean_index_text, read_indexable_text
from abx_plugins.plugins.base.utils import (
    walk_output_dir,
    emit_archive_result_record,
    load_required_binary_from_config,
)
from abx_plugins.plugins.search_backend_sonic.daemon import (
    is_sonic_backend_enabled,
    load_sonic_config,
)


# Extractor metadata
PLUGIN_NAME = "index_sonic"
PLUGIN_DIR = Path(__file__).resolve().parent.name
CONFIG = load_sonic_config()
SNAP_DIR = Path(CONFIG.SNAP_DIR or ".").resolve()
# Update jobs run in scratch space so their outputs never alter a capture.
OUTPUT_DIR = Path(os.environ.get("OUTPUT_DIR") or SNAP_DIR / PLUGIN_DIR)
# File extensions eligible for full-text indexing
INDEXABLE_EXTENSIONS = {".txt", ".md"}
# These hooks emit extracted articles or native document exports as HTML.
# Raw browser/HTTP captures are not text extraction inputs to search.
HTML_TEXT_PLUGINS = {"readability", "defuddle", "mercury", "trafilatura"}
# Search is a bounded derivative; embedded media must not exhaust the capture
# worker. All limits count bytes after data URL / encoded-blob removal.
MAX_INDEX_FILE_SIZE = 16 * 1024 * 1024
MAX_INDEX_TOTAL_SIZE = 64 * 1024 * 1024
MAX_INDEX_TEXT_SIZE = 5 * 1024 * 1024
MIN_INDEX_TEXT_SIZE = 10 * 1024
MAX_FALLBACK_HTML_SIZE = 100 * 1024
MAX_FALLBACK_TEXT_SIZE = 256 * 1024
# Directories to skip (search backends themselves, executor artifacts, non-text plugins)
SKIP_DIRS = {"search_backend_sqlite", "search_backend_sonic", "search_backend_ripgrep"}
# Nested runtime/build/cache directories that are never snapshot content
SKIP_NESTED_DIRS = {".cache", ".venv", "__pycache__", "site-packages", "node_modules"}
SKIP_NESTED_SUFFIXES = (".dist-info", ".egg-info")
# Filename suffixes that are executor artifacts, not content
EXECUTOR_ARTIFACT_SUFFIXES = (".stdout.log", ".stderr.log", ".pid", ".sh", ".meta.json")


def get_text_size_kb(texts: list[str]) -> int:
    total_bytes = sum(len(text.encode("utf-8")) for text in texts)
    return (total_bytes + 1023) // 1024 if total_bytes > 0 else 0


def strip_html_tags(html: str) -> str:
    """Remove HTML tags, keeping text content."""
    html = re.sub(
        r"<script[^>]*>.*?</script>",
        "",
        html,
        flags=re.DOTALL | re.IGNORECASE,
    )
    html = re.sub(r"<style[^>]*>.*?</style>", "", html, flags=re.DOTALL | re.IGNORECASE)
    # Quoted `>` characters do not end tags; leaking srcset data URLs here
    # can send megabytes of image bytes to the text index.
    # Consume unquoted attributes as runs, not one backtracking frame per byte.
    html = re.sub(r"""<(?:[^>"']++|"[^"]*"|'[^']*')++>""", " ", html)
    html = html.replace("&nbsp;", " ").replace("&amp;", "&")
    html = html.replace("&lt;", "<").replace("&gt;", ">")
    html = html.replace("&quot;", '"')
    html = re.sub(r"\s+", " ", html)
    return html.strip()


def should_skip_plugin_dir(plugin_dir: Path) -> bool:
    """Skip search outputs and test/runtime environment trees inside SNAP_DIR."""
    name = plugin_dir.name
    return name in SKIP_DIRS or name.startswith(".") or name.endswith("_env")


def should_skip_nested_dir(name: str) -> bool:
    """Prune runtime/build artifacts before descending into their directories."""
    return (
        name.startswith(".")
        or name in SKIP_NESTED_DIRS
        or name.endswith(SKIP_NESTED_SUFFIXES)
    )


def find_indexable_content() -> list[tuple[str, str]]:
    """Auto-discover text content to index from all plugin output directories.

    Walks every subdirectory of SNAP_DIR and collects .txt, .md, .html, .htm
    files. Plain text and Markdown are discovered from any plugin; HTML is
    read first from article extractors and document exports. Small raw HTML
    is a fallback only when less than 10 KiB of cleaned extracted text exists.
    """
    results = []
    fallback_html = []
    input_bytes = 0
    text_bytes = 0
    snap_dir = SNAP_DIR

    def read_source(source_path: Path, is_html: bool, remaining: int) -> str:
        nonlocal input_bytes
        read_limit = min(MAX_INDEX_FILE_SIZE, MAX_INDEX_TOTAL_SIZE - input_bytes)
        if read_limit <= 0:
            return ""
        content = read_indexable_text(source_path, read_limit + 1)
        encoded = content.encode("utf-8")
        if len(encoded) > read_limit:
            print(
                f"Limiting {source_path}: search indexing limit ({read_limit} cleaned bytes)",
                file=sys.stderr,
            )
            content = encoded[:read_limit].decode("utf-8", errors="ignore")
        input_bytes += min(len(encoded), read_limit)
        if is_html:
            content = strip_html_tags(content)
        return (
            clean_index_text(content)
            .strip()
            .encode("utf-8")[:remaining]
            .decode("utf-8", errors="ignore")
        )

    if not snap_dir.is_dir():
        return results

    for plugin_dir in sorted(snap_dir.iterdir()):
        extractor = plugin_dir.name
        if should_skip_plugin_dir(plugin_dir):
            continue
        # The boundary is the snapshot, not this plugin: response-file aliases
        # are valid inputs. Private .persona state is excluded even inside it.
        # Validate root aliases before walking, or indexing could copy secrets
        # into search results even when replay rejects the source.
        plugin_stat = plugin_dir.lstat()
        resolved_plugin = plugin_dir
        if stat.S_ISLNK(plugin_stat.st_mode):
            resolved_plugin = plugin_dir.resolve()
            if not resolved_plugin.is_relative_to(snap_dir) or any(
                part.casefold() == ".persona"
                for part in resolved_plugin.relative_to(snap_dir).parts
            ):
                continue
            if not resolved_plugin.is_dir():
                continue
        elif not stat.S_ISDIR(plugin_stat.st_mode):
            continue

        # Provider hooks publish native document exports under files/ together
        # with downloads.json. Those HTML documents are extracted content too.
        has_document_exports = (resolved_plugin / "downloads.json").is_file()

        # Match rglob's symlink behavior: follow a plugin-root alias and file
        # aliases, but never recurse through nested directory symlinks.
        # Path.walk lists links as files so unrelated extensions can be
        # rejected before fetching any link targets from remote storage.
        for directory, dirnames, filenames in walk_output_dir(plugin_dir):
            dirnames[:] = [
                name for name in dirnames if not should_skip_nested_dir(name)
            ]
            for filename in sorted(filenames):
                match = directory / filename
                is_html = match.suffix.lower() in (".html", ".htm")
                is_primary = True
                if is_html:
                    is_document_export = (
                        has_document_exports
                        and match.relative_to(plugin_dir).parts[0] == "files"
                    )
                    is_primary = (
                        resolved_plugin.name in HTML_TEXT_PLUGINS or is_document_export
                    )
                elif not filename.lower().endswith(tuple(INDEXABLE_EXTENSIONS)):
                    continue
                if any(match.name.endswith(s) for s in EXECUTOR_ARTIFACT_SUFFIXES):
                    continue
                # Path.walk does not follow nested directory links. Only root
                # aliases and file links need resolution; ordinary files reuse
                # one lstat for their type and size on slow archive storage.
                # stat would hide the link itself; resolving every normal file
                # would repeat metadata reads for every ancestor directory.
                resolved = resolved_plugin / match.relative_to(plugin_dir)
                try:
                    source_stat = resolved.lstat()
                    if stat.S_ISLNK(source_stat.st_mode):
                        resolved = resolved.resolve()
                        if not resolved.is_relative_to(snap_dir) or any(
                            part.casefold() == ".persona"
                            for part in resolved.relative_to(snap_dir).parts
                        ):
                            continue
                        source_stat = resolved.stat()
                except (OSError, RuntimeError):
                    continue
                if not stat.S_ISREG(source_stat.st_mode) or source_stat.st_size == 0:
                    continue

                source_id = f"{extractor}/{match.relative_to(plugin_dir).as_posix()}"
                if not is_primary:
                    fallback_html.append((source_id, resolved))
                    continue
                try:
                    content = read_source(
                        resolved,
                        is_html,
                        MAX_INDEX_TEXT_SIZE - text_bytes,
                    )
                    if content:
                        results.append((source_id, content))
                        text_bytes += len(content.encode("utf-8"))
                        if text_bytes >= MAX_INDEX_TEXT_SIZE:
                            return results
                except (OSError, UnicodeError):
                    continue

    if text_bytes < MIN_INDEX_TEXT_SIZE:
        fallback_bytes = 0
        for source_id, resolved in fallback_html:
            try:
                # Admission is based on cleaned HTML, not embedded-media size.
                html = read_indexable_text(resolved, MAX_FALLBACK_HTML_SIZE)
                if len(html.encode("utf-8")) >= MAX_FALLBACK_HTML_SIZE:
                    continue
                content = clean_index_text(strip_html_tags(html)).strip()
                content = content.encode("utf-8")[
                    : MAX_FALLBACK_TEXT_SIZE - fallback_bytes
                ].decode("utf-8", errors="ignore")
                if content:
                    results.append((source_id, content))
                    fallback_bytes += len(content.encode("utf-8"))
                    if fallback_bytes >= MAX_FALLBACK_TEXT_SIZE:
                        break
            except (OSError, UnicodeError):
                continue

    return results


def _metadata_values(raw_value: Any, *, split_tags: bool = False) -> list[str]:
    if raw_value is None:
        return []
    if isinstance(raw_value, (list, tuple, set)):
        values = raw_value
    elif split_tags:
        values = re.split(r"[,\n]", str(raw_value))
    else:
        values = [raw_value]
    cleaned = []
    for value in values:
        text = re.sub(r"\s+", " ", str(value or "")).strip()
        if text:
            cleaned.append(text)
    return cleaned


def build_metadata_content(
    url: str,
    snapshot_id: str,
) -> str:
    """Read archived metadata from the snapshot manifest, never process config."""
    metadata = {}
    index_path = SNAP_DIR / "index.jsonl"
    if index_path.is_file():
        raw_metadata = read_indexable_text(index_path, MAX_INDEX_FILE_SIZE + 1)
        if len(raw_metadata.encode("utf-8")) > MAX_INDEX_FILE_SIZE:
            print(
                f"Skipping {index_path}: search indexing limit ({MAX_INDEX_FILE_SIZE} bytes)",
                file=sys.stderr,
            )
        else:
            for line in raw_metadata.splitlines():
                if not line.strip():
                    continue
                record = json.loads(line)
                if (
                    record.get("type") == "Snapshot"
                    and str(record.get("id")) == snapshot_id
                ):
                    metadata.update(record)
    values = [
        *_metadata_values(url),
        *_metadata_values(metadata.get("title")),
        *_metadata_values(metadata.get("tags"), split_tags=True),
    ]
    return (
        clean_index_text("\n".join(dict.fromkeys(values)))
        .encode("utf-8")[:MAX_INDEX_TEXT_SIZE]
        .decode("utf-8", errors="ignore")
    )


def escape_sonic_backslashes(text: str) -> str:
    """Preserve existing backslashes through sonic-client's quote escaping.

    sonic-client escapes double quotes but leaves backslashes untouched. A
    source sequence of backslash + quote therefore becomes an even number of
    escapes on the wire, which Sonic reads as the end of the text argument and
    parses any remaining content as metadata. Double existing backslashes
    first; sonic-client then escapes quotes, producing the correct odd escape
    count at embedded quotes.
    """
    return text.replace("\\", "\\\\")


def index_in_sonic(snapshot_id: str, texts: list[str], config: Any) -> None:
    """Index texts in Sonic."""
    sonic = import_module("sonic")
    ingest_client: Any = sonic.IngestClient
    with ingest_client(
        config.SEARCH_BACKEND_SONIC_HOST_NAME,
        config.SEARCH_BACKEND_SONIC_PORT,
        config.SEARCH_BACKEND_SONIC_PASSWORD,
    ) as ingest:
        # Flush existing content
        try:
            ingest.flush_object(
                config.SEARCH_BACKEND_SONIC_COLLECTION,
                config.SEARCH_BACKEND_SONIC_BUCKET,
                snapshot_id,
            )
        except Exception:
            pass

        # Sonic's buffer limit is for the complete UTF-8 command on the wire,
        # including identifiers and sonic-client's quoting/escaping.
        content = " ".join(texts)
        # IngestClient.bufsize stays zero; the handshake populates the pooled
        # connection instead. Reuse its formatter so byte accounting matches
        # the command that push() actually sends, including its trailing field.
        connection = ingest.get_active_connection()
        try:
            max_command_bytes = int(connection.bufsize)
            format_command = connection._format_command
        finally:
            ingest.pool.release(connection)
        quote_text = import_module("sonic.client").quote_text
        collection = config.SEARCH_BACKEND_SONIC_COLLECTION
        bucket = config.SEARCH_BACKEND_SONIC_BUCKET

        def wire_bytes(chunk: str) -> int:
            command = format_command(
                "PUSH",
                collection,
                bucket,
                snapshot_id,
                quote_text(escape_sonic_backslashes(chunk)),
                "",
            )
            return len(command.encode("utf-8"))

        if max_command_bytes <= wire_bytes(""):
            raise ValueError("Sonic PUSH identifiers exceed the negotiated buffer")
        start = 0
        while start < len(content):
            low = start + 1
            high = min(len(content), start + max_command_bytes)
            end = start
            while low <= high:
                middle = (low + high) // 2
                if wire_bytes(content[start:middle]) <= max_command_bytes:
                    end = middle
                    low = middle + 1
                else:
                    high = middle - 1
            if end == start:
                raise ValueError("A Sonic PUSH character exceeds the negotiated buffer")
            if end < len(content):
                # Keep ordinary words intact when a separator already fits.
                boundary = next(
                    (i + 1 for i in range(end - 1, start, -1) if content[i].isspace()),
                    None,
                )
                if boundary is not None:
                    end = boundary
            chunk = content[start:end]
            # Sonic rejects text that trims to empty. PDF extraction can leave
            # blank runs spanning entire chunks; these carry no search terms.
            if not chunk.strip():
                start = end
                continue
            # A server closing an overflowing connection can yield an empty
            # response without raising in sonic-client. Only OK proves that
            # this chunk was indexed; otherwise we must not report success.
            if (
                ingest.push(
                    collection,
                    bucket,
                    snapshot_id,
                    escape_sonic_backslashes(chunk),
                )
                is not True
            ):
                raise RuntimeError("Sonic rejected a PUSH command")
            start = end


def main() -> None:
    """Index snapshot content in Sonic."""
    parser = argparse.ArgumentParser()
    parser.add_argument("--url", required=True, help="URL that was archived")
    parser.add_argument(
        "--snapshot-id",
        default="",
        help="Snapshot identifier to index",
    )
    args, _unknown_args = parser.parse_known_args()

    status = "failed"
    error = ""
    output_str = ""
    text_size_kb = 0

    try:
        config = load_sonic_config()

        if not is_sonic_backend_enabled(config):
            print(
                "Skipping indexing (SEARCH_BACKEND_SONIC_ENABLED=False)",
                file=sys.stderr,
            )
            status = "skipped"
            output_str = "SEARCH_BACKEND_SONIC_ENABLED=False"
        else:
            snapshot_id = args.snapshot_id
            if not snapshot_id:
                raise RuntimeError("missing --snapshot-id")

            # ArchiveBox already carries the client. Only a valid standalone
            # hook without it needs the provider's dependency environment.
            activated_client = os.environ.pop("_ABX_SONIC_CLIENT_READY", None)
            if find_spec("sonic") is None:
                if activated_client:
                    raise RuntimeError("abxpkg did not activate the Sonic client")
                from abxpkg.cli import main as run_abxpkg

                os.environ["_ABX_SONIC_CLIENT_READY"] = "1"
                sys.argv[:1] = [
                    "abxpkg",
                    "run",
                    "--script",
                    "--deps-from=./config.json:x-python-dependencies",
                    "python3",
                    str(Path(__file__).resolve()),
                ]
                run_abxpkg()
                return
            OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
            os.chdir(OUTPUT_DIR)
            print("Sonic indexing started", flush=True)
            load_required_binary_from_config(
                config.SONIC_BINARY,
                Path(__file__).with_name("config.json"),
                global_config=vars(config),
                install=True,
            )

            contents = []
            metadata_content = build_metadata_content(args.url, snapshot_id)
            if metadata_content:
                contents.append(("metadata", metadata_content))
            contents.extend(find_indexable_content())

            if not contents:
                status = "noresults"
                output_str = "No indexable content"
                print("No indexable content found", file=sys.stderr)
            else:
                texts = [content for _, content in contents]
                text_size_kb = get_text_size_kb(texts)
                index_in_sonic(snapshot_id, texts, config)
                status = "succeeded"
                output_str = f"{text_size_kb}kb text indexed"

    except Exception as e:
        error = f"{type(e).__name__}: {e}"
        status = "failed"

    if error:
        print(f"ERROR: {error}", file=sys.stderr)

    if status in ("succeeded", "skipped", "noresults"):
        emit_archive_result_record(status, output_str)

    sys.exit(0 if status in ("succeeded", "skipped", "noresults") else 1)


if __name__ == "__main__":
    main()

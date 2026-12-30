#!/usr/bin/env -S abxpkg run --script python3
# /// script
# requires-python = ">=3.12"
# ///
"""
Sonic search backend - indexes snapshot content in Sonic server.

This hook runs after all extractors and indexes text content in Sonic.
Skipped when SEARCH_BACKEND_SONIC_ENABLED=False.

Usage: on_Snapshot__99_index_sonic.py --url=<url> --snapshot-id=<id>

Environment variables:
    SEARCH_BACKEND_SONIC_HOST_NAME: Sonic server host (default: 127.0.0.1)
    SEARCH_BACKEND_SONIC_PORT: Sonic server port (default: 1491)
    SEARCH_BACKEND_SONIC_PASSWORD: Sonic server password (default: SecretPassword)
    SEARCH_BACKEND_SONIC_COLLECTION: Collection name (default: archivebox)
    SEARCH_BACKEND_SONIC_BUCKET: Bucket name (default: snapshots)
"""

import sys
import json
import argparse
import os
import re
from importlib import import_module
from importlib.util import find_spec
from pathlib import Path
from typing import Any

from abx_plugins.plugins.base.search_text import (
    clean_index_text,
    read_indexable_text,
    get_text_size_kb,
    find_indexable_content,
    MAX_INDEX_TEXT_SIZE,
    MAX_INDEX_FILE_SIZE,
)
from abx_plugins.plugins.base.utils import (
    emit_archive_result_record,
    load_required_binary_from_config,
)
from abx_plugins.plugins.search_backend_sonic.daemon import (
    is_sonic_backend_enabled,
    load_sonic_config,
)


PLUGIN_DIR = Path(__file__).resolve().parent.name
CONFIG = load_sonic_config()
SNAP_DIR = Path(CONFIG.SNAP_DIR or ".").resolve()
# Update jobs run in scratch space so their outputs never alter a capture.
OUTPUT_DIR = Path(os.environ.get("OUTPUT_DIR") or SNAP_DIR / PLUGIN_DIR)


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
        # A failed flush would mix the previous snapshot's words into the replacement.
        ingest.flush_object(
            config.SEARCH_BACKEND_SONIC_COLLECTION,
            config.SEARCH_BACKEND_SONIC_BUCKET,
            snapshot_id,
        )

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

    try:
        if not is_sonic_backend_enabled(CONFIG):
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
            print("Sonic indexing started", file=sys.stderr, flush=True)
            load_required_binary_from_config(
                CONFIG.SONIC_BINARY,
                Path(__file__).with_name("config.json"),
                global_config=vars(CONFIG),
                install=True,
            )

            metadata_content = build_metadata_content(args.url, snapshot_id)
            texts = [metadata_content] if metadata_content else []
            texts.extend(text for _, text, _ in find_indexable_content(SNAP_DIR))

            if not texts:
                status = "noresults"
                output_str = "No indexable content"
                print("No indexable content found", file=sys.stderr)
            else:
                text_size_kb = get_text_size_kb(texts)
                index_in_sonic(snapshot_id, texts, CONFIG)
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

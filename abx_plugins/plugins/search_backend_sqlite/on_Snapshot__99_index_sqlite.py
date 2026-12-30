#!/usr/bin/env -S abxpkg run --script python3
# /// script
# requires-python = ">=3.12"
# ///
"""
SQLite FTS5 search backend - indexes snapshot content for full-text search.

This hook runs after all extractors and indexes text content in SQLite FTS5.
Skipped when SEARCH_BACKEND_SQLITE_ENABLED=False.

Usage: on_Snapshot__99_index_sqlite.py --url=<url> --snapshot-id=<id>

Environment variables:
    SEARCH_BACKEND_SQLITE_ENABLED: Index into SQLite FTS5 (default: false)
    SEARCH_BACKEND_SQLITE_DB: Database filename (default: search.sqlite3)
    SEARCH_BACKEND_SQLITE_TOKENIZERS: FTS5 tokenizer config (default: porter unicode61 remove_diacritics 2)
    SNAP_DIR: Snapshot directory (default: cwd)
"""

import sys
import argparse
import os
import sqlite3
import time
import hashlib
from pathlib import Path

from abx_plugins.plugins.base.search_text import (
    find_indexable_content,
    get_text_size_kb,
)
from abx_plugins.plugins.base.utils import emit_archive_result_record
from abx_plugins.plugins.search_backend_sqlite.search import (
    delete_snapshot,
    ensure_snapshot_lookup,
    load_sqlite_config,
)


PLUGIN_DIR = Path(__file__).resolve().parent.name
CONFIG = load_sqlite_config()
DATA_DIR = Path(CONFIG.DATA_DIR or ".").resolve()
SNAP_DIR = Path(CONFIG.SNAP_DIR or ".").resolve()
# Update jobs run in scratch space so their outputs never alter a capture.
OUTPUT_DIR = Path(os.environ.get("OUTPUT_DIR") or SNAP_DIR / PLUGIN_DIR)
OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
os.chdir(OUTPUT_DIR)


def get_db_path() -> Path:
    """Get path to the search index database."""
    return DATA_DIR / CONFIG.SEARCH_BACKEND_SQLITE_DB


def get_snapshot_title(contents: list[tuple[str, str, Path]], url: str) -> str:
    """Extract title from indexed content, falling back to the URL."""
    for source_id, content, _source_path in contents:
        if source_id == "title/title.txt" and content.strip():
            return content.strip()
    return url


def sync_source_symlinks(contents: list[tuple[str, str, Path]]) -> list[Path]:
    """Mirror indexable source files into this plugin output directory via symlinks."""
    for existing in OUTPUT_DIR.iterdir():
        if existing.is_symlink():
            existing.unlink()

    links: list[Path] = []
    for source_id, _content, source_path in contents:
        link_name = source_id.replace("/", "__")
        # Some object storage mounts append an 11-byte suffix to symlinks.
        # Reserve that suffix within the filesystem's 255-byte filename limit.
        if len(os.fsencode(link_name)) + 11 > 255:
            source_hash = hashlib.sha256(os.fsencode(source_id)).hexdigest()
            link_name = f"source-{source_hash}{source_path.suffix}"
        link_path = OUTPUT_DIR / link_name
        if link_path.exists() or link_path.is_symlink():
            link_path.unlink()
        # Absolute links become external to the snapshot when a collection
        # is copied, so a later rescan would replace them with error files.
        link_path.symlink_to(os.path.relpath(source_path, link_path.parent))
        links.append(link_path)
    return links


def ensure_index_schema(conn: sqlite3.Connection, tokenizers: str) -> None:
    """Ensure the FTS table exists with the expected schema."""
    expected_columns = ["snapshot_id", "url", "title", "content"]
    try:
        rows = conn.execute("PRAGMA table_info(search_index)").fetchall()
    except sqlite3.OperationalError:
        rows = []

    existing_columns = [row[1] for row in rows]
    if existing_columns and existing_columns != expected_columns:
        conn.execute("DROP TABLE IF EXISTS search_index")
    if existing_columns != expected_columns:
        # A lost FTS table can leave the lookup behind. Its rowids cannot
        # identify documents in a new index rebuilt in a different order.
        conn.execute("DROP TABLE IF EXISTS search_index_lookup")

    conn.execute(f"""
        CREATE VIRTUAL TABLE IF NOT EXISTS search_index
        USING fts5(snapshot_id, url, title, content, tokenize='{tokenizers}')
    """)


def index_in_sqlite(snapshot_id: str, url: str, title: str, texts: list[str]) -> None:
    """Index texts in SQLite FTS5."""
    db_path = get_db_path()
    tokenizers = CONFIG.SEARCH_BACKEND_SQLITE_TOKENIZERS
    content = "\n\n".join(texts)
    conn = sqlite3.connect(str(db_path))
    phase, started = "begin_immediate", time.monotonic()

    try:
        conn.execute("BEGIN IMMEDIATE")
        phase, started = "schema_write", time.monotonic()
        ensure_index_schema(conn, tokenizers)
        ensure_snapshot_lookup(conn)

        # Remove existing entries
        delete_snapshot(conn, snapshot_id)

        # Insert new content
        inserted = conn.execute(
            "INSERT INTO search_index (snapshot_id, url, title, content) VALUES (?, ?, ?, ?)",
            (snapshot_id, url, title, content),
        )
        conn.execute(
            "INSERT INTO search_index_lookup(document_rowid,snapshot_id) VALUES (?,?)",
            (inserted.lastrowid, snapshot_id),
        )
        phase, started = "commit", time.monotonic()
        conn.commit()
    except sqlite3.Error as err:
        err.add_note(
            f"sqlite_index_phase={phase} elapsed_ms={(time.monotonic() - started) * 1000:.3f} "
            f"sqlite_errorcode={getattr(err, 'sqlite_errorcode', None)} "
            f"sqlite_errorname={getattr(err, 'sqlite_errorname', None)}",
        )
        raise
    finally:
        conn.close()


def main() -> None:
    """Index snapshot content in SQLite FTS5."""
    parser = argparse.ArgumentParser()
    parser.add_argument("--url", required=True, help="URL that was archived")
    parser.add_argument(
        "--snapshot-id",
        default="",
        help="Snapshot identifier to index",
    )
    args, _unknown_args = parser.parse_known_args()
    url = args.url

    status = "failed"
    error = ""
    output_str = ""

    try:
        if not CONFIG.SEARCH_BACKEND_SQLITE_ENABLED:
            print(
                "Skipping SQLite indexing (SEARCH_BACKEND_SQLITE_ENABLED=False)",
                file=sys.stderr,
            )
            status = "skipped"
            output_str = "SEARCH_BACKEND_SQLITE_ENABLED=False"
        else:
            print("SQLite indexing started", file=sys.stderr, flush=True)
            snapshot_id = args.snapshot_id
            if not snapshot_id:
                raise RuntimeError("missing --snapshot-id")

            contents = find_indexable_content(SNAP_DIR)

            if not contents:
                status = "noresults"
                output_str = "No indexable content"
                print("No indexable content found", file=sys.stderr)
            else:
                sync_source_symlinks(contents)
                title = get_snapshot_title(contents, url)
                texts = [
                    content
                    for source_id, content, _source_path in contents
                    if source_id != "title/title.txt"
                ]
                text_size_kb = get_text_size_kb(texts)
                index_in_sqlite(snapshot_id, url, title, texts)
                status = "succeeded"
                output_str = f"{text_size_kb}kb text indexed"

    except Exception as e:
        error = f"{type(e).__name__}: {e}"
        error += "".join(
            f" {note}"
            for note in getattr(e, "__notes__", ())
            if note.startswith("sqlite_index_phase=")
        )
        status = "failed"

    if error:
        print(f"ERROR: {error}", file=sys.stderr)

    if status in ("succeeded", "skipped", "noresults"):
        emit_archive_result_record(status, output_str)

    sys.exit(0 if status in ("succeeded", "skipped", "noresults") else 1)


if __name__ == "__main__":
    main()

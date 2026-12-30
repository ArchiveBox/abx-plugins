#!/usr/bin/env -S abxpkg run --script python3
# /// script
# requires-python = ">=3.12"
# ///
#
# Generate a cryptographic Merkle hash tree of all files in a snapshot directory.
# Outputs hashes.json containing root_hash, tree structure, file list, and metadata.
#
# Usage:
#     ./on_Snapshot__93_hashes.py [...] > events.jsonl

import hashlib
import json
import os
import re
import stat
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from itertools import batched
from pathlib import Path
from typing import Any

import click

from abx_plugins.plugins.hashes.files import sha256_file, deduplicate_files

from abx_plugins.plugins.base.download_cache import shared_file_metadata
from abx_plugins.plugins.base.utils import (
    walk_output_dir,
    emit_archive_result_record,
    load_config,
    write_text_atomic,
)

PLUGIN_DIR = Path(__file__).resolve().parent.name
CONFIG = load_config()
SNAP_DIR = Path(CONFIG.SNAP_DIR or ".").resolve()
OUTPUT_DIR = SNAP_DIR / PLUGIN_DIR
OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
os.chdir(OUTPUT_DIR)


def sha256_data(data: bytes) -> str:
    """Compute SHA256 hash of raw data."""
    return hashlib.sha256(data).hexdigest()


def collect_files(
    snapshot_dir: Path,
    exclude_dirs: list[str] | None = None,
) -> list[tuple[Path, str, int]]:
    """Recursively collect all files in snapshot directory."""
    exclude_dirs = exclude_dirs or [
        ".git",
        "__pycache__",
        "chrome_profile",
        "archivebox-extensions",
    ]
    paths: list[Path] = []

    # os.walk follows each link to classify it even with followlinks=False.
    # Avoid fetching every response alias before skipping it below.
    for root, dirs, filenames in walk_output_dir(snapshot_dir):
        dirs[:] = [d for d in dirs if d not in exclude_dirs]
        if root == snapshot_dir:
            # Session state belongs to the runner and can change after this
            # snapshot finishes (or be shared with the next snapshot).
            dirs[:] = [
                d
                for d in dirs
                if d not in {".persona", ".abx-dl", "hashes", "opentimestamps"}
            ]

        for filename in filenames:
            filepath = root / filename
            rel_path = filepath.relative_to(snapshot_dir)

            # Crawl cleanup can run after the snapshot's final-file hooks when
            # both share one output root. Exclude only disposable Chrome session
            # markers, not retained evidence such as random_seed.json or cmd.sh.
            if rel_path.parent == Path("chrome") and filename in {
                "cdp_url.txt",
                "target_id.txt",
                "chrome.pid",
                "browser.json",
                "url.txt",
                "navigation.json",
            }:
                continue

            # The runner keeps appending lifecycle records after hashing. These
            # are execution bookkeeping, not archived content or evidence.
            if rel_path == Path("index.jsonl"):
                continue

            if len(rel_path.parts) == 2 and re.fullmatch(
                r"on_[A-Za-z]+__.+\.[0-9a-f]{32}\.(?:sh|pid|stdout\.log|stderr\.log)(?:\.\d+)?",
                filename,
            ):
                continue

            paths.append(rel_path)

    def inspect_file(rel_path: Path) -> tuple[Path, str, int] | None:
        filepath = snapshot_dir / rel_path
        # Each metadata request crosses the VM boundary on Windows. One
        # lstat supplies both the link check and the size of a settled file.
        info = filepath.lstat()
        if stat.S_ISLNK(info.st_mode):
            if len(rel_path.parts) == 2 and (
                entry := shared_file_metadata(filepath, os.environ)
            ):
                return rel_path, entry["hash"], entry["size"]
            return None
        if not stat.S_ISREG(info.st_mode):
            return None
        return rel_path, sha256_file(filepath), info.st_size

    # Bound both outstanding reads and queued futures. Keep all digest
    # failures visible and sort by path before building the Merkle tree.
    files = []
    with ThreadPoolExecutor(max_workers=8) as pool:
        for batch in batched(paths, 32):
            results = (
                map(inspect_file, batch)
                if len(batch) < 8
                else pool.map(inspect_file, batch)
            )
            files.extend(item for item in results if item is not None)

    files.sort(key=lambda x: str(x[0]))
    return files


def build_merkle_tree(file_hashes: list[str]) -> tuple[str, list[list[str]]]:
    """Build a Merkle tree from a list of leaf hashes."""
    if not file_hashes:
        return sha256_data(b""), [[]]

    tree_levels = [file_hashes.copy()]

    while len(tree_levels[-1]) > 1:
        current_level = tree_levels[-1]
        next_level = []

        for i in range(0, len(current_level), 2):
            left = current_level[i]
            if i + 1 < len(current_level):
                right = current_level[i + 1]
                combined = left + right
            else:
                combined = left + left

            parent_hash = sha256_data(combined.encode("utf-8"))
            next_level.append(parent_hash)

        tree_levels.append(next_level)

    root_hash = tree_levels[-1][0]
    return root_hash, tree_levels


def create_hashes(snapshot_dir: Path) -> dict[str, Any]:
    """Create a complete Merkle hash tree of all files in snapshot directory."""
    files = collect_files(snapshot_dir)
    file_hashes = [file_hash for _, file_hash, _ in files]
    root_hash, tree_levels = build_merkle_tree(file_hashes)
    total_size = sum(size for _, _, size in files)

    file_list = [
        {"path": str(path), "hash": file_hash, "size": size}
        for path, file_hash, size in files
    ]

    return {
        "root_hash": root_hash,
        "tree_levels": tree_levels,
        "files": file_list,
        "metadata": {
            "timestamp": datetime.now(UTC).isoformat(),
            "file_count": len(files),
            "total_size": total_size,
            "tree_depth": len(tree_levels),
        },
    }


def format_output_str(total_size: int, root_hash: str | None) -> str:
    total_size_mb = total_size / 1_000_000
    short_hash = (root_hash or "")[:12]
    return f"{total_size_mb:.1f}MB {short_hash}".strip()


@click.command(
    context_settings={"ignore_unknown_options": True, "allow_extra_args": True},
)
@click.option("--url", required=True, help="URL being archived")
def main(url: str):
    """Generate Merkle tree of all archived outputs."""
    status = "failed"
    error = ""
    root_hash = None
    total_size = 0

    try:
        # Invalidate completion before any work, including disabled/failed reruns.
        completion_path = OUTPUT_DIR / "hashes.sha256"
        completion_path.unlink(missing_ok=True)
        # Check if enabled
        save_hashes = CONFIG.HASHES_ENABLED

        if not save_hashes:
            status = "skipped"
            emit_archive_result_record(status, "HASHES_ENABLED=False")
            sys.exit(0)

        print("Hash generation started", file=sys.stderr, flush=True)
        # Working directory is the extractor output dir (e.g., <snapshot>/hashes/)
        # Parent is the snapshot directory
        output_dir = Path.cwd()
        snapshot_dir = output_dir.parent

        if not snapshot_dir.exists():
            raise FileNotFoundError(f"Snapshot directory not found: {snapshot_dir}")

        # Ensure output directory exists
        output_dir.mkdir(exist_ok=True)
        output_path = output_dir / "hashes.json"

        # Generate Merkle tree
        phase_started = time.monotonic()
        merkle_data = create_hashes(snapshot_dir)
        counts = (
            f"files={merkle_data['metadata']['file_count']} "
            f"bytes={merkle_data['metadata']['total_size']}"
        )
        print(
            f"phase=hash complete elapsed_ms={(time.monotonic() - phase_started) * 1000:.3f} {counts}",
            file=sys.stderr,
            flush=True,
        )
        phase_started = time.monotonic()
        deduplicate_files(snapshot_dir, merkle_data["files"])
        print(
            f"phase=dedupe complete elapsed_ms={(time.monotonic() - phase_started) * 1000:.3f} {counts}",
            file=sys.stderr,
            flush=True,
        )

        # Write output
        manifest = json.dumps(merkle_data, indent=2)
        write_text_atomic(output_path, manifest)
        # Consumers require this last, atomic publication and check its digest.
        write_text_atomic(completion_path, sha256_data(manifest.encode("utf-8")) + "\n")

        status = "succeeded"
        root_hash = merkle_data["root_hash"]
        total_size = merkle_data["metadata"]["total_size"]

    except Exception as e:
        error = f"{type(e).__name__}: {e}"
        status = "failed"
        click.echo(f"Error: {error}", err=True)

    output_str = (
        format_output_str(total_size, root_hash)
        if status == "succeeded"
        else (error or "")
    )
    emit_archive_result_record(status, output_str)

    sys.exit(0 if status in ("succeeded", "skipped") else 1)


if __name__ == "__main__":
    main()

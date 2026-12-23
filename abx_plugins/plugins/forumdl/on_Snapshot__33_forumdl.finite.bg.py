#!/usr/bin/env -S abxpkg run --script python3
# /// script
# requires-python = ">=3.12"
# ///
# ruff: noqa: E402
#
# Download forum content from a URL using forum-dl with Pydantic v2 compatibility.
# Outputs forum data to $PWD/ and emits ArchiveResult events to stdout.
#
# Usage:
#     ./on_Snapshot__33_forumdl.finite.bg.py --url=<url>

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

import json
import os
import subprocess
import threading
from pathlib import Path
from urllib.parse import urlparse

from abx_plugins.plugins.base.utils import (
    emit_archive_result_record,
    has_staticfile_output,
    is_non_html_document,
    load_config,
    load_required_binary_from_config,
)

import rich_click as click


# Extractor metadata
PLUGIN_NAME = "forumdl"
BIN_NAME = "forum-dl"
PLUGIN_DIR = Path(__file__).resolve().parent.name
# Imported by forum-dl at interpreter startup through PYTHONPATH.
FORUMDL_PATCHES_DIR = Path(__file__).resolve().with_name("forum-dl-patches")
CONFIG = load_config(hydrate_binaries=False)
SNAP_DIR = Path(CONFIG.SNAP_DIR or ".").resolve()
OUTPUT_DIR = SNAP_DIR / PLUGIN_DIR
OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
os.chdir(OUTPUT_DIR)


def rel_output(path_str: str | None) -> str | None:
    if not path_str:
        return path_str
    path = Path(path_str)
    resolved = path.resolve()
    if not resolved.exists():
        return path_str
    try:
        return str(resolved.relative_to(SNAP_DIR.resolve()))
    except Exception:
        return path.name or path_str


def save_forum(url: str, binary: str) -> tuple[bool, str | None, str]:
    """
    Download forum using forum-dl.

    Returns: (success, output_path, error_message)
    """
    # Load config from config.json (auto-resolves x-aliases and x-fallback from env)
    config = load_config(hydrate_binaries=False)
    timeout = config.FORUMDL_TIMEOUT
    forumdl_args = config.FORUMDL_ARGS
    forumdl_args_extra = config.FORUMDL_ARGS_EXTRA
    output_format = config.FORUMDL_OUTPUT_FORMAT

    # Output directory is current directory (hook already runs in output dir)
    output_dir = Path(OUTPUT_DIR)

    # Build output filename based on format
    if output_format == "warc":
        output_file = output_dir / "forum.warc.gz"
    elif output_format == "jsonl":
        output_file = output_dir / "forum.jsonl"
    elif output_format == "maildir":
        output_file = output_dir / "forum"  # maildir is a directory
    elif output_format in ("mbox", "mh", "mmdf", "babyl"):
        output_file = output_dir / f"forum.{output_format}"
    else:
        output_file = output_dir / f"forum.{output_format}"

    cmd = [
        binary,
        # Share Chrome identity while leaving native user arguments in control.
        *(["--user-agent", config.USER_AGENT] if config.USER_AGENT else []),
        *forumdl_args,
        "-f",
        output_format,
        "-o",
        str(output_file),
    ]

    if forumdl_args_extra:
        cmd.extend(forumdl_args_extra)

    cmd.append(url)

    try:
        print(f"[forumdl] Starting download (timeout={timeout}s)", file=sys.stderr)
        output_lines: list[str] = []
        # forum-dl stays a black-box executable; its bugs are patched from
        # inside its interpreter by forum-dl-patches/sitecustomize.py.
        env = os.environ.copy()
        current_pythonpath = env.get("PYTHONPATH", "")
        pythonpath_parts = (
            current_pythonpath.split(os.pathsep) if current_pythonpath else []
        )
        env["PYTHONPATH"] = os.pathsep.join(
            [str(FORUMDL_PATCHES_DIR), *pythonpath_parts],
        )
        process = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
            env=env,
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
            process.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            process.kill()
            reader.join(timeout=1)
            return False, None, f"Timed out after {timeout} seconds"

        reader.join(timeout=1)

        # A failed download is not evidence that this URL has no forum.
        # forum-dl also catches extractor exceptions, logs their traceback,
        # and exits zero; retain any partial output and expose that failure.
        diagnostics = "".join(output_lines)
        last_line = diagnostics.rstrip().splitlines()[-1] if diagnostics.strip() else ""
        if last_line.startswith("forum_dl.exceptions.ExtractorNotFoundError:"):
            output_file.unlink(missing_ok=True)
            return True, "No forum found", ""
        if (
            process.returncode != 0
            or "Traceback (most recent call last):" in diagnostics
        ):
            return (
                False,
                None,
                f"forum-dl extraction failed (exit {process.returncode}): {diagnostics[-4000:].strip()}",
            )

        # A detected board/thread is metadata, not a captured discussion.
        # forum-dl can emit a phpBB board record for ordinary web pages.
        if output_format == "jsonl" and output_file.is_file():
            has_replies = False
            with output_file.open(encoding="utf-8") as captured:
                for line in captured:
                    if not line.strip():
                        continue
                    record = json.loads(line)
                    item = record.get("item", {})
                    if (
                        record.get("type") == "post"
                        and item.get("subpath")
                        and (item.get("author") or item.get("content"))
                    ):
                        has_replies = True
                        break
            if not has_replies:
                output_file.unlink()
                return True, "No forum found", ""

        # Check if output file was created with content
        if output_file.exists() and output_file.stat().st_size > 0:
            return True, str(output_file), ""

        # forum-dl couldn't produce output for this URL. Don't leave an empty
        # file behind, and report noresults rather than failed - the URL is
        # just not a forum forum-dl can extract from.
        if output_file.exists() and output_file.stat().st_size == 0:
            try:
                output_file.unlink()
            except OSError:
                pass
        return True, "No forum found", ""

    except subprocess.TimeoutExpired:
        return False, None, f"Timed out after {timeout} seconds"
    except Exception as e:
        return False, None, f"{type(e).__name__}: {e}"


@click.command(
    context_settings={"ignore_unknown_options": True, "allow_extra_args": True},
)
@click.option("--url", required=True, help="URL to download forum from")
def main(url: str):
    """Download forum content from a URL using forum-dl."""

    output = None
    error = ""

    try:
        config = load_config(hydrate_binaries=False)

        # Check if forum-dl is enabled
        if not config.FORUMDL_ENABLED:
            print("Skipping forum-dl (FORUMDL_ENABLED=False)", file=sys.stderr)
            emit_archive_result_record("skipped", "FORUMDL_ENABLED=False")
            sys.exit(0)

        if has_staticfile_output():
            emit_archive_result_record("noresults", "staticfile already handled")
            sys.exit(0)

        if is_non_html_document():
            emit_archive_result_record("noresults", "Browser document is not HTML")
            sys.exit(0)

        # forum-dl 0.3.0 claims every HN URL, fetches maxitem.json, then
        # raises ValueError for anything outside its board and item routes.
        # Reject unsupported listings here so real extraction errors still fail.
        parsed = urlparse(url)
        if parsed.netloc == "news.ycombinator.com" and parsed.path not in {
            "",
            "/",
            "/item",
            "/newest",
            "/news",
            "/best",
            "/ask",
            "/show",
            "/jobs",
        }:
            emit_archive_result_record("noresults", "No forum found")
            sys.exit(0)

        # Let skipped captures finish without waiting for the package installer.
        binary = load_required_binary_from_config(
            config.FORUMDL_BINARY,
            Path(__file__).with_name("config.json"),
            install=True,
        )
        if not binary.loaded_abspath:
            raise RuntimeError("forum-dl binary could not be resolved")

        print("forum-dl download started", flush=True)
        success, output, error = save_forum(url, str(binary.loaded_abspath))

        if success:
            status = "noresults" if output == "No forum found" else "succeeded"
            # Success - emit ArchiveResult
            emit_archive_result_record(status, rel_output(output) or "")
            sys.exit(0)
        else:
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

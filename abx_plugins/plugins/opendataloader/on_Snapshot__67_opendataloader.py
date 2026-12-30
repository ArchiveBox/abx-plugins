#!/usr/bin/env -S abxpkg run --script --deps-from=./config.json:required_binaries python3
# /// script
# requires-python = ">=3.12"
# ///
"""
Extract structured text from PDFs using opendataloader-pdf.

Finds original PDF files produced by other plugins (responses, staticfile, wget)
and extracts text, tables, and metadata from each one. Processes every PDF
found, combining results into content.md, content.txt, and metadata.json.

For scanned/image-based PDFs, set OPENDATALOADER_FORCE_OCR=true to use the
hybrid OCR backend (requires opendataloader-pdf-hybrid server running).

Usage: on_Snapshot__67_opendataloader.py --url=<url> > events.jsonl

Environment variables:
    OPENDATALOADER_BINARY: Path to opendataloader-pdf binary
    OPENDATALOADER_TIMEOUT: Timeout in seconds (default: 120)
    OPENDATALOADER_FORCE_OCR: Enable hybrid OCR for scanned PDFs (default: false)
    OPENDATALOADER_HYBRID_URL: URL of hybrid server (default: built-in)
    OPENDATALOADER_ARGS: Default opendataloader-pdf arguments (JSON array)
    OPENDATALOADER_ARGS_EXTRA: Extra arguments to append (JSON array)
    TIMEOUT: Fallback timeout

Note: opendataloader-pdf handles PDF files only. Standalone images (JPG, PNG)
      are not supported as input by this tool.
"""

import sys
import json
import hashlib
import fnmatch
import os
import signal
import subprocess
import tempfile
import time
import asyncio
from pathlib import Path

from abxbus.retry import retry

from abx_plugins.plugins.base.unpack_downloads import downloaded_files
from abx_plugins.plugins.base.utils import (
    load_config,
    emit_archive_result_record,
    walk_output_dir,
    write_text_atomic,
)

import rich_click as click


# The runner kills this hook OPENDATALOADER_TIMEOUT seconds after spawning it,
# so the extraction budget is measured from process start, not from when the
# first PDF begins.
HOOK_STARTED_AT = time.monotonic()

# Extractor metadata
PLUGIN_NAME = "opendataloader"
BIN_NAME = "opendataloader-pdf"
PLUGIN_DIR = Path(__file__).resolve().parent.name
CONFIG = load_config()
SNAP_DIR = Path(CONFIG.SNAP_DIR or ".").resolve()
OUTPUT_DIR = SNAP_DIR / PLUGIN_DIR
OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
os.chdir(OUTPUT_DIR)
OUTPUT_FILE = "content.md"
TEXT_FILE = "content.txt"
METADATA_FILE = "metadata.json"


class OpendataloaderRunError(RuntimeError):
    """Raised when the opendataloader CLI itself fails to execute successfully."""


def _opendataloader_env(java_binary: str) -> dict[str, str]:
    env = os.environ.copy()
    # The opendataloader-pdf CLI runs its own venv interpreter. The PYTHONPATH
    # abxpkg gives this hook lists every uv package venv in the lib, including
    # the unpinned hybrid extra's newer opendataloader_pdf, which would shadow
    # the pinned wrapper's package and launch that version's JAR instead.
    env.pop("PYTHONPATH", None)
    java_path = Path(str(java_binary or "").strip()).expanduser()
    if not java_path.is_absolute() or not java_path.is_file():
        return env

    binary_dir = str(java_path.parent)
    current_path = env.get("PATH", "")
    env["PATH"] = os.pathsep.join(path for path in (binary_dir, current_path) if path)
    java_home = java_path.resolve().parent.parent
    # macOS /usr/bin/java is a launcher, not a JDK home.  Treat a candidate as
    # JAVA_HOME only when it has the JDK/JRE release marker; otherwise preserve
    # the runner's JAVA_HOME so the launcher can select that runtime normally.
    if (java_home / "bin" / "java").is_file() and (java_home / "release").is_file():
        env["JAVA_HOME"] = str(java_home)
    return env


def find_pdf_sources() -> list[Path]:
    """Find all PDF files from sibling plugin output directories.

    Searches for original PDF responses/static files, wget downloads, and papersdl downloads. Browser-rendered
    pdf/output.pdf exists for most HTML pages and is not a useful input here.
    """
    roots = (
        "responses",
        "*_responses",
        "staticfile",
        "*_staticfile",
        "wget",
        "*_wget",
        "papersdl",
    )

    found: list[Path] = []
    seen: set[str] = set()

    # Enumerate sibling producers once; this parser's output is not an input.
    with os.scandir(SNAP_DIR) as entries:
        root_entries = list(entries)
    for root_pattern in (*roots, None):
        for entry in root_entries:
            if (
                root_pattern and not fnmatch.fnmatchcase(entry.name, root_pattern)
            ) or not entry.is_dir():
                continue
            # Recursive glob lists each directory twice on Python 3.13. Read it
            # once and overlap sibling listings on shared filesystems.
            matches = (
                (
                    path
                    for path in downloaded_files(Path(entry.path)) or []
                    if path.suffix.lower() == ".pdf"
                )
                if root_pattern is None
                else (
                    directory / name
                    for directory, _, files in walk_output_dir(Path(entry.path))
                    for name in files
                    if name.lower().endswith(".pdf")
                )
            )
            for match in matches:
                resolved = str(match.resolve())
                if resolved in seen:
                    continue
                if match.is_file():
                    # responses can save Chrome's HTML PDF viewer under the
                    # original .pdf URL. Do not send that wrapper (or an HTML
                    # error response) to the converter and abort before reaching
                    # the actual PDF saved by wget/staticfile.
                    with match.open("rb") as source:
                        if source.read(5) != b"%PDF-":
                            continue
                    found.append(match)
                    seen.add(resolved)

    return found


def _run_opendataloader(
    binary: str,
    source_file: Path,
    out_dir: Path,
    timeout: float,
    extra_args: list[str],
    env: dict[str, str],
) -> tuple[str, str]:
    """Extract one PDF to markdown and text, return (md_content, text_content).

    Both formats come from one CLI run: each run parses the whole PDF in a new
    JVM, so separate markdown and text runs doubled the time spent per PDF.
    """
    cmd = [
        binary,
        "-f",
        "markdown,text",
        "-o",
        str(out_dir),
        "-q",
        *extra_args,
        str(source_file),
    ]
    process = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
        start_new_session=True,
    )
    try:
        stdout, stderr = process.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        # opendataloader-pdf is a Python wrapper around a Java subprocess. Kill
        # the owned process group so a timed-out extraction cannot leave the
        # JVM alive holding inherited pipes or consuming the runner CPU.
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        process.communicate()
        raise
    if stderr:
        print(stderr, file=sys.stderr, end="")
    if process.returncode != 0:
        output_parts = []
        if stdout.strip():
            output_parts.append(f"stdout:\n{stdout.strip()}")
        if stderr.strip():
            output_parts.append(f"stderr:\n{stderr.strip()}")
        error = "\n".join(output_parts) or f"exit code {process.returncode}"
        raise OpendataloaderRunError(
            f"opendataloader-pdf failed for {source_file.name}: {error}",
        )

    # opendataloader-pdf writes {input_stem}.{ext} in the output dir
    contents = []
    for ext in (".md", ".txt"):
        expected = out_dir / f"{source_file.stem}{ext}"
        if not expected.is_file():
            # Fallback for a renamed output: any file with this extension.
            expected = next(
                (f for f in sorted(out_dir.glob(f"*{ext}")) if f.is_file()),
                expected,
            )
        contents.append(
            expected.read_text(errors="ignore") if expected.is_file() else "",
        )
    return contents[0], contents[1]


def _extract_single_pdf(
    binary: str,
    source_file: Path,
    timeout: float,
    extra_args: list[str],
    env: dict[str, str],
) -> tuple[str, str]:
    """Run markdown + text extraction on a single PDF, return (md_content, text_content)."""
    # Native Markdown keeps only the image directory basename. Keep that tree
    # beside content.md, using the source path to isolate equal PDF filenames.
    identity = hashlib.sha256(
        source_file.relative_to(SNAP_DIR).as_posix().encode(),
    ).hexdigest()[:16]
    image_dir = OUTPUT_DIR / f"{identity}_images"
    with tempfile.TemporaryDirectory() as tmpdir:
        return _run_opendataloader(
            binary,
            source_file,
            Path(tmpdir),
            timeout,
            ["--image-dir", str(image_dir), *extra_args],
            env,
        )


def extract_opendataloader(
    url: str,
    binary: str,
    sources: list[Path],
) -> tuple[str, str]:
    """
    Extract text from all PDFs found using opendataloader-pdf.

    Processes every PDF found across sibling plugin directories.
    Results from all files are combined into the output.

    Returns: (status, output_str)
    """
    config = load_config()
    timeout = config.OPENDATALOADER_TIMEOUT
    java_binary = config.OPENDATALOADER_JAVA_BINARY
    force_ocr = config.OPENDATALOADER_FORCE_OCR
    hybrid_url = config.OPENDATALOADER_HYBRID_URL
    opendataloader_args = config.OPENDATALOADER_ARGS
    opendataloader_args_extra = config.OPENDATALOADER_ARGS_EXTRA
    extra_args = [*opendataloader_args, *opendataloader_args_extra]

    # When FORCE_OCR is enabled, use hybrid backend for scanned/image-based PDFs
    if force_ocr:
        # Only add if user hasn't already specified --hybrid in ARGS
        has_hybrid = any(
            a == "--hybrid" or a.startswith("--hybrid=") for a in extra_args
        )
        if not has_hybrid:
            extra_args.extend(["--hybrid", "docling-fast"])
        if hybrid_url:
            has_url = any(a.startswith("--hybrid-url") for a in extra_args)
            if not has_url:
                extra_args.extend(["--hybrid-url", hybrid_url])

    print(f"extracting content from {len(sources)} PDFs...", file=sys.stderr)

    output_dir = Path(OUTPUT_DIR)
    all_md_parts: list[str] = []
    all_text_parts: list[str] = []
    metadata_records: list[dict] = []

    execution_error: str | None = None
    pdf_errors: list[str] = []
    timed_out_on: str | None = None
    runtime_env = _opendataloader_env(java_binary)
    # Keep a margin before the runner's kill so partial results from the PDFs
    # already extracted are still written and reported.
    deadline = HOOK_STARTED_AT + timeout - max(3.0, timeout * 0.1)

    for index, source_file in enumerate(sources):
        remaining = deadline - time.monotonic()
        if remaining <= 1:
            timed_out_on = source_file.name
            print(
                f"[opendataloader] WARN: timeout budget spent, skipping "
                f"{len(sources) - index} of {len(sources)} PDFs",
                file=sys.stderr,
            )
            break
        print(f"processing {source_file.name}...", file=sys.stderr)
        try:
            md_content, text_content = _extract_single_pdf(
                binary,
                source_file,
                remaining,
                extra_args,
                runtime_env,
            )

            if not md_content and not text_content:
                print(
                    f"[opendataloader] No content extracted from {source_file.name}",
                    file=sys.stderr,
                )
                continue

            if md_content:
                all_md_parts.append(
                    f"<!-- source: {source_file.name} -->\n{md_content}",
                )
            if text_content:
                all_text_parts.append(text_content)

            metadata_records.append(
                {
                    "source_file": str(source_file.name),
                    "source_path": str(source_file),
                    "chars_extracted": len(md_content or text_content),
                },
            )

        except subprocess.TimeoutExpired:
            timed_out_on = source_file.name
            print(
                f"[opendataloader] WARN: timeout budget spent on {source_file.name}, "
                f"skipping {len(sources) - index - 1} remaining PDFs",
                file=sys.stderr,
            )
            break
        except (FileNotFoundError, PermissionError, OSError) as e:
            print(
                f"[opendataloader] Binary execution failed: {type(e).__name__}: {e}",
                file=sys.stderr,
            )
            execution_error = f"Binary '{binary}' could not be executed"
            break
        except OpendataloaderRunError as e:
            # One malformed or converter-crashing PDF must not discard the
            # other PDFs in this snapshot.
            print(
                f"[opendataloader] WARN: CLI execution failed: {e}",
                file=sys.stderr,
            )
            pdf_errors.append(str(e))
            continue
        except Exception as e:
            print(
                f"[opendataloader] Error on {source_file.name}: {type(e).__name__}: {e}",
                file=sys.stderr,
            )
            continue

    if execution_error:
        return "failed", execution_error

    if not all_md_parts and not all_text_parts:
        if pdf_errors:
            return "failed", pdf_errors[0]
        if timed_out_on:
            return "failed", f"Timed out after {timeout}s extracting {timed_out_on}"
        return "noresults", "No content extracted from sources"

    # Write combined output files
    if all_md_parts:
        combined_md = "\n\n---\n\n".join(all_md_parts)
        write_text_atomic(output_dir / OUTPUT_FILE, combined_md)

    if all_text_parts:
        combined_text = "\n\n---\n\n".join(all_text_parts)
        write_text_atomic(output_dir / TEXT_FILE, combined_text)

    write_text_atomic(
        output_dir / METADATA_FILE,
        json.dumps(
            {
                "sources_processed": len(metadata_records),
                "total_sources_found": len(sources),
                "files": metadata_records,
            },
            indent=2,
        ),
    )

    # Preserve completed PDFs without claiming the timed-out document is complete.
    if timed_out_on:
        return "failed", f"Timed out after {timeout}s extracting {timed_out_on}"

    # Return the primary output file that was actually written
    if all_md_parts:
        return "succeeded", f"{PLUGIN_DIR}/{OUTPUT_FILE}"
    return "succeeded", f"{PLUGIN_DIR}/{TEXT_FILE}"


@retry(
    max_attempts=1,
    semaphore_limit=1,
    semaphore_name="archivebox_opendataloader_pdf",
    semaphore_scope="multiprocess",
    semaphore_timeout=1,
    semaphore_lax=False,
)
async def extract_opendataloader_serialized(
    url: str,
    binary: str,
    sources: list[Path],
) -> tuple[str, str]:
    print("[opendataloader] acquired abxbus multiprocess semaphore", file=sys.stderr)
    return extract_opendataloader(url, binary, sources)


@click.command(
    context_settings={"ignore_unknown_options": True, "allow_extra_args": True},
)
@click.option("--url", required=True, help="URL being archived")
def main(url: str):
    """Extract structured text from PDFs using opendataloader-pdf."""

    try:
        config = load_config()

        if not config.OPENDATALOADER_ENABLED:
            print(
                "Skipping opendataloader (OPENDATALOADER_ENABLED=False)",
                file=sys.stderr,
            )
            emit_archive_result_record("skipped", "OPENDATALOADER_ENABLED=False")
            sys.exit(0)

        # Get binary from environment
        binary = config.OPENDATALOADER_BINARY

        # Run extraction
        print("OpenDataLoader extraction started", file=sys.stderr, flush=True)
        # Only actual conversion needs the shared memory slot. Empty HTML
        # captures must not fail merely because another snapshot has PDFs.
        print("finding PDFs to extract...", file=sys.stderr)
        sources = find_pdf_sources()
        if sources:
            status, output = asyncio.run(
                extract_opendataloader_serialized(url, binary, sources),
            )
        else:
            status, output = "noresults", "No PDF sources found"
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

#!/usr/bin/env -S abxpkg run --script --deps-from=./config.json:required_binaries python3
# /// script
# requires-python = ">=3.12"
# ///
"""Render first-page previews after PDF producers have finished."""

import argparse
import os
from pathlib import Path
import subprocess
import sys
import time

from abx_plugins.plugins.base.unpack_downloads import downloaded_files
from abx_plugins.plugins.base.utils import (
    load_config,
    emit_archive_result_record,
    walk_output_dir,
)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--url", required=True)
    parser.parse_known_args()
    config = load_config()
    if not config.PDFTOPPM_ENABLED:
        emit_archive_result_record("skipped", "PDFTOPPM_ENABLED=False")
        return
    snap_dir = Path(config.SNAP_DIR or ".").resolve()
    output_dir = snap_dir / "pdftoppm"
    output_dir.mkdir(parents=True, exist_ok=True)
    os.chdir(output_dir)
    deadline = time.monotonic() + config.PDFTOPPM_TIMEOUT
    outputs = []
    for producer in sorted(snap_dir.iterdir()):
        # Use capture directories and published document exports, avoiding
        # incidental PDFs in git checkouts, runtime trees, or parser outputs.
        if producer.name in {"pdf", "responses", "staticfile", "wget", "papersdl"}:
            sources = (
                directory / name
                for directory, _, files in walk_output_dir(producer)
                for name in files
                if name.lower().endswith(".pdf")
            )
        elif producer.is_dir():
            sources = (
                path
                for path in downloaded_files(producer) or []
                if path.suffix.lower() == ".pdf"
            )
        else:
            continue
        for source in sorted(sources):
            if not source.is_file():
                continue
            with source.open("rb") as stream:
                # Chrome can save its HTML PDF viewer under a .pdf response URL.
                if stream.read(5) != b"%PDF-":
                    continue
            relative = source.relative_to(snap_dir)
            output = output_dir / f"{relative}.png"
            output.parent.mkdir(parents=True, exist_ok=True)
            temporary = output.with_name(f".{output.name}.{os.getpid()}")
            try:
                subprocess.run(
                    [
                        config.PDFTOPPM_BINARY,
                        "-f",
                        "1",
                        "-l",
                        "1",
                        "-singlefile",
                        "-scale-to",
                        "640",
                        "-png",
                        str(source),
                        str(temporary),
                    ],
                    check=True,
                    capture_output=True,
                    text=True,
                    timeout=max(0.001, deadline - time.monotonic()),
                )
                Path(f"{temporary}.png").replace(output)
            finally:
                Path(f"{temporary}.png").unlink(missing_ok=True)
            outputs.append(output.relative_to(snap_dir))
    emit_archive_result_record(
        "succeeded" if outputs else "noresults",
        str(outputs[0]) if outputs else "No PDF source found",
    )


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        print(str(error), file=sys.stderr)
        emit_archive_result_record("failed", str(error))
        sys.exit(1)

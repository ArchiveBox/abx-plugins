#!/usr/bin/env -S abxpkg run --script --deps-from=./config.json:required_binaries python3
# /// script
# requires-python = ">=3.12"
# ///
import asyncio
import json
import shutil
import sys
from pathlib import Path

from abx_plugins.plugins.base.utils import (
    emit_archive_result_record,
    load_config,
    write_text_atomic,
)
from abx_plugins.plugins.shazam.recognition import recordings, scan


def main():
    config = load_config()
    if not config.SHAZAM_ENABLED:
        emit_archive_result_record("skipped", "SHAZAM_ENABLED=False")
        return
    root = Path(config.SNAP_DIR or ".").resolve()
    output = root / "shazam" / "shazam.json"
    try:
        # Catalog artwork is written before the JSON manifest.
        if output.parent.is_symlink():
            raise ValueError("Invalid plugin output directory")
        # Remove stale matches before discovering other producers' metadata.
        # A failed scan must never feed yesterday's credits to a later hook.
        graph = output.with_name("MusicRecording.jsonld")
        graph.unlink(missing_ok=True)
        output.unlink(missing_ok=True)
        ffmpeg = shutil.which(config.FFMPEG_BINARY)
        if not ffmpeg:
            raise FileNotFoundError(config.FFMPEG_BINARY)
        ffprobe = shutil.which("ffprobe") or str(
            Path(ffmpeg).resolve().with_name("ffprobe"),
        )
        files = asyncio.run(scan(root, ffmpeg, ffprobe, config.SHAZAM_TIMEOUT))
        errors = [f["error"] for f in files if "error" in f]
        tracks = [t for f in files for t in f["tracks"]]
        errors.extend(e["error"] for f in files for e in f.get("errors", []))
        if errors and tracks:
            print(f"{len(errors)} audio errors: {errors[0]}", file=sys.stderr)
        if files:
            output.parent.mkdir(exist_ok=True)
            write_text_atomic(
                output,
                json.dumps({"files": files}, indent=2, ensure_ascii=False),
            )
        if errors and not tracks:
            raise RuntimeError(
                "Shazam rate limit"
                if any(f.get("rate_limited") for f in files)
                else errors[0],
            )
        if tracks:
            write_text_atomic(
                graph,
                json.dumps(list(recordings(files)), indent=2, ensure_ascii=False),
            )
            emit_archive_result_record("succeeded", f"shazam/{output.name}")
        else:
            emit_archive_result_record(
                "noresults",
                "No tracks identified" if files else "No eligible audio",
            )
    except Exception as error:
        print(error, file=sys.stderr)
        emit_archive_result_record("failed", str(error))
        raise SystemExit(1) from error


if __name__ == "__main__":
    main()

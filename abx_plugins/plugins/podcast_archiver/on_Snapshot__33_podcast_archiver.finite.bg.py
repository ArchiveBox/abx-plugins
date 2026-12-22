#!/usr/bin/env -S abxpkg run --script --deps-from=./config.json:required_binaries python3
# /// script
# requires-python = ">=3.12"
# ///
"""Archive episodes from a podcast feed using podcast-archiver."""

import http.client
import json
import os
import signal
import subprocess
import sys
import tempfile
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path

import rich_click as click

from abx_plugins.plugins.base.utils import (
    captured_document_path,
    has_binary_source_navigation,
    has_failed_source_navigation,
    read_source_navigation,
    emit_archive_result_record,
    load_config,
)

CONFIG_PATH = Path(__file__).resolve().with_name("config.json")
MEDIA_SUFFIXES = {
    ".mp3",
    ".m4a",
    ".mp4",
    ".ogg",
    ".opus",
    ".wav",
    ".flac",
    ".aac",
    ".webm",
}


def save_cover(url: str, folder: Path, user_agent: str, timeout: int) -> None:
    """Keep one local copy of the feed artwork alongside the episodes."""
    if urllib.parse.urlsplit(url).scheme not in {"http", "https"}:
        return
    request = urllib.request.Request(url, headers={"User-Agent": user_agent})
    with urllib.request.urlopen(request, timeout=min(timeout, 10)) as response:
        # Keep optional artwork bounded, and never store an HTML error page
        # or an active document under an image filename.
        limit = 8 * 1024 * 1024
        data = response.read(limit + 1)
        if len(data) > limit:
            return
        if data.startswith(b"\xff\xd8\xff"):
            extension = "jpg"
        elif data.startswith(b"\x89PNG\r\n\x1a\n"):
            extension = "png"
        elif data.startswith(b"RIFF") and data[8:12] == b"WEBP":
            extension = "webp"
        else:
            return
        (folder / f"cover.{extension}").write_bytes(data)


@click.command(
    context_settings={"ignore_unknown_options": True, "allow_extra_args": True},
)
@click.option("--url", required=True)
def main(url: str) -> None:
    config = load_config(CONFIG_PATH, hydrate_binaries=False)
    if not config.PODCAST_ARCHIVER_ENABLED:
        print("Podcast Archiver disabled", flush=True)
        emit_archive_result_record("skipped", "PODCAST_ARCHIVER_ENABLED=False")
        return

    # Snapshot cleanup sends SIGTERM to background process groups. Let finite
    # downloads finish during the runner's grace period, including the child.
    signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGTERM})
    print("Podcast Archiver ready", flush=True)
    output_dir = Path(config.SNAP_DIR or ".").resolve() / "podcast_archiver"
    output_dir.mkdir(parents=True, exist_ok=True)
    try:
        request = urllib.request.Request(
            url,
            headers={"User-Agent": str(config.USER_AGENT)},
        )
        # Inspect the same raw bytes Chrome received. Some origins stall a
        # second client even after the browser has finished loading the page.
        document = captured_document_path(output_dir.parent, url)
        # A redirected PDF can have a feed-like URL. Chrome already knows
        # its type, and a second GET can hold the snapshot open for minutes.
        if not document and has_binary_source_navigation(url, output_dir.parent):
            emit_archive_result_record("noresults", "Not a podcast feed")
            return
        # A feed probe would repeat the same TCP or upstream gateway
        # timeout Chrome already waited through for this exact document.
        if not document and (
            has_failed_source_navigation(url, output_dir.parent, connection_only=True)
            or read_source_navigation(url, output_dir.parent).get("status") == 504
        ):
            emit_archive_result_record("failed", "Source navigation failed")
            raise SystemExit(1)
        with (
            document.open("rb")
            if document
            else urllib.request.urlopen(
                request,
                timeout=config.PODCAST_ARCHIVER_TIMEOUT,
            )
        ) as response:
            parser = ET.XMLPullParser(events=("start", "end"))
            is_feed = False
            has_enclosure = False
            cover = ""
            author = ""
            in_entries = False
            in_image = False
            first = True
            try:
                while chunk := response.read(65536):
                    parser.feed(chunk)
                    for item in parser.read_events():
                        assert len(item) == 2
                        event, element = item
                        assert isinstance(element, ET.Element)
                        if first and event == "start":
                            first = False
                            is_feed = element.tag.lower() in {
                                "rss",
                                "{http://www.w3.org/2005/atom}feed",
                                "{http://www.w3.org/1999/02/22-rdf-syntax-ns#}rdf",
                            }
                            if not is_feed:
                                break
                        tag = element.tag.lower()
                        # Episode-specific art must not stand in for the whole show.
                        if event == "start":
                            if tag in {"item", "{http://www.w3.org/2005/atom}entry"}:
                                in_entries = True
                            in_image = in_image or tag == "image"
                        else:
                            if not in_entries:
                                if tag.endswith("}image") and element.get("href"):
                                    cover = element.get("href", "")
                                elif (
                                    tag
                                    == "{http://www.itunes.com/dtds/podcast-1.0.dtd}author"
                                ):
                                    author = (element.text or "").strip()
                                elif (
                                    in_image and tag == "url"
                                ) or tag == "{http://www.w3.org/2005/atom}logo":
                                    cover = cover or (element.text or "").strip()
                                elif tag == "image":
                                    in_image = False
                            if (tag.endswith("enclosure") and element.get("url")) or (
                                tag.endswith("link")
                                and element.get("rel") == "enclosure"
                                and element.get("href")
                            ):
                                has_enclosure = True
                                break
                            element.clear()
                    if not is_feed or has_enclosure:
                        break
            except ET.ParseError:
                pass
        if not is_feed:
            emit_archive_result_record("noresults", "Not a podcast feed")
            return
        if not has_enclosure:
            emit_archive_result_record("noresults", "Feed has no podcast enclosures")
            return

        with tempfile.TemporaryDirectory(prefix=".podcast-", dir=output_dir) as temp:
            staging = Path(temp)
            (staging / "episodes").mkdir()
            (staging / "config.yaml").write_text("{}\n")
            command = [
                str(config.PODCAST_ARCHIVER_BINARY),
                "--config",
                str(staging / "config.yaml"),
                "--feed",
                url,
                "--dir",
                str(staging / "episodes"),
                "--database",
                str(staging / "podcast.db"),
                "--ignore-database",
                "--write-info-json",
            ]
            if config.PODCAST_ARCHIVER_MAX_EPISODES:
                command += ["--max-episodes", str(config.PODCAST_ARCHIVER_MAX_EPISODES)]
            child_env = {
                key: value
                for key, value in os.environ.items()
                if not key.startswith("PODCAST_ARCHIVER_")
            }
            completed = subprocess.run(
                command,
                stdout=sys.stderr,
                stderr=sys.stderr,
                timeout=config.PODCAST_ARCHIVER_TIMEOUT,
                check=False,
                env=child_env,
            )
            if completed.returncode:
                raise RuntimeError(f"podcast-archiver exited {completed.returncode}")
            files = sorted(
                path
                for path in (staging / "episodes").rglob("*")
                if path.is_file()
                and path.suffix.lower() in MEDIA_SUFFIXES
                and path.stat().st_size
            )
            if not files:
                raise RuntimeError("podcast-archiver produced no episode files")
            primary = files[0].relative_to(staging / "episodes")
            if cover:
                # A missing cover must never prevent saving playable episodes.
                try:
                    save_cover(
                        urllib.parse.urljoin(url, cover),
                        files[0].parent,
                        str(config.USER_AGENT),
                        config.PODCAST_ARCHIVER_TIMEOUT,
                    )
                except (OSError, ValueError, http.client.HTTPException) as exc:
                    print(f"Could not save podcast cover: {exc}", file=sys.stderr)
            # Many feeds credit the publisher only at channel level. Preserve
            # a more specific episode credit whenever the downloader found one.
            if author:
                for audio in files:
                    info_path = audio.with_suffix(".info.json")
                    if not info_path.is_file():
                        continue
                    try:
                        info = json.loads(info_path.read_text())
                        if isinstance(info, dict) and not info.get("author"):
                            info["author"] = author
                            info_path.write_text(
                                json.dumps(info, indent=2, ensure_ascii=False)
                            )
                    except (OSError, ValueError) as exc:
                        print(f"Could not add podcast author: {exc}", file=sys.stderr)
            target = output_dir / "episodes"
            backup = staging / "previous"
            if target.exists():
                target.rename(backup)
            try:
                (staging / "episodes").rename(target)
            except OSError:
                if backup.exists():
                    backup.rename(target)
                raise
        emit_archive_result_record(
            "succeeded",
            str(Path("podcast_archiver") / "episodes" / primary),
        )
    except Exception as exc:
        print(f"Podcast Archiver: {exc}", file=sys.stderr)
        emit_archive_result_record("failed", f"{type(exc).__name__}: {exc}")
        raise SystemExit(1)


if __name__ == "__main__":
    main()

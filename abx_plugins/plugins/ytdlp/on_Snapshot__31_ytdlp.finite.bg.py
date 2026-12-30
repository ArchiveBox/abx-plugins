#!/usr/bin/env -S abxpkg run --script --deps-from=./config.json:required_binaries python3
# /// script
# requires-python = ">=3.12"
# ///
# ruff: noqa: E402
"""
Download video/audio from a URL using yt-dlp.

Usage: on_Snapshot__31_ytdlp.finite.bg.py --url=<url>
Output: Downloads video/audio files to SNAP_DIR/ytdlp/

Environment variables:
    YTDLP_ENABLED: Enable yt-dlp extraction (default: True)
    YTDLP_BINARY: Path to yt-dlp binary (default: yt-dlp)
    NODE_BINARY: Path to Node.js binary
    FFMPEG_BINARY: Path to ffmpeg binary
    YTDLP_TIMEOUT: Timeout in seconds (x-fallback: TIMEOUT)
    YTDLP_COOKIES_FILE: Path to cookies file (x-fallback: COOKIES_FILE)
    YTDLP_MAX_SIZE: Maximum file size (default: 750m)
    YTDLP_CHECK_SSL_VALIDITY: Whether to verify SSL certs (x-fallback: CHECK_SSL_VALIDITY)
    YTDLP_ARGS: Default yt-dlp arguments (JSON array)
    YTDLP_ARGS_EXTRA: Extra arguments to append (JSON array)
"""

import signal
import sys

# Finite downloads finish during snapshot cleanup's grace period. ffmpeg
# installs its own SIGTERM handler, replacing an inherited SIG_IGN disposition;
# block the signal before spawning children so it cannot interrupt a merge.
# The runner still owns the entire group at its final SIGKILL deadline.
signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGTERM})

from abx_plugins.plugins.base.utils import emit_process_ready

if any(arg == "--url" or arg.startswith("--url=") for arg in sys.argv[1:]):
    emit_process_ready("yt-dlp download started")

import os
import json
import re
import shutil
import subprocess
import tempfile
import threading
from collections import deque
import time
from contextlib import suppress
from itertools import pairwise
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import psutil

from abx_plugins.plugins.base.audio import probe
from abx_plugins.plugins.ytdlp.download_cache import (
    AUDIO_EXTENSIONS,
    cache_key,
    download_args,
)
from abx_plugins.plugins.base.download_cache import DownloadCache, detach_shared_files
from abx_plugins.plugins.base.utils import (
    emit_archive_result_record,
    has_netscape_cookie_entries,
    load_config,
    read_source_navigation,
    write_text_atomic,
)
from abx_plugins.plugins.responses.documents import captured_document_path
from abx_plugins.plugins.staticfile.utils import has_staticfile_output

import rich_click as click


PLUGIN_DIR = Path(__file__).resolve().parent.name
CONFIG_PATH = Path(__file__).resolve().with_name("config.json")
# yt-dlp extractor overrides loaded via yt-dlp's own plugin system; see the
# override module for why each exists and when to delete it.
YTDLP_PLUGIN_DIRS = Path(__file__).resolve().with_name("yt-dlp-plugins")
CONFIG = load_config(CONFIG_PATH, hydrate_binaries=False)
SNAP_DIR = Path(CONFIG.SNAP_DIR or ".").resolve()
OUTPUT_DIR = SNAP_DIR / PLUGIN_DIR
OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
os.chdir(OUTPUT_DIR)
ACTIVE_PROCESS: subprocess.Popen[str] | None = None
EXECUTOR_ARTIFACT_SUFFIXES = (
    ".stdout.log",
    ".stderr.log",
    ".pid",
    ".sh",
    ".meta.json",
)
AUDIO_VIDEO_EXTENSIONS = (
    ".mp4",
    ".webm",
    ".mkv",
    ".avi",
    ".mov",
    ".flv",
    ".wmv",
    ".m4v",
    ".ogv",
    *AUDIO_EXTENSIONS,
)
MEDIA_EXTENSIONS = (
    *AUDIO_VIDEO_EXTENSIONS,
    ".json",
    ".jpg",
    ".png",
    ".webp",
    ".avif",
    ".gif",
    ".heic",
    ".jpeg",
    ".vtt",
    ".srt",
    ".ass",
    ".lrc",
    ".description",
)


def folder_download_plugin(url: str) -> str | None:
    """Folder providers own container downloads; yt-dlp handles media URLs."""
    parsed = urlsplit(url)
    if (
        parsed.scheme != "https"
        or parsed.username
        or parsed.password
        or parsed.port not in (None, 443)
    ):
        return None
    query = parse_qs(parsed.query)
    if parsed.hostname in {"drive.google.com", "www.drive.google.com"} and (
        re.fullmatch(r"/drive/(?:u/\d+/)?folders/[\w-]+/?", parsed.path)
        or (
            re.fullmatch(r"/(?:u/\d+/)?folderview", parsed.path)
            and re.fullmatch(r"[\w-]+", query.get("id", [""])[0])
        )
    ):
        return "googledrive"
    if (
        parsed.hostname in {"www.dropbox.com", "dropbox.com"}
        and not query.get("preview")
        and (
            parsed.path.startswith("/scl/fo/")
            or re.fullmatch(r"/sh/[^/]+/[^/]+/?", parsed.path)
        )
    ):
        return "dropbox"
    return None


def rel_output(path_str: str | None) -> str | None:
    if not path_str:
        return path_str
    path = Path(path_str)
    resolved = path.absolute()
    if not resolved.exists():
        return path_str
    try:
        return str(resolved.relative_to(SNAP_DIR.resolve()))
    except Exception:
        return path.name or path_str


def save_media_graph():
    """Project public fields only, including when media came from the download cache."""
    records = []
    ffmpeg = shutil.which(CONFIG.FFMPEG_BINARY)
    ffprobe = shutil.which("ffprobe", path=str(Path(ffmpeg).parent)) if ffmpeg else None
    media = {}
    for file in sorted(OUTPUT_DIR.iterdir()):
        if not file.is_symlink() and file.is_file():
            media.setdefault(file.stem, []).append(file)
    for source in sorted(OUTPUT_DIR.glob("*.info.json")):
        try:
            if source.is_symlink() or source.stat().st_size > 8 * 1024 * 1024:
                continue
            info = json.loads(source.read_bytes())
        except (OSError, ValueError, RecursionError):
            continue
        if (
            not isinstance(info, dict)
            or info.get("_type") == "playlist"
            or not info.get("title")
        ):
            continue
        kind = "VideoObject"
        if info.get("track") and info.get("artist"):
            kind = "MusicRecording"
        elif info.get("vcodec") == "none" or f".{info.get('ext')}" in AUDIO_EXTENSIONS:
            kind = "AudioObject"
        node = {
            "@context": "https://schema.org",
            "@type": kind,
            "name": info.get("track") or info["title"],
            "url": info.get("webpage_url"),
            "description": info.get("description"),
            "creator": info.get("uploader") or info.get("channel"),
            "byArtist": info.get("artist"),
            "inAlbum": info.get("album"),
            "thumbnailUrl": info.get("thumbnail"),
        }
        if (
            isinstance(seconds := info.get("duration"), (float, int))
            and 0 <= seconds < 1e9
        ):
            node["duration"] = f"PT{seconds}S"
        if re.fullmatch(r"[0-9]{8}", date := str(info.get("upload_date"))):
            node["uploadDate"] = f"{date[:4]}-{date[4:6]}-{date[6:]}"
        from urllib.parse import quote
        from datetime import UTC, datetime

        record: dict = {k: v for k, v in node.items() if isinstance(v, str) and v}
        # Only point at siblings matching the sanitized sidecar basename.
        stem = source.name.removesuffix(".info.json")
        for file in media.get(stem, ()):
            if file.suffix.lower() in AUDIO_VIDEO_EXTENSIONS:
                record["contentUrl"] = quote(file.name)
                # Direct MP3 URLs often yield only a filename in info.json.
                # The saved file can still identify the song. Never substitute
                # the uploader for the artist or label a multi-stream recording
                # with one stream's credits.
                if kind == "AudioObject" and ffprobe:
                    try:
                        streams = probe(file, ffprobe, 0, float("inf"))
                    except (OSError, ValueError, subprocess.TimeoutExpired):
                        # Missing optional metadata must not lose the download.
                        continue
                    if len(streams) == 1 and not streams[0]["video"]:
                        tags = streams[0]["tags"]
                        if tags.get("artist") and tags.get("title"):
                            record.update(
                                {
                                    "@type": "MusicRecording",
                                    "name": tags["title"],
                                    "byArtist": tags["artist"],
                                },
                            )
                            if album := tags.get("album"):
                                record["inAlbum"] = album
                            if isrc := tags.get("isrc"):
                                record["isrcCode"] = isrc
                        record.setdefault("duration", f"PT{streams[0]['duration']}S")
            if file.suffix.lower() in (".webp", ".png", ".jpg", ".jpeg"):
                record["image"] = {
                    "@type": "ImageObject",
                    "contentUrl": quote(file.name),
                }
        # The downloader emits a flat list. Assign parent links here so
        # every viewer sees the same discussion, including out-of-order replies.
        comments: dict[str, dict] = {}
        parents = {}
        for item in info.get("comments") or []:
            if not isinstance(item, dict) or not isinstance(item.get("text"), str):
                continue
            key = str(item.get("id") or len(comments))
            comment = {"@type": "Comment", "text": item["text"], "identifier": key}
            if item.get("author"):
                comment["author"] = {"@type": "Person", "name": item["author"]}
            if isinstance(item.get("like_count"), int):
                comment["interactionStatistic"] = {
                    "@type": "InteractionCounter",
                    "interactionType": "https://schema.org/LikeAction",
                    "userInteractionCount": item["like_count"],
                }
            stamp = item.get("timestamp")
            if isinstance(stamp, int) and 0 < stamp < 253402300800:
                comment["datePublished"] = datetime.fromtimestamp(
                    stamp,
                    UTC,
                ).isoformat()
            comments[key] = comment
            parents[key] = str(item.get("parent") or "root")
        for key, comment in comments.items():
            parent = parents[key]
            # Cycles and exceptionally deep branches stay readable at the root.
            current = parent
            for _ in range(64):
                if current not in parents:
                    break
                current = parents[current]
            else:
                parent = "root"
            target = (
                comments[parent] if parent != "root" and parent in comments else record
            )
            target.setdefault("comment", []).append(comment)
        if isinstance(info.get("comment_count"), int):
            record["commentCount"] = info["comment_count"]
        index = info.get("playlist_index")
        records.append((index if isinstance(index, int) else float("inf"), record))
    # Use the extractor's order, retaining filename order for unnumbered items.
    records = [row for _, row in sorted(records, key=lambda item: item[0])]
    paths = {
        "MusicRecording": "MusicRecording.jsonld",
        "VideoObject": "VideoObject.jsonld",
        "AudioObject": "AudioObject.jsonld",
    }
    kinds = {row["@type"] for row in records}
    target = paths[kinds.pop()] if len(kinds) == 1 else "graph.jsonld"
    if records:
        write_text_atomic(OUTPUT_DIR / target, json.dumps(records, ensure_ascii=False))
    for name in [*paths.values(), "graph.jsonld"]:
        if name != target or not records:
            (OUTPUT_DIR / name).unlink(missing_ok=True)


def downloaded_files(output_dir: Path) -> list[Path]:
    return [
        f
        for f in output_dir.glob("*")
        if f.is_file()
        and f.suffix.lower() in MEDIA_EXTENSIONS
        and not f.name.endswith(".part")
        and not any(f.name.endswith(suffix) for suffix in EXECUTOR_ARTIFACT_SUFFIXES)
    ]


def selected_output(downloads: list[Path]) -> str | None:
    if not downloads:
        return None
    primary = next(
        (f for f in downloads if f.suffix.lower() in AUDIO_VIDEO_EXTENSIONS),
        downloads[0],
    )
    return str(primary)


def stop_active_process() -> None:
    if ACTIVE_PROCESS is None or ACTIVE_PROCESS.poll() is not None:
        return
    # This is an explicit deadline, unlike polite snapshot cleanup. Killing
    # only yt-dlp leaves its active ffmpeg subprocess running without an owner.
    with suppress(psutil.NoSuchProcess):
        children = psutil.Process(ACTIVE_PROCESS.pid).children(recursive=True)
        for child in reversed(children):
            with suppress(psutil.NoSuchProcess):
                child.kill()
        psutil.wait_procs(children, timeout=5)
    ACTIVE_PROCESS.kill()
    ACTIVE_PROCESS.wait(timeout=5)


def flush_result_and_exit(signum: int, frame) -> None:
    stop_active_process()
    emit_archive_result_record("failed", "yt-dlp interrupted")
    sys.exit(1)


def save_ytdlp(url: str) -> tuple[bool, str | None, str]:
    """
    Download video/audio using yt-dlp.

    Returns: (success, output_path, error_message)
    """
    timeout = CONFIG.YTDLP_TIMEOUT
    check_ssl = CONFIG.YTDLP_CHECK_SSL_VALIDITY
    cookies_file = CONFIG.YTDLP_COOKIES_FILE
    max_size = CONFIG.YTDLP_MAX_SIZE
    ytdlp_args = download_args(CONFIG.YTDLP_ARGS, url)
    ytdlp_args_extra = CONFIG.YTDLP_ARGS_EXTRA

    binary = str(CONFIG.YTDLP_BINARY)
    node_binary = str(CONFIG.NODE_BINARY)
    ffmpeg_binary = str(CONFIG.FFMPEG_BINARY)

    # Output directory is current directory (hook already runs in output dir)
    output_dir = Path(".")

    # Build command (later options take precedence)
    cmd = [
        binary,
        # Before YTDLP_ARGS so a user's --no-plugin-dirs can still opt out.
        f"--plugin-dirs={YTDLP_PLUGIN_DIRS}",
        *ytdlp_args,
        # Format with max_size limit (appended after YTDLP_ARGS so it can be overridden by YTDLP_ARGS_EXTRA)
        # Streams may not advertise size until transfer. Apply the same limit
        # to the downloader instead of falling back to an unbounded format.
        f"--format=(bv*+ba/b)[filesize<=?{max_size}][filesize_approx<=?{max_size}]",
        f"--max-filesize={max_size}",
        f"--js-runtimes=node:{node_binary}",
    ]
    if ffmpeg_binary and any(
        sep in ffmpeg_binary for sep in (os.sep, os.altsep) if sep
    ):
        cmd.extend(["--ffmpeg-location", ffmpeg_binary])

    if not check_ssl:
        cmd.append("--no-check-certificate")
    elif os.environ.get("SSL_CERT_FILE"):
        # yt-dlp otherwise uses certifi, which omits the CA supplied by the runner.
        cmd.extend(["--compat-options", "no-certifi"])

    # yt-dlp writes its jar back on exit. Use an anonymous file so an old
    # download cannot overwrite an extension sync, and even SIGKILL leaves
    # no named copy behind once the process group exits.
    jar = (
        tempfile.TemporaryFile() if has_netscape_cookie_entries(cookies_file) else None
    )
    if jar is not None:
        cmd.extend(["--cookies", f"/dev/fd/{jar.fileno()}"])

    if ytdlp_args_extra:
        cmd.extend(ytdlp_args_extra)

    if "--newline" not in cmd:
        cmd.append("--newline")

    # yt-dlp stores request cookies in info.json, including nested formats. Keep
    # its raw metadata outside the served archive even if this hook is killed.
    # Reserve both metadata destinations after user args; media templates remain
    # configurable, but metadata uses the normal sanitized title-based filenames.
    metadata_dir = tempfile.TemporaryDirectory(prefix="archivebox-ytdlp-metadata-")
    # A completed file can keep its original timestamp on both --continue
    # and --mtime. Ask yt-dlp for the final path after processing and moves.
    completed = Path(metadata_dir.name) / "downloads.jsonl"
    completed.touch()
    cmd.extend(["--print-to-file", "after_move:%(filepath)j", str(completed)])
    # --add-metadata also attaches raw info.json to MKV/MKA. Keep ordinary
    # title/chapters metadata, but use only the sanitized sidecar for full JSON.
    cmd.append("--no-embed-info-json")
    for kind in ("infojson", "pl_infojson"):
        cmd.extend(
            [
                "--paths",
                f"{kind}:{metadata_dir.name}",
                "--output",
                f"{kind}:%(title)s.%(ext)s",
            ],
        )

    # The generic extractor otherwise requests the article a second time.
    # Pass only a completed main document for this URL, never a DOM rewrite.
    env = {**os.environ, "YTDLP_CAPTURED_DOCUMENT": ""}
    navigation = read_source_navigation(url, SNAP_DIR)
    mime = (navigation.get("content_type") or "").split(";", 1)[0].strip().lower()
    if mime in ("text/html", "application/xhtml+xml"):
        if document := captured_document_path(SNAP_DIR, url):
            env["YTDLP_CAPTURED_DOCUMENT"] = json.dumps(
                [
                    url,
                    navigation["finalUrl"],
                    str(document),
                    navigation["content_type"],
                ],
            )

    def run_ytdlp() -> tuple[int, str]:
        global ACTIVE_PROCESS
        # Forward progress directly. Only stderr can request impersonation,
        # and each attempt needs its own diagnostics for error classification.
        lines: deque[str] = deque(maxlen=256)
        if jar is not None:
            # /dev/fd shares the file position on macOS. Start every attempt
            # with a fresh copy, including the generic impersonation retry.
            jar.seek(0)
            jar.truncate()
            with open(cookies_file, "rb") as source:
                shutil.copyfileobj(source, jar)
            jar.seek(0)
        process = subprocess.Popen(
            [*cmd, url],
            pass_fds=(jar.fileno(),) if jar is not None else (),
            env=env,
            stdout=sys.stderr,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
        )
        ACTIVE_PROCESS = process

        def _read_stderr() -> None:
            if process.stderr:
                for line in process.stderr:
                    lines.append(line[-4096:])
                    sys.stderr.write(line)

        reader = threading.Thread(target=_read_stderr, daemon=True)
        reader.start()
        try:
            returncode = process.wait(timeout=deadline - time.monotonic())
        except subprocess.TimeoutExpired:
            stop_active_process()
            raise
        finally:
            reader.join(timeout=1)
            ACTIVE_PROCESS = None
        return returncode, "".join(lines)

    try:
        print(f"[ytdlp] Starting download (timeout={timeout}s)", file=sys.stderr)
        sidecars = {
            file: file.stat().st_mtime_ns
            for file in downloaded_files(output_dir)
            if file.suffix.lower() not in AUDIO_VIDEO_EXTENSIONS
        }
        deadline = time.monotonic() + timeout
        returncode, stderr = run_ytdlp()
        if returncode != 0 and "impersonate" in stderr.lower():
            # yt-dlp replaces previous options for the same extractor. Extend
            # the last generic argument and respect explicit impersonation settings.
            generic_args = []
            for previous, arg in pairwise(cmd):
                if previous == "--extractor-args" or arg.startswith(
                    "--extractor-args=",
                ):
                    value = arg.removeprefix("--extractor-args=")
                    if value.lower().startswith("generic:"):
                        generic_args = value.partition(":")[2].split(";")
            if not any(
                arg.partition("=")[0].lower() == "impersonate" for arg in generic_args
            ):
                print("[ytdlp] Retrying with generic:impersonate", file=sys.stderr)
                generic_args.append("impersonate")
                cmd.extend(["--extractor-args", "generic:" + ";".join(generic_args)])
                returncode, stderr = run_ytdlp()

        # Metadata and thumbnails can be written before a media download fails.
        # Preserve those files, but do not let them hide the yt-dlp error.
        with completed.open(encoding="utf-8") as paths:
            media = {Path(json.loads(line)).absolute() for line in paths}
        output = selected_output(
            [
                file
                for file in downloaded_files(output_dir)
                if (
                    file.absolute() in media
                    if file.suffix.lower() in AUDIO_VIDEO_EXTENSIONS
                    else sidecars.get(file) != file.stat().st_mtime_ns
                )
            ],
        )
        if output and returncode == 0:
            return True, output, ""
        else:
            # Setup warnings may contain HTTP errors even when fallback extraction
            # succeeds. Keep terminal ERROR blocks, including continuation lines.
            error_output = "\n".join(
                re.findall(
                    r"(?ms)^ERROR:.*?(?=^(?:WARNING:|ERROR:|\[[^\n]*\])|\Z)",
                    stderr,
                ),
            )

            # These are NOT errors - page simply has no downloadable media
            # Return success with no output (legitimate "nothing to download")
            if "ERROR: Unsupported URL" in stderr:
                return True, "No media found", ""
            if "URL could be a direct video link" in stderr:
                return True, "No media found", ""
            if re.search(
                r"(?m)^ERROR: \[twitter(?:\+archivebox)?\] \d+: No video could be found in this tweet$",
                stderr,
            ):
                return True, "No media found", ""
            # Substack's extractor recognizes text newsletters but cannot
            # download them as media. Preserve genuine HTTP/extraction errors.
            if re.search(
                r'(?m)^ERROR: \[Substack(?:\+archivebox)?\] [^:\n]+: Page type "newsletter" is not supported;',
                stderr,
            ):
                return True, "No media found", ""
            if returncode == 0:
                return True, "No media found", ""

            # These ARE errors - something went wrong
            if "HTTP Error 404" in error_output:
                return False, None, "404 Not Found"
            if "HTTP Error 403" in error_output:
                return False, None, "403 Forbidden"
            if "Unable to extract" in error_output:
                return False, None, "Unable to extract media info"
            # Reddit's extractor reports text-only posts with this expected
            # no-format error. Keep HTTP and extraction failures above authoritative.
            if re.search(
                r"(?m)^ERROR: \[Reddit(?:\+archivebox)?\] [0-9a-z]+: No media found$",
                stderr,
            ):
                return True, "No media found", ""

            return False, None, f"yt-dlp error: {stderr}"

    except subprocess.TimeoutExpired:
        return False, None, f"Timed out after {timeout} seconds"
    except Exception as e:
        return False, None, f"{type(e).__name__}: {e}"
    finally:
        if jar is not None:
            jar.close()
        # Preserve useful metadata on failed/timed-out downloads too. Sanitize a
        # separate serialized copy, never the live info dict or authentication jar.
        # The private directory also prevents exposure before this boundary runs.
        try:
            for source in Path(metadata_dir.name).glob("*.info.json"):
                try:
                    data = json.loads(source.read_bytes())
                except (ValueError, OSError, RecursionError) as error:
                    print(
                        f"Ignoring incomplete {source.name}: {error}",
                        file=sys.stderr,
                    )
                    continue

                def without_cookies(value):
                    if isinstance(value, dict):
                        return {
                            key: without_cookies(item)
                            for key, item in value.items()
                            if key.lower() not in {"cookies", "cookie", "set-cookie"}
                        }
                    if isinstance(value, list):
                        return [without_cookies(item) for item in value]
                    return value

                write_text_atomic(
                    output_dir / source.name,
                    json.dumps(without_cookies(data), ensure_ascii=False, indent=2)
                    + "\n",
                )
        finally:
            metadata_dir.cleanup()


@click.command(
    context_settings={"ignore_unknown_options": True, "allow_extra_args": True},
)
@click.option("--url", required=True, help="URL to download video/audio from")
def main(url: str):
    """Download video/audio from a URL using yt-dlp."""

    try:
        # Check if yt-dlp downloading is enabled
        if not CONFIG.YTDLP_ENABLED:
            print("Skipping ytdlp (YTDLP_ENABLED=False)", file=sys.stderr)
            emit_archive_result_record("skipped", "YTDLP_ENABLED=False")
            sys.exit(0)

        # Direct inputs can also be stylesheets, even without HTML discovery.
        if urlsplit(url).path.lower().endswith(".css"):
            emit_archive_result_record("noresults", "No media found")
            return

        # Folder URLs are containers, not media. The provider hooks reuse the
        # browser session and download them once, without yt-dlp's separate
        # folder API crawl (or a duplicate ZIP saved as unknown_video).
        if provider := folder_download_plugin(url):
            emit_archive_result_record(
                "noresults",
                f"Folder URL is not media; enable {provider} to download its files",
            )
            sys.exit(0)

        # Check if staticfile extractor already handled this (permanent skip)
        if has_staticfile_output():
            print(
                "Skipping ytdlp - staticfile extractor already downloaded this",
                file=sys.stderr,
            )
            emit_archive_result_record("succeeded", "staticfile already handled")
            sys.exit(0)

        cache = DownloadCache.for_media(
            OUTPUT_DIR,
            CONFIG,
            cache_key(CONFIG.model_dump(), url),
        )
        if reused := cache.restore():
            save_media_graph()
            emit_archive_result_record(
                "succeeded",
                str(reused[0].relative_to(SNAP_DIR)),
            )
            sys.exit(0)

        detach_shared_files(OUTPUT_DIR)
        success, output, error = save_ytdlp(url)

        if success:
            status = "noresults" if output == "No media found" else "succeeded"
            downloads = []
            if cache.entry and status == "succeeded" and output:
                primary = Path(output).absolute()
                if primary.suffix.lower() in AUDIO_VIDEO_EXTENSIONS:
                    files = downloaded_files(OUTPUT_DIR)
                    downloads = [primary, *(f for f in files if f != primary)]
            if cache.feed:
                previous = cache.restore(downloads)
                if previous and not downloads:
                    status, output = "succeeded", str(previous[0])
            else:
                cache.remember(downloads)
            save_media_graph()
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
    signal.signal(signal.SIGINT, flush_result_and_exit)
    main()

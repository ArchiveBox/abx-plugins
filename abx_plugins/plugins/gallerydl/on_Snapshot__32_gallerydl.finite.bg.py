#!/usr/bin/env -S abxpkg run --script python3
# /// script
# requires-python = ">=3.12"
# ///
# ruff: noqa: E402
#
# Download image galleries from a URL using gallery-dl binary, handling SSL verification,
# cookies, and timeout configurations via environment variables.
#
# Usage:
#     ./on_Snapshot__32_gallerydl.finite.bg.py --url=<url> > events.jsonl

import signal
import sys

# Snapshot cleanup sends SIGTERM to the whole hook process group before
# the SIGKILL deadline. This finite background hook can still finish in
# time. Exiting on SIGTERM would record a failed ArchiveResult.
# Setting SIG_IGN before imports or subprocess creation also makes gallery-dl inherit
# the same disposition across exec, so the whole process group either finishes
# its work and exits normally or is stopped by the later SIGKILL deadline.
signal.signal(signal.SIGTERM, signal.SIG_IGN)

import json
import os
import subprocess
import threading
from pathlib import Path
from urllib.parse import urlsplit

from abx_plugins.plugins.gallerydl.download_cache import cache_key
from abx_plugins.plugins.base.download_cache import DownloadCache, detach_shared_files
from abx_plugins.plugins.base.utils import (
    write_text_atomic,
    emit_process_ready,
    emit_archive_result_record,
    has_netscape_cookie_entries,
    has_staticfile_output,
    load_config,
    load_required_binary_from_config,
)

import rich_click as click


# Extractor metadata
PLUGIN_NAME = "gallerydl"
BIN_NAME = "gallery-dl"
PLUGIN_DIR = Path(__file__).resolve().parent.name
CONFIG = load_config(hydrate_binaries=False)
SNAP_DIR = Path(CONFIG.SNAP_DIR or ".").resolve()
OUTPUT_DIR = SNAP_DIR / PLUGIN_DIR
OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
os.chdir(OUTPUT_DIR)
EXECUTOR_ARTIFACT_SUFFIXES = (
    ".stdout.log",
    ".stderr.log",
    ".pid",
    ".sh",
    ".meta.json",
)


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


def save_media_graph(url):
    """Expose only public fields and local files, never the full extractor response."""
    from urllib.parse import quote
    from mimetypes import guess_type

    items = []
    target = OUTPUT_DIR / "ItemList.jsonld"
    for file in sorted(OUTPUT_DIR.rglob("*")):
        mime = guess_type(file.name)[0] or ""
        if (
            not mime.startswith(("image/", "video/", "audio/"))
            or file.is_symlink()
            or not file.is_file()
        ):
            continue
        node = {
            "@type": mime.split("/")[0].capitalize() + "Object",
            "encodingFormat": mime,
            "contentUrl": quote(file.relative_to(OUTPUT_DIR).as_posix()),
            "url": url,
            "name": file.stem,
        }
        for source in (file.with_name(file.name + ".json"), file.with_suffix(".json")):
            try:
                if source.is_symlink() or source.stat().st_size > 8 * 1024 * 1024:
                    continue
                info = json.loads(source.read_bytes())
            except (ValueError, OSError, RecursionError):
                continue
            if not isinstance(info, dict):
                continue
            for key, field in (
                ("title", "name"),
                ("description", "description"),
                ("content", "caption"),
                ("date", "datePublished"),
                ("post_url", "url"),
            ):
                if isinstance(info.get(key), str) and info[key]:
                    node[field] = info[key]
            author = info.get("author") or info.get("uploader") or info.get("user")
            if isinstance(author, dict):
                author = author.get("name") or author.get("username")
            if isinstance(author, str):
                node["creator"] = {"@type": "Person", "name": author}
            break
        items.append(node)
    if items:
        write_text_atomic(
            target,
            json.dumps(
                {
                    "@context": "https://schema.org",
                    "@type": "ItemList",
                    "itemListElement": items,
                },
                ensure_ascii=False,
            ),
        )
    else:
        target.unlink(missing_ok=True)


def save_gallery(
    url: str,
    binary: str,
    cache: DownloadCache,
) -> tuple[bool, str | None, str]:
    """
    Download gallery using gallery-dl.

    Returns: (success, output_path, error_message)
    """
    # Load config from config.json (auto-resolves x-aliases and x-fallback from env)
    config = load_config(hydrate_binaries=False)
    timeout = config.GALLERYDL_TIMEOUT
    check_ssl = config.GALLERYDL_CHECK_SSL_VALIDITY
    gallerydl_args = config.GALLERYDL_ARGS
    gallerydl_args_extra = config.GALLERYDL_ARGS_EXTRA
    cookies_file = config.GALLERYDL_COOKIES_FILE

    # Output directory is current directory (hook already runs in output dir)
    output_dir = Path(OUTPUT_DIR)

    # gallery-dl interprets a wiki root as "download every file on this
    # wiki". Ask its installed site registry only for root URLs. Chrome
    # often already followed the redirect to the actual main article.
    source = urlsplit(url)
    if source.path in ("", "/") and not source.query and not source.fragment:
        info = subprocess.run(
            [binary, "--extractor-info", url],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        if '"wiki" / "wikimedia"' in info.stdout:
            try:
                navigation = json.loads(
                    (SNAP_DIR / "chrome/navigation.json").read_text(),
                )
            except (OSError, ValueError):
                navigation = {}
            final_url = (
                navigation.get("finalUrl") if isinstance(navigation, dict) else None
            )
            article = urlsplit(final_url) if isinstance(final_url, str) else None
            if not (
                article
                and navigation.get("url") == url
                and article.scheme in ("http", "https")
                and article.netloc == source.netloc
                and article.path.startswith("/wiki/")
                and len(article.path) > len("/wiki/")
            ):
                print("Skipping site-wide wiki download", file=sys.stderr)
                return True, "No gallery found", ""
            url = article.geturl()

    # Build command
    # Use -D for exact directory (flat structure) instead of -d (nested structure)
    # Provider rate-limit waits can bypass --retries (Imgur sleeps 600s).
    # Use gallery-dl's native action policy to retain a failed exit immediately;
    # explicit configured arguments below may override this default policy.
    actions = {"info:^Waiting .+ [(]rate limit[)]$": "exit 1"}
    # DeviantArt loops inside its API client on 429, outside the HTTP retry
    # policy. Honor our --retries=0 there too, unless the caller changes it.
    retry_args = [
        arg
        for arg in (*gallerydl_args, *gallerydl_args_extra)
        if arg.startswith(("-R", "--retries")) or "retries=" in arg
    ]
    if retry_args and retry_args[-1] == "--retries=0":
        actions["warning:^API responded with 429 .* Using [0-9]+s delay[.]$"] = "exit 1"
    cmd = [
        binary,
        # Share Chrome identity while leaving native user arguments in control.
        *(["--user-agent", config.USER_AGENT] if config.USER_AGENT else []),
        "--option",
        "actions=" + json.dumps(actions),
        *gallerydl_args,
        "-D",
        str(output_dir),
    ]

    if not check_ssl:
        cmd.append("--no-check-certificate")

    if has_netscape_cookie_entries(cookies_file):
        # A response cookie belongs to this download. Writing the jar back
        # could undo an extension sync while another snapshot is starting.
        cmd.extend(["-C", cookies_file, "--option", "cookies-update=false"])

    if gallerydl_args_extra:
        cmd.extend(gallerydl_args_extra)

    cmd.append(url)

    try:
        print("downloading gallery media...", file=sys.stderr)
        print(f"[gallerydl] Starting download (timeout={timeout}s)", file=sys.stderr)
        output_lines: list[str] = []
        process = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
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
        combined_output = "".join(output_lines)

        # Check if any gallery files were downloaded (search recursively)
        gallery_extensions = (
            ".jpg",
            ".jpeg",
            ".png",
            ".gif",
            ".webp",
            ".bmp",
            ".svg",
            ".mp4",
            ".webm",
            ".mkv",
            ".avi",
            ".mov",
            ".flv",
            ".json",
            ".txt",
            ".zip",
        )

        downloaded_files = [
            f
            for f in output_dir.rglob("*")
            if f.is_file()
            and f.suffix.lower() in gallery_extensions
            and not any(
                f.name.endswith(suffix) for suffix in EXECUTOR_ARTIFACT_SUFFIXES
            )
        ]

        # Metadata is written before downloads, and previous captures remain
        # on reruns. Neither may hide a gallery-dl failure.
        if process.returncode == 0:
            # gallery-dl can rewrite metadata even when every image was skipped.
            media = [
                f for f in downloaded_files if f.suffix.lower() not in {".json", ".txt"}
            ]
            images = [
                f
                for f in media
                if f.suffix.lower()
                in (".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp")
            ]
            if media:
                primary = (images or media)[0]
                files = [primary, *(f for f in downloaded_files if f != primary)]
                if cache.feed:
                    cache.restore(files)
                else:
                    cache.remember(files)
                return True, str(primary), ""
            if cache.feed and (previous := cache.restore([])):
                return True, str(previous[0]), ""
            if downloaded_files:
                return True, str(downloaded_files[0]), ""
            return True, "No gallery found", ""
        else:
            stderr = combined_output

            # These are NOT errors - page simply has no downloadable gallery
            # Return success with no output (legitimate "nothing to download")
            stderr_lower = stderr.lower()
            if "unsupported url" in stderr_lower:
                return True, "No gallery found", ""
            if "no results" in stderr_lower:
                return True, "No gallery found", ""
            if (
                "authrequired" in stderr_lower
                or "authenticated cookies needed" in stderr_lower
            ):
                return True, "No gallery found", ""

            # These ARE errors - something went wrong
            if "404" in stderr:
                return False, None, "404 Not Found"
            if "403" in stderr:
                return False, None, "403 Forbidden"
            if "unable to extract" in stderr_lower:
                return False, None, "Unable to extract gallery info"

            return False, None, f"gallery-dl error: {stderr}"

    except subprocess.TimeoutExpired:
        return False, None, f"Timed out after {timeout} seconds"
    except Exception as e:
        return False, None, f"{type(e).__name__}: {e}"


@click.command(
    context_settings={"ignore_unknown_options": True, "allow_extra_args": True},
)
@click.option("--url", required=True, help="URL to download gallery from")
def main(url: str):
    """Download image gallery from a URL using gallery-dl."""

    output = None
    error = ""

    try:
        config = load_config(hydrate_binaries=False)

        # Check if gallery-dl is enabled
        if not config.GALLERYDL_ENABLED:
            print("Skipping gallery-dl (GALLERYDL_ENABLED=False)", file=sys.stderr)
            emit_archive_result_record("skipped", "GALLERYDL_ENABLED=False")
            sys.exit(0)

        # Check if staticfile extractor already handled this (permanent skip)
        if has_staticfile_output():
            print(
                "Skipping gallery-dl - staticfile extractor already downloaded this",
                file=sys.stderr,
            )
            emit_archive_result_record("noresults", "staticfile already handled")
            sys.exit(0)

        cache = DownloadCache.for_media(
            OUTPUT_DIR,
            config,
            cache_key(config.model_dump(), url),
        )
        if reused := cache.restore():
            save_media_graph(url)
            emit_archive_result_record(
                "succeeded",
                str(reused[0].relative_to(SNAP_DIR)),
            )
            sys.exit(0)

        detach_shared_files(OUTPUT_DIR)
        binary = load_required_binary_from_config(
            config.GALLERYDL_BINARY,
            Path(__file__).with_name("config.json"),
            install=True,
        )
        if not binary.loaded_abspath:
            raise RuntimeError("gallery-dl binary could not be resolved")

        emit_process_ready("gallery-dl download started")
        success, output, error = save_gallery(url, str(binary.loaded_abspath), cache)

        if success:
            status = "noresults" if output == "No gallery found" else "succeeded"
            if status == "succeeded":
                save_media_graph(url)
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

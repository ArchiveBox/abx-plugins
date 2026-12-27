"""Recognize saved audio streams without loading a whole concert into memory."""

import asyncio
import hashlib
import io
import json
import mimetypes
import os
import shutil
import subprocess
import sys
import wave
from importlib import import_module
from pathlib import Path
from typing import Any

from abx_plugins.plugins.base.download_cache import shared_file_metadata
from abx_plugins.plugins.base.utils import (
    emit_archive_result_record,
    walk_output_dir,
    write_text_atomic,
)

# Captured playlists can name other files or remote streams. Only decode
# self-contained media, even when a server gave a playlist an audio suffix.
INPUT = [
    "-v",
    "error",
    "-protocol_whitelist",
    "file",
    "-format_whitelist",
    "aac,ac3,aiff,amr,ape,asf,avi,caf,dts,eac3,flac,flv,matroska,webm,mov,mp4,m4a,3gp,3g2,mj2,mp3,mpeg,mpegts,ogg,opus,wav,wv",
]
RATE = 16000
BYTES_PER_SECOND = 2 * RATE


def media_files(root):
    seen = set()
    for directory, dirs, names in walk_output_dir(root):
        dirs[:] = [
            d
            for d in dirs
            if not d.startswith(".")
            and d
            not in {
                "shazam",
                "whosampled",
                "chrome_profile",
                "archivebox-extensions",
            }
        ]
        for name in sorted(names):
            path = directory / name
            mime = mimetypes.guess_type(name)[0] or ""
            if not mime.startswith(
                ("audio/", "video/")
            ) and path.suffix.lower() not in {
                "",
                ".bin",
                ".mka",
                ".m4b",
                ".opus",
                ".oga",
                ".weba",
                ".ts",
                ".aac",
                ".flac",
            }:
                continue
            if not path.is_file():
                continue
            # Follow only local response aliases or validated download cache references.
            if (
                path.is_symlink()
                and not path.resolve().is_relative_to(root)
                and not shared_file_metadata(path, os.environ)
            ):
                continue
            info = path.stat()
            identity = (info.st_dev, info.st_ino)
            if identity not in seen:
                seen.add(identity)
                yield path, info


def probe(path, ffprobe, low, high):
    result = subprocess.run(
        [
            ffprobe,
            *INPUT,
            "-select_streams",
            "a",
            "-show_entries",
            "stream=index,duration:format=duration:stream_tags=artist,title,isrc:format_tags=artist,title,isrc",
            "-of",
            "json",
            str(path),
        ],
        capture_output=True,
        timeout=30,
    )
    if result.returncode:
        return []
    data = json.loads(result.stdout)
    container = data.get("format", {})
    streams = []
    for stream in data.get("streams", []):
        duration = float(stream.get("duration") or container.get("duration") or 0)
        if low < duration < high:
            tags = {
                k.lower(): v
                for obj in (container, stream)
                for k, v in obj.get("tags", {}).items()
            }
            streams.append(
                {"stream": stream["index"], "duration": duration, "tags": tags}
            )
    return streams


def windows(path, ffmpeg, stream):
    # Shazam fingerprints 12 seconds. Keep six seconds of overlap so a track
    # change near a boundary still gets a clean window. Include the last tail.
    command = [
        ffmpeg,
        "-nostdin",
        *INPUT,
        "-i",
        str(path),
        "-map",
        f"0:{stream}",
        "-ac",
        "1",
        "-ar",
        str(RATE),
        "-f",
        "s16le",
        "pipe:1",
    ]
    with subprocess.Popen(command, stdout=subprocess.PIPE) as process:
        assert process.stdout
        try:
            block = process.stdout.read(12 * BYTES_PER_SECOND)
            start = 0
            while block:
                buf = io.BytesIO()
                with wave.open(buf, "wb") as wav:
                    wav.setparams((1, 2, RATE, 0, "NONE", "NONE"))
                    wav.writeframes(block)
                yield start, start + len(block) / BYTES_PER_SECOND, buf.getvalue()
                next_block = process.stdout.read(6 * BYTES_PER_SECOND)
                if not next_block:
                    break
                block = block[6 * BYTES_PER_SECOND :] + next_block
                start += 6
            if process.wait() or not block:
                raise ValueError(f"Could not decode {path.name}")
        finally:
            if process.poll() is None:
                process.kill()


async def recognize(client, path, ffmpeg, item):
    RateLimited = import_module("shazamio.exceptions").RateLimited

    tracks = {}
    for start, end, wav in windows(path, ffmpeg, item["stream"]):
        # Space requests even on fast networks. ShazamIO normally retries
        # throttled requests twenty times, which can stall an entire capture.
        if start:
            await asyncio.sleep(2)
        try:
            async with asyncio.timeout(8):
                result = await client.recognize(wav)
        except Exception as error:
            # A missing window must not erase matches or truncate the rest of a mix.
            item.setdefault("errors", []).append(
                {"start": start, "end": end, "error": type(error).__name__}
            )
            if isinstance(error, RateLimited):
                item["rate_limited"] = True
                break
            continue
        if not result.get("track"):
            if result.get("matches") != []:
                raise ValueError("Invalid Shazam response")
            continue
        match = result["track"]
        track = tracks.setdefault(
            match["key"],
            {
                "key": match["key"],
                "title": match["title"],
                "artist": match["subtitle"],
                "url": match.get("url"),
                "windows": [],
                "isrc": match.get("isrc"),
                "apple_id": next(
                    (
                        a.get("id")
                        for a in match.get("hub", {}).get("actions", [])
                        if a.get("type") == "applemusicplay"
                    ),
                    None,
                ),
            },
        )
        # Keep non-contiguous appearances, including reprises in live sets.
        track["windows"].append({"start": start, "end": end})
    return list(tracks.values())


def previous_tracks(root):
    # WhoSampled can also run alone. Only reuse fingerprints for the exact
    # file version and stream that Shazam examined earlier in this snapshot.
    source = root / "shazam" / "shazam.json"
    if (
        not source.is_file()
        or not source.resolve().is_relative_to(root)
        or source.stat().st_size > 16 * 1024 * 1024
    ):
        return {}
    try:
        files = json.loads(source.read_text())["files"]
        cached = {}
        for f in files:
            tracks = f["tracks"]
            if not isinstance(tracks, list) or not all(
                isinstance(t, dict)
                and all(isinstance(t.get(k), str) for k in ("title", "artist"))
                for t in tracks
            ):
                continue
            if not all(
                isinstance(e, dict) and isinstance(e.get("error"), str)
                for e in f.get("errors", [])
            ):
                continue
            if any(
                t.get("isrc") is not None and not isinstance(t["isrc"], str)
                for t in tracks
            ):
                continue
            cached[f["sha256"], f["stream"]] = {
                k: f[k] for k in ("tracks", "rate_limited", "error", "errors") if k in f
            }
        return cached
    except (KeyError, TypeError, ValueError, OSError, AttributeError):
        return {}


async def scan(root, ffmpeg, low, high, reuse):
    # These libraries live in the plugin's abxpkg environment, so discovery
    # and other plugins need no recognition dependencies.
    ExponentialRetry = import_module("aiohttp_retry").ExponentialRetry
    Shazam = import_module("shazamio").Shazam
    HTTPClient = import_module("shazamio.client").HTTPClient

    ffprobe = shutil.which("ffprobe") or str(
        Path(ffmpeg).resolve().with_name("ffprobe")
    )
    cached = previous_tracks(root) if reuse else {}
    files = []
    limited = any(entry.get("rate_limited") for entry in cached.values())
    async with HTTPClient(retry_options=ExponentialRetry(attempts=1)) as http:
        client = Shazam(http_client=http)
        for path, info in media_files(root):
            streams = probe(path, ffprobe, low, high)
            if not streams:
                continue
            # Several downloaders can save identical content under different
            # paths. Fingerprint it once, preserving the provenance of each copy.
            with path.open("rb") as media:
                digest = hashlib.file_digest(media, "sha256").hexdigest()
            for stream in streams:
                name = path.relative_to(root).as_posix()
                item: dict[str, Any] = {
                    **stream,
                    "path": name,
                    "size": info.st_size,
                    "sha256": digest,
                }
                key = (digest, stream["stream"])
                try:
                    if key in cached:
                        item.update(cached[key])
                        item["tracks"] = [dict(t) for t in item["tracks"]]
                    elif limited:
                        item.update(error="Shazam rate limit", tracks=[])
                    else:
                        item["tracks"] = await recognize(client, path, ffmpeg, item)
                        limited = item.get("rate_limited", False)
                except Exception as error:
                    # One corrupt download must not discard other files' matches.
                    item.update(error=f"{type(error).__name__}: {error}", tracks=[])
                cached[key] = {
                    k: item[k]
                    for k in ("tracks", "rate_limited", "error", "errors")
                    if k in item
                }
                files.append(item)
    return files


def identify(config, plugin, low, high, enrich=None):
    if not getattr(config, f"{plugin.upper()}_ENABLED"):
        emit_archive_result_record("skipped", f"{plugin.upper()}_ENABLED=False")
        return
    root = Path(config.SNAP_DIR or ".").resolve()
    output = root / plugin / f"{plugin}.json"
    try:
        ffmpeg = shutil.which(config.FFMPEG_BINARY)
        if not ffmpeg:
            raise FileNotFoundError(config.FFMPEG_BINARY)
        files = asyncio.run(scan(root, ffmpeg, low, high, enrich is not None))
        extra = enrich(files, config) if enrich and files else {}
        errors = [f["error"] for f in files if "error" in f]
        tracks = [t for f in files for t in f["tracks"]]
        errors.extend(e["error"] for f in files for e in f.get("errors", []))
        if errors and tracks:
            print(f"{len(errors)} audio errors: {errors[0]}", file=sys.stderr)
        if files or output.exists():
            if output.parent.is_symlink():
                raise ValueError("Invalid plugin output directory")
            output.parent.mkdir(exist_ok=True)
            write_text_atomic(
                output,
                json.dumps({"files": files, **extra}, indent=2, ensure_ascii=False),
            )
        if errors and not tracks:
            raise RuntimeError(
                "Shazam rate limit"
                if any(f.get("rate_limited") for f in files)
                else errors[0]
            )
        if tracks:
            emit_archive_result_record("succeeded", f"{plugin}/{output.name}")
        else:
            emit_archive_result_record(
                "noresults", "No tracks identified" if files else "No eligible audio"
            )
    except Exception as error:
        print(error, file=sys.stderr)
        emit_archive_result_record("failed", str(error))
        raise SystemExit(1) from error

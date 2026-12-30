"""Inspect local media streams for consumers with different duration limits.

Keep this module offline. A caller asking for metadata has not opted into
another plugin's SDK, network requests, output format or recognition policy.
"""

import hashlib
import json
import mimetypes
import os
import subprocess
from urllib.parse import unquote, urlsplit

from abx_plugins.plugins.base.download_cache import shared_file_metadata

# Captured playlists can name other files or remote streams. Only decode
# self-contained media, even when a server gave a playlist an audio suffix.
INPUT = [
    "-v",
    "error",
    "-protocol_whitelist",
    "file",
    "-format_whitelist",
    "aac,ac3,aiff,amr,ape,asf,avi,caf,dts,eac3,flac,flv,matroska,webm,mov,mp4,m4a,3gp,3g2,mj2,mp3,mpeg,mpegts,ogg,opus,wav,wv",  # codespell:ignore caf
]


def media_metadata(root):
    """Index local JSON-LD by media path. Never fetch a context or content URL."""
    records: dict = {}
    for source in sorted(root.glob("*/*.jsonld")):
        if source.name not in {
            "AudioObject.jsonld",
            "MusicRecording.jsonld",
            "VideoObject.jsonld",
            "graph.jsonld",
        }:
            continue
        try:
            if (
                source.is_symlink()
                or source.parent.is_symlink()
                or not source.is_file()
                or source.stat().st_size > 16 * 1024 * 1024
            ):
                continue
            nodes = json.loads(source.read_bytes())
        except (OSError, ValueError, RecursionError):
            continue
        if isinstance(nodes, dict):
            nodes = nodes.get("@graph", [nodes])
        if not isinstance(nodes, list):
            continue
        for node in nodes:
            if not isinstance(node, dict) or node.get("@type") not in (
                "AudioObject",
                "MusicRecording",
                "VideoObject",
            ):
                continue
            url = node.get("contentUrl")
            if not isinstance(url, str) or not url:
                continue
            try:
                parsed = urlsplit(url)
                name = unquote(parsed.path, errors="strict")
                if (
                    parsed.scheme
                    or parsed.netloc
                    or parsed.query
                    or not name
                    or name.startswith("/")
                    or "\0" in name
                ):
                    continue
                # A recognition result may reference a sibling's file. Resolve
                # relative to the document, never outside this snapshot.
                path = (source.parent / name).resolve(strict=True)
                if not path.is_relative_to(root) or not path.is_file():
                    continue
                if any(part.startswith(".") for part in path.relative_to(root).parts):
                    continue
            except (OSError, ValueError, RuntimeError):
                continue
            records.setdefault(path, []).append(node)
    return records


def media_files(root, preferred=()):
    seen = set()
    # A downloader may save an identical copy elsewhere. Visit the copy with
    # metadata first so inode and packet deduplication preserve its credits.
    for path in preferred:
        info = path.stat()
        if (info.st_dev, info.st_ino) in seen:
            continue
        seen.add((info.st_dev, info.st_ino))
        yield path, info
    for directory, dirs, names in root.walk():
        dirs[:] = sorted(d for d in dirs if not d.startswith("."))
        for name in sorted(names):
            path = directory / name
            mime = mimetypes.guess_type(name)[0] or ""
            if not mime.startswith(
                ("audio/", "video/"),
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
            "-show_entries",
            "stream=index,duration,codec_type:stream_disposition=attached_pic:format=duration:stream_tags=artist,title,isrc,album:format_tags=artist,title,isrc,album",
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
    # Cover images are stored as video streams in some audio containers.
    video = any(
        stream.get("codec_type") == "video"
        and not stream.get("disposition", {}).get("attached_pic")
        for stream in data.get("streams", [])
    )
    for stream in data.get("streams", []):
        if stream.get("codec_type") != "audio":
            continue
        duration = float(stream.get("duration") or container.get("duration") or 0)
        if low < duration < high:
            tags = {
                k.lower(): v
                for obj in (container, stream)
                for k, v in obj.get("tags", {}).items()
            }
            streams.append(
                {
                    "stream": stream["index"],
                    "duration": duration,
                    "tags": tags,
                    "video": video,
                },
            )
    return streams


def packet_digest(path, ffprobe, stream):
    # Remuxing changes container bytes and offsets. Compare the ordered
    # audio packet hashes without decoding or buffering the recording.
    command = [
        ffprobe,
        *INPUT,
        "-select_streams",
        str(stream),
        "-show_entries",
        "packet=data_hash",
        "-show_data_hash",
        "sha256",
        "-of",
        "compact=p=0:nk=1",
        str(path),
    ]
    with subprocess.Popen(command, stdout=subprocess.PIPE) as process:
        assert process.stdout
        digest = hashlib.sha256()
        while chunk := process.stdout.read(256 * 1024):
            digest.update(chunk)
        if process.wait() or digest.digest() == hashlib.sha256().digest():
            raise ValueError(f"Could not read audio packets from {path.name}")
        return digest.digest()


def audio_streams(root, ffprobe, low, high, *, metadata=None):
    seen = set()
    candidates = {}
    for path, info in media_files(root, metadata or ()):
        streams = probe(path, ffprobe, low, high)
        if not streams:
            continue
        # Multiple streams can share a large container. Hash its bytes once
        # so consumers can distinguish duplicates from changed files.
        with path.open("rb") as media:
            digest = hashlib.file_digest(media, "sha256").hexdigest()
        for stream in streams:
            identity = digest, stream["stream"]
            if identity in seen:
                continue
            seen.add(identity)
            # Matching duration and tags only select candidates. Different
            # recordings can share both, so never discard one on tags alone.
            # Defer the extra read until a second distinct container appears.
            key = (
                stream["stream"],
                stream["duration"],
                stream["video"],
                tuple(sorted(stream["tags"].items())),
            )
            first, packets = candidates.setdefault(key, (path, set()))
            if first != path:
                if not packets:
                    packets.add(packet_digest(first, ffprobe, stream["stream"]))
                fingerprint = packet_digest(path, ffprobe, stream["stream"])
                if fingerprint in packets:
                    continue
                packets.add(fingerprint)
            yield (
                path,
                {
                    **stream,
                    "path": path.relative_to(root).as_posix(),
                    "size": info.st_size,
                    "sha256": digest,
                },
            )

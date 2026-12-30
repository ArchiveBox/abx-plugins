"""Shazam fingerprint generation and recognition for a complete recording."""

import asyncio
import io
import re
import subprocess
import sys
import wave
from collections import deque
from contextlib import closing
from importlib import import_module
from urllib.parse import quote, urlsplit

from abx_plugins.plugins.base.audio import INPUT, audio_streams, media_metadata
from abx_plugins.plugins.base.public_api import PublicAPI

RATE = 16000
BYTES_PER_SECOND = 2 * RATE
MAX_REQUESTS = 30


def windows(path, ffmpeg, stream, *, start=0):
    # Shazam fingerprints 12 seconds. Keep six seconds of overlap so a track
    # change near a boundary still gets a clean window. Include the last tail.
    command = [
        ffmpeg,
        "-nostdin",
        *INPUT,
        "-ss",
        str(start),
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


def possible_single(item):
    # A short video or medley may contain several songs.
    if item["video"] or item["duration"] > 600:
        return False
    return not re.search(
        r"(?i)\b(mix|medley|mashup|concert|set|compilation|megamix)\b",
        item["tags"].get("title", "") + " " + item["path"].replace("_", " "),
    )


def single_song(item, track):
    # Only stop early when the fingerprint agrees with the file or catalog.
    tags = item["tags"]
    if not possible_single(item):
        return False
    if tags.get("isrc") and tags["isrc"] == track.get("isrc"):
        return True
    if tags.get("title"):
        # A live rendition can be much longer than its catalog version.
        # Prefer the embedded title over a coincidental duration match.
        return tags["title"].strip().casefold() == track["title"].strip().casefold()
    # Without conflicting credits, a single match on a short audio file is
    # enough. Shazam does not always supply an Apple ID or a track duration.
    return not tags.get("isrc") or not track.get("isrc")


def catalog_metadata(track, match, api):
    # One lookup per recognized recording gives us the full duration and
    # album. Never use an arbitrary URL from the downloaded media tags.
    apple_id = str(track.get("apple_id"))
    artwork = (match.get("images") or {}).get("coverart")
    if apple_id.isdecimal():
        result = api.fetch(
            f"https://itunes.apple.com/lookup?id={apple_id}&entity=song",
            optional=True,
        )
        for song in (result or {}).get("results", []):
            if str(song.get("trackId")) == apple_id:
                track["album"] = song.get("collectionName")
                track["apple_url"] = song.get("trackViewUrl")
                track["duration"] = (song.get("trackTimeMillis") or 0) / 1000
                artwork = song.get("artworkUrl100") or artwork
                break
    if (
        artwork
        and artwork.startswith("https://")
        and (urlsplit(artwork).hostname or "").endswith(".mzstatic.com")
    ):
        track["cover"] = api.image(
            artwork,
            f"cover-{track['key']}" if str(track["key"]).isdecimal() else "cover",
        )


def recognition_windows(path, ffmpeg, item, matches, requests):
    # Try the center before the introduction, then both quarter points.
    # A miss provides no direction, so visit halves breadth first. A likely
    # single needs at most these three probes, even if none of them match.
    duration = item["duration"]
    single = possible_single(item)
    pending = deque([(0.0, duration)])
    while pending and requests:
        left, right = pending.popleft()
        span = right - left
        # Matching neighbors usually cover one song. Still subdivide long
        # gaps so a reprise doesn't hide the rest of a concert in between.
        if span <= 90 and matches.get(left) and matches[left] == matches.get(right):
            continue
        middle = (left + right) / 2
        start = max(0, middle - 6)
        # Close the decoder before waiting for the network. Holding a pipe
        # open during each lookup would leave ffmpeg blocked on its output.
        with closing(windows(path, ffmpeg, item["stream"], start=start)) as audio:
            window = next(audio)
        # Only decoded windows consume an attempt. Reserve it before handing
        # it to the client so misses, timeouts and errors count equally.
        yield requests.popleft(), middle, window
        if span >= 24 and (not single or span == duration):
            pending.extend(((left, middle), (middle, right)))


async def recognize(client, path, ffmpeg, item, api, requests):
    RateLimited = import_module("shazamio.exceptions").RateLimited

    tracks = {}
    matches = {}
    for number, middle, window in recognition_windows(
        path,
        ffmpeg,
        item,
        matches,
        requests,
    ):
        start, end, wav = window
        # Space requests even on fast networks. ShazamIO normally retries
        # throttled requests twenty times, which can stall an entire capture.
        if number > 1:
            await asyncio.sleep(2)
        # Log the submitted time range without exposing the file name,
        # fingerprint or the service's request URL.
        print(
            f"Shazam fingerprint {number}/{MAX_REQUESTS}: {start:.1f}–{end:.1f}s of {item['duration']:.1f}s",
            file=sys.stderr,
        )
        try:
            async with asyncio.timeout(8):
                result = await client.recognize(wav)
        except Exception as error:
            # A missing window must not erase matches or truncate the rest of a mix.
            item.setdefault("errors", []).append(
                {"start": start, "end": end, "error": type(error).__name__},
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
        matches[middle] = match["key"]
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
        if not track["windows"]:
            await asyncio.to_thread(catalog_metadata, track, match, api)
        # Keep non-contiguous appearances, including reprises in live sets.
        track["windows"].append({"start": start, "end": end})
        if single_song(item, track):
            # An ambiguous opening can match unrelated recordings. Once
            # corroborated, show only the confirmed song for this file.
            return [track]
    # Conflicting fingerprints are not credits for the tagged song.
    # Never publish them to other consumers, even after a complete scan.
    if possible_single(item):
        return []
    for track in tracks.values():
        track["windows"].sort(key=lambda window: window["start"])
    return sorted(tracks.values(), key=lambda track: track["windows"][0]["start"])


def recordings(files):
    # Use document-relative media fragments so two languages in the same
    # container don't inherit each other's matches. The hash guards retries
    # that replace a recording without changing the downloader's filename.
    for item in files:
        for track in item["tracks"]:
            node = {
                "@context": "https://schema.org",
                "@type": "MusicRecording",
                "contentUrl": f"../{quote(item['path'])}#track={item['stream']}",
                "sha256": item["sha256"],
                "name": track["title"],
                "byArtist": track["artist"],
            }
            for key, field in (
                ("album", "inAlbum"),
                ("isrc", "isrcCode"),
                ("url", "url"),
            ):
                if track.get(key):
                    node[field] = track[key]
            if track.get("apple_id"):
                node["identifier"] = {
                    "@type": "PropertyValue",
                    "propertyID": "Apple Music",
                    "value": str(track["apple_id"]),
                }
            if track.get("duration"):
                node["duration"] = f"PT{track['duration']}S"
            yield node


async def scan(root, ffmpeg, ffprobe, timeout):
    # Only the enabled Shazam hook may load this SDK and submit fingerprints.
    # Sharing this code via base would bypass the user's provider choice.
    ExponentialRetry = import_module("aiohttp_retry").ExponentialRetry
    Shazam = import_module("shazamio").Shazam
    HTTPClient = import_module("shazamio.client").HTTPClient

    api = PublicAPI(root / "shazam", timeout)
    metadata = media_metadata(root)
    files = []
    # One hook invocation covers the whole snapshot. A new file or another
    # audio stream must not restart the request count or the pacing delay.
    requests = deque(range(1, MAX_REQUESTS + 1))
    async with HTTPClient(retry_options=ExponentialRetry(attempts=1)) as http:
        client = Shazam(http_client=http)
        for path, item in audio_streams(root, ffprobe, 5, 10800, metadata=metadata):
            # When there is one description of the whole file it can confirm
            # an early match. Individual songs in a set cannot do that.
            nodes = metadata.get(path, [])
            if (
                len(nodes) == 1
                and nodes[0]["@type"] == "MusicRecording"
                and "#" not in nodes[0]["contentUrl"]
            ):
                for key, field in (
                    ("artist", "byArtist"),
                    ("title", "name"),
                    ("album", "inAlbum"),
                    ("isrc", "isrcCode"),
                ):
                    value = nodes[0].get(field)
                    if isinstance(value, str) and value.strip():
                        item["tags"].setdefault(key, value.strip())
            try:
                item["tracks"] = await recognize(
                    client,
                    path,
                    ffmpeg,
                    item,
                    api,
                    requests,
                )
            except Exception as error:
                # One corrupt download must not discard other files' matches.
                item.update(error=f"{type(error).__name__}: {error}", tracks=[])
            files.append(item)
            # Stop before probing and hashing the next file. Reaching our
            # local cap is normal completion, distinct from a provider 429.
            if not requests or item.get("rate_limited"):
                break
    return files

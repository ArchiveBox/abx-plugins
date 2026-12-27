"""Match recording metadata and collect credited sample sources."""

import asyncio
import re
import time
from http.client import HTTPException
from importlib import import_module
from urllib.error import HTTPError
from urllib.parse import quote, urlencode, urljoin, urlsplit
from pathlib import Path
from abx_plugins.plugins.base.public_api import PublicAPI

WHO = "https://www.whosampled.com"
MB = "https://musicbrainz.org"
APPLE = "https://itunes.apple.com"
TRANSFER = "https://api.tunemymusic.com/v2/api/share-music"


def normalized(value):
    return "".join(c for c in value.casefold() if c.isalnum())


def same_track(track, artist, title):
    # Catalogs sometimes omit a quoted nickname preceding the credited artist.
    artist_names = (track["artist"], re.sub(r'^"[^"]+"\s+', "", track["artist"]))
    return normalized(track["title"]) == normalized(title) and any(
        normalized(name) == normalized(artist) for name in artist_names
    )


def apple(track, api):
    # A Shazam Apple Music ID selects the recording directly. For files
    # identified only by tags, require an exact artist and title match.
    if track.get("apple_id"):
        url = "/lookup?" + urlencode({"id": track["apple_id"], "entity": "song"})
    else:
        url = "/search?" + urlencode(
            {
                "term": f"{track['artist']} {track['title']}",
                "entity": "song",
                "limit": 10,
            }
        )
    for song in api.fetch(APPLE + url)["results"]:
        if song.get("kind") != "song":
            continue
        if str(song["trackId"]) == str(track.get("apple_id")) or same_track(
            track, song["artistName"], song["trackName"]
        ):
            return {
                k: song[k]
                for k in ("trackId", "trackViewUrl", "artistName", "trackName")
            }
    return None


def musicbrainz(track, api):
    # An ISRC can refer to unrelated database entries. Verify the title
    # before using only forward relationships (the source of the sample).
    if track.get("isrc"):
        code = quote(track["isrc"], safe="")
        data = api.fetch(
            f"{MB}/ws/2/isrc/{code}?fmt=json&inc=recording-rels+artist-credits"
        )
        return sample_sources(track, data["recordings"])

    # A file with tags can lack an ISRC. Use a verified catalog match to
    # disambiguate the recording before requesting its relationships.
    artist = track["artist"].replace('"', " ")
    title = track["title"].replace('"', " ")
    query = urlencode(
        {
            "query": f'artist:"{artist}" AND recording:"{title}"',
            "fmt": "json",
            "limit": 10,
        }
    )
    for recording in api.fetch(f"{MB}/ws/2/recording?{query}")["recordings"]:
        if not same_track(
            track, recording["artist-credit"][0]["name"], recording["title"]
        ):
            continue
        time.sleep(1)
        recording_id = quote(recording["id"], safe="")
        data = api.fetch(
            f"{MB}/ws/2/recording/{recording_id}?fmt=json&inc=recording-rels+artist-credits"
        )
        return sample_sources(track, [data])
    return None


def sample_sources(track, recordings):
    samples = {}
    matched = False
    for recording in recordings:
        if not same_track(
            track, recording["artist-credit"][0]["name"], recording["title"]
        ):
            continue
        matched = True
        for relation in recording["relations"]:
            if (
                relation["type"] != "samples material"
                or relation["direction"] != "forward"
            ):
                continue
            source = relation["recording"]
            samples[source["id"]] = {
                "title": source["title"],
                "artist": "".join(
                    c["name"] + c.get("joinphrase", "") for c in source["artist-credit"]
                ),
                "url": f"{MB}/recording/{source['id']}",
            }
    return list(samples.values()) if matched else None


def whosampled(track, api):
    BeautifulSoup = import_module("bs4").BeautifulSoup

    def slug(value):
        return quote(re.sub(r"[\s-]+", "-", re.sub(r"[^\w\s-]", "", value.strip())))

    url = f"{WHO}/{slug(track['artist'])}/{slug(track['title'])}/"
    page = BeautifulSoup(api.fetch(url, accept="text/html"), "html.parser")
    heading = page.select_one("h1")
    if not heading or not all(
        normalized(track[k]) in normalized(heading.get_text())
        for k in ("title", "artist")
    ):
        raise ValueError("Unrecognized WhoSampled track page")
    section = next(
        (
            h
            for h in page.select("h2, h3")
            if re.search(r"contains samples? of", h.get_text(" ", strip=True), re.I)
        ),
        None,
    )
    if not section:
        return []
    expected = re.search(r"(\d+)\s*song", section.get_text(), re.I)
    count = int(expected[1]) if expected else 0
    # The track page previews only the first few connections. Follow the
    # dedicated samples listing without including covers or reverse credits.
    listing = url + "samples/"
    table = section.find_next("table")
    samples = {}
    visited = set()
    while table:
        for row in table.select("tr"):
            cells = row.find_all("td")
            if len(cells) < 3 or not (link := cells[1].find("a", href=True)):
                continue
            href = urljoin(WHO, link["href"])
            if urlsplit(href).netloc != "www.whosampled.com":
                continue
            samples[href] = {
                "title": link.get_text(strip=True),
                "artist": cells[2].get_text(" ", strip=True),
                "url": href,
            }
        if len(samples) >= count:
            break
        if visited:
            more = page.select_one('a[rel="next"], .pagination a.next')
            if not more:
                break
            listing = urljoin(listing, more["href"])
        if listing in visited or not listing.startswith(url + "samples/"):
            break
        visited.add(listing)
        time.sleep(1)
        page = BeautifulSoup(api.fetch(listing, accept="text/html"), "html.parser")
        table = page.select_one("table.tdata")
    if len(samples) < count or not samples:
        raise ValueError(f"Incomplete WhoSampled listing ({len(samples)} of {count})")
    return list(samples.values())


def transfer(tracks, key):
    aiohttp = import_module("aiohttp")

    # Never forward credentials through a redirect or include them in URLs.
    async def create():
        async with aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=15)
        ) as client:
            async with client.post(
                TRANSFER,
                headers={"Authorization": f"Bearer {key}"},
                json={"playlists": [{"playlist_name": "ArchiveBox", "tracks": tracks}]},
                allow_redirects=False,
            ) as response:
                response.raise_for_status()
                result = await response.json()
                return result["data"]["shareLink"]

    return asyncio.run(create())


def enrich(files, config):
    api = PublicAPI(
        Path(config.SNAP_DIR or ".") / "whosampled", config.WHOSAMPLED_TIMEOUT
    )
    matched = {}
    songs = {}
    last = {}
    unavailable = {}
    for item in files:
        tags = item["tags"]
        if not item["tracks"] and tags.get("artist") and tags.get("title"):
            item["tracks"].append(
                {
                    "artist": tags["artist"],
                    "title": tags["title"],
                    "source": "tags",
                    "isrc": tags.get("isrc"),
                }
            )
        for track in item["tracks"]:
            key = (track["artist"], track["title"], track.get("isrc"))
            if key not in matched:
                credits = {}
                for provider, delay in ((apple, 3), (whosampled, 1), (musicbrainz, 1)):
                    if provider in unavailable:
                        credits[provider.__name__] = unavailable[provider]
                        continue
                    # Pace a multi-track recording independently for each catalog.
                    time.sleep(max(0, last.get(provider, 0) + delay - time.monotonic()))
                    last[provider] = time.monotonic()
                    try:
                        candidate = track
                        if (
                            provider is not apple
                            and (song := credits.get("apple"))
                            and song.get("trackId")
                        ):
                            candidate = {
                                **track,
                                "artist": song["artistName"],
                                "title": song["trackName"],
                            }
                        credits[provider.__name__] = provider(candidate, api)
                    except HTTPError as error:
                        credits[provider.__name__] = {"error": f"HTTP {error.code}"}
                        if error.code in (403, 429, 503):
                            unavailable[provider] = credits[provider.__name__]
                    except (
                        OSError,
                        ValueError,
                        KeyError,
                        TypeError,
                        IndexError,
                        HTTPException,
                        EOFError,
                    ) as error:
                        credits[provider.__name__] = {"error": str(error)}
                matched[key] = credits
            track.update(matched[key])
            if (
                track.get("source") == "tags"
                and not (track.get("apple") or {}).get("trackId")
                and not any(
                    isinstance(track.get(p), list)
                    for p in ("musicbrainz", "whosampled")
                )
            ):
                # Embedded tags are candidates, never proof of identification.
                item["lookup"] = matched[key]
                item["tracks"] = []
                continue
            sources = {}
            for provider in ("whosampled", "musicbrainz"):
                if isinstance(track.get(provider), list):
                    for source in track.pop(provider):
                        identity = (
                            normalized(source["artist"]),
                            normalized(source["title"]),
                        )
                        sources.setdefault(
                            identity,
                            {"artist": source["artist"], "title": source["title"]},
                        )[provider] = source["url"]
                    track[provider] = {"status": "succeeded"}
            if any(
                track.get(p, {}).get("status") == "succeeded"
                for p in ("whosampled", "musicbrainz")
                if track.get(p)
            ):
                track["samples"] = list(sources.values())
            for song in [track, *sources.values()]:
                entry = {"artist": song["artist"], "name": song["title"]}
                if song.get("isrc"):
                    entry["isrc"] = song["isrc"]
                songs.setdefault(
                    (normalized(song["artist"]), normalized(song["title"])), entry
                )
    if songs and config.TUNEMYMUSIC_API_KEY:
        try:
            return {
                "tunemymusic": transfer(
                    list(songs.values()), config.TUNEMYMUSIC_API_KEY
                )
            }
        except Exception as error:
            return {"tunemymusic": {"error": type(error).__name__}}
    return {}

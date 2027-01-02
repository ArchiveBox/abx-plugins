"""Per-collection identity and independent, per-peer sharing decisions."""

import random
import re
import time
from itertools import chain
from importlib.metadata import PackageNotFoundError, version
from typing import Any
from urllib.parse import unquote, urlsplit

from django.apps import apps
from django.conf import settings
from django.core.cache import caches
from django.urls import reverse

from .bookmarks import TITLES

try:
    VERSION = "v" + version("archivebox")
except PackageNotFoundError:
    VERSION = ""
LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
HEX = re.compile("[0-9a-f]{32}")


def hostname(name):
    if isinstance(name, str) and len(name) <= 253:
        name = name.lower()
        if not name or all(LABEL.fullmatch(part) for part in name.split(".")):
            return name
    raise ValueError("Enter a valid hostname.")


def identity() -> dict[str, Any]:
    # Every node behind the same API origin must answer with the key
    # published by the advertising node. The toggles still belong to each machine.
    machine = apps.get_model("machine.Machine").current_readonly(
        fields=["id", "config"],
    )
    key, config = settings.ARCHIVEBOX_COLLECTION_ID, machine.config or {}
    rng = random.Random(key)
    adjective = rng.choice(
        "quiet bright silver amber soft blue coral snowy small calm green sunny swift misty rosy hazel".split(),
    )
    noun = rng.choice(
        "heron willow otter cedar fern wren hazel maple fox hawk river birch dune lark oak finch".split(),
    )
    return dict(
        id=config.get("PEERS_NAME") or f"{adjective}-{noun}",
        key=key,
        advertise=[config.get(key, d) for key, d in zip(METHODS, (True, False, True))],
    )


METHODS = ("PEERS_LAN", "PEERS_INTERNET", "PEERS_TAILNET")


def state():
    cache = caches["progress"]
    peers, available = cache.get("peers:browse", ({}, None))
    data = cache.get("peers:discovery", {"addresses": []})
    return dict(data, **identity(), discovered=peers, directoryAvailable=available)


def profile(data):
    return dict(id=data["id"], key=data["key"], version=VERSION)


def offer(scope, query, name, count) -> dict[str, Any]:
    if scope not in ("none", "public", "specific", "all"):
        raise ValueError("Choose a sharing option.")
    if scope == "specific" and (
        not isinstance(query, str) or not query.strip() or len(query) > 4096
    ):
        raise ValueError("Enter a snapshot search.")
    if type(count) is not int or not 0 <= count < 2**53:
        raise ValueError("Invalid count.")
    return dict(
        share=scope,
        query=query.strip() if scope == "specific" else "",
        shownAs=hostname(name),
        count=count if scope != "none" else 0,
    )


def removable(peer, defaults):
    from . import bittorrent

    # Disabling a built-in source returns it to Available. Only user-added
    # connections have credentials or settings that can be removed.
    return (
        peer.adapter in ("kiwix", "browsertrix", *TITLES)
        and peer.pk.hex not in defaults
    ) or bittorrent.custom(peer)


def peer_type(peer, trackers):
    """Use the same short label in the Library and the Peers list."""
    from . import kiwix

    if tracker := trackers.get(peer.adapter):
        return tracker.title
    if peer.adapter == "kiwix" and peer.addresses[0] == kiwix.IIAB:
        return "Internet-in-a-Box"
    return {
        "archivebox": "ArchiveBox",
        "bittorrent": "BitTorrent",
        "browsertrix": "Browsertrix",
        "kiwix": "Kiwix",
        **TITLES,
    }.get(peer.adapter, "Web archive")


def listing(data, trackers, defaults, *, editable):
    from . import adapters, bittorrent, kiwix
    from .archivebox import message
    from .discovery import reachable
    from .publish import capability, public_only
    from .models import Peer

    cache = caches["progress"]
    rows = data["discovered"].copy()
    saved = Peer.objects.filter(adapter__in=[*adapters(), *trackers]).select_related(
        "folder",
    )
    # Saved decisions override the available entries with the same ID.
    for peer in chain(defaults.values(), saved):
        key = peer.pk.hex
        if peer.adapter != "archivebox":
            title = peer_type(peer, trackers)
            if peer.adapter == "bittorrent":
                title += " / BitTorrent v2"
            elif peer.adapter == "kiwix":
                title += " · " + (
                    "Wikipedia"
                    if peer.addresses[0] == kiwix.IIAB
                    else peer.addresses[0].partition("/content/")[0]
                )
            elif peer.adapter == "browsertrix":
                title += " · " + urlsplit(peer.addresses[0]).netloc
            # Describe what can be queried without exposing catalog URLs or keys.
            access = {
                "archiveorg": "Catalog search",
                "arquivo": "Full-text and URL search",
                "archivetoday": "URL lookup",
                "ghostarchive": "Archive search",
                "kiwix": "Full-text search",
                "browsertrix": "Page and URL search",
                **dict.fromkeys(TITLES, "Bookmark search"),
            }.get(peer.adapter, "Info hash lookup")
            if peer.adapter in trackers or (
                peer.adapter == "bittorrent"
                and (peer.catalog_url or peer.addresses[0] == bittorrent.TRACKER)
            ):
                access = "Catalog search and info hash lookup"
            rows[key] = dict(
                key=key,
                id=peer.name,
                state=peer.status,
                adapter=peer.adapter,
                removable=removable(peer, defaults),
                title=title,
                access=access,
                # Only expose the publisher's public link. User-configured
                # feed URLs can contain private indexer paths.
                catalog=trackers[peer.adapter].catalog_url
                if peer.adapter in trackers
                else "",
            )
            if peer.status == "connected" and peer.adapter in (
                *TITLES,
                "browsertrix",
                "kiwix",
                "bittorrent",
                *trackers,
            ):
                target = capability(peer, trackers)
                rows[key].update(publish=target, publicOnly=public_only(peer.adapter))
                # Only administrators editing a connection need the exact
                # endpoint. The encrypted credential never leaves the server.
                if editable:
                    row = rows[key]
                    url = peer.addresses[0]
                    row.update(
                        url=url,
                        host=urlsplit(url).netloc,
                        hasToken=bool(peer.api_key),
                        revision=peer.modified_at.isoformat(),
                    )
                    if peer.adapter == "bittorrent":
                        row["feed"] = peer.catalog_url
                    elif peer.adapter in trackers:
                        row["trackers"] = trackers[peer.adapter].urls
                    elif peer.adapter == "kiwix":
                        base, _, book = url.partition("/content/")
                        row.update(url=base, collection=unquote(book))
                    elif peer.adapter == "browsertrix":
                        row.update(
                            url=url.partition("/collections/")[0],
                            collection=url.rsplit("/", 1)[-1],
                            importWacz=peer.import_wacz,
                            syncTags=peer.sync_tags,
                        )
                    elif peer.adapter in TITLES and "/public/" not in url:
                        base, _, number = url.partition("/collections/")
                        row.update(
                            url=base,
                            collection=number,
                            importBookmarks=peer.import_after is not None,
                            syncTags=peer.sync_tags,
                        )
                if editable and target and peer.folder_id:
                    rows[key].update(message(data, peer, editable=editable)["offer"])
                    rows[key]["includeFiles"] = peer.include_files
                    result = cache.get("publish:" + key)
                    if result and result.get("digest"):
                        result["magnet"] = reverse(
                            "peers-torrent",
                            args=(peer.pk, result["digest"]),
                        )
                    rows[key]["delivery"] = result
            continue
        source = rows.get(key, {}).get("source", 2)
        row = dict(
            key=key,
            id=peer.name,
            state=peer.status,
            source=source,
            version=peer.version,
            remote=cache.get("offer:" + key),
        )
        if peer.status != "incoming":
            row.update(message(data, peer, editable=editable)["offer"])
        if peer.status == "connected":
            # Only an explicit measurement can establish that every route failed.
            times = cache.get("latency:" + key)
            row.update(urls=peer.addresses, timings=times)
            if times is not None:
                row["online"] = bool(times)
            elif key in rows or (
                peer.last_seen and time.time() - peer.last_seen.timestamp() < 35
            ):
                row["online"] = True
        rows[key] = row
    colors = ("teal", "violet", "ochre", "sky", "rose")
    for key, row in rows.items():
        row["color"] = colors[int(key[-2:], 16) % len(colors)]
    return dict(
        **profile(data),
        peers=list(rows.values()),
        advertise=data["advertise"],
        localhostUrl=reachable(data, data.get("localhostUrl")),
        advertiseUrls=[
            next((url for url in data.get("lanUrls", ()) if reachable(data, url)), ""),
            data.get("public", ""),
            reachable(data, data.get("tailnetUrl")),
        ],
        addresses=data["addresses"],
        error=data.get("error", ""),
        directoryAvailable=data["directoryAvailable"],
    )

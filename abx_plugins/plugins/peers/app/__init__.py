"""Yield results as each adapter finds them, including slow individual lookups."""

import logging
from urllib.parse import parse_qs, urlsplit
from concurrent.futures import ThreadPoolExecutor
from itertools import islice
from queue import Empty, SimpleQueue
from typing import Any


def icons(trackers):
    from django.templatetags.static import static

    # Opening Peers or the Library must not contact any remote service.
    # Ship favicons with each adapter and resolve them on this server.
    paths = {
        "archivebox": "favicon.ico",
        "archiveorg": "peers/archiveorg.ico",
        "arquivo": "peers/arquivo.ico",
        "archivetoday": "peers/archivetoday.ico",
        "ghostarchive": "peers/ghostarchive.ico",
        "bittorrent": "peers/bittorrent.ico",
        "kiwix": "peers/kiwix.png",
        "browsertrix": "peers/browsertrix.svg",
        "linkwarden": "peers/linkwarden.png",
        "karakeep": "peers/karakeep.png",
        "raindrop": "peers/raindrop.png",
        "instapaper": "peers/instapaper.png",
        **{name: tracker.icon for name, tracker in trackers.items()},
    }
    return {name: static(path) for name, path in paths.items()}


def adapters():
    from . import archivebox, archives, bittorrent, bookmarks, browsertrix, kiwix

    return {
        "archivebox": archivebox.search,
        "archiveorg": archives.internet_archive,
        "arquivo": archives.arquivo,
        "archivetoday": archives.archive_today,
        "ghostarchive": archives.ghostarchive,
        "kiwix": kiwix.search,
        "browsertrix": browsertrix.search,
        **dict.fromkeys(bookmarks.TITLES, bookmarks.search),
        "bittorrent": bittorrent.search,
    }


def connected(config):
    from . import bittorrent
    from .models import Peer

    return Peer.objects.filter(
        status="connected",
        adapter__in=[*adapters(), *bittorrent.tracker_plugins(config)],
    )


def search_suggestions(operator, prefix):
    from django.conf import settings

    return list(
        connected(settings.ARCHIVEBOX_HOST.request_config())
        .filter(name__icontains=prefix)
        .order_by("name")
        .values_list("name", flat=True)
        .distinct()[:12],
    )


def stream_external_snapshots(
    query,
    *,
    search_mode,
    user,
    config,
    stop_event,
    sources=(),
):
    from django.conf import settings
    from django.db import connections

    from . import bittorrent
    from .models import Peer
    from .state import peer_type, state

    if not config.get("PEERS_ENABLED", True) or not user.is_staff:
        return
    searches = adapters()
    trackers = bittorrent.tracker_plugins(config)
    searches.update(dict.fromkeys(trackers, bittorrent.search))
    # A magnet can carry private tracker passkeys. Only dispatch the digest,
    # and never send a magnet or hash to unrelated web archives.
    digest = bittorrent.info_hash(query)
    display_name = ""
    if digest:
        if query.strip('" ').lower().startswith("magnet:?"):
            display_name = parse_qs(urlsplit(query.strip('" ')).query).get("dn", [""])[
                0
            ][:240]
        query = digest
        searches = dict.fromkeys(["bittorrent", *trackers], bittorrent.search)
    elif "magnet:" in query.lower():
        return
    selected = Peer.objects.filter(status="connected", adapter__in=searches)
    if sources:
        selected = selected.filter(name__in=[name.lower() for name in sources])
    peers = list(selected)
    if not peers:
        return
    data = state()
    results = SimpleQueue()

    def run(peer):
        succeeded = False
        try:
            # Each provider yields the host's existing external row shape. A
            # slow title lookup must never delay another provider's first row.
            search = searches[peer.adapter]
            options: dict[str, Any] = dict(
                data=data,
                search_mode=search_mode,
                user=user,
                stop_event=stop_event,
            )
            if search is bittorrent.search:
                options["tracker"] = trackers.get(peer.adapter)
                options["display_name"] = display_name
                # The authenticated magnet redirect lives on the admin host.
                # On a split deployment the public site returns 404 for it.
                admin = settings.ARCHIVEBOX_HOST.route_urls(None)["admin"]
                options["origin"] = admin.removesuffix("/admin")
            # The configured adapter identifies the source even when the
            # collection name has no relationship to its server or software.
            source_type = peer_type(peer, trackers)
            items = search(peer, query, **options)
            for item in islice(items, 50):
                if stop_event.is_set():
                    break
                item["metadata"]["source_type"] = source_type
                results.put(dict(item, external_server=peer.name))
            succeeded = True
        except Exception as exc:
            # Provider exceptions can include a query or an authenticated URL.
            logging.getLogger(__name__).warning(
                "Peer %s: %s",
                peer.name,
                type(exc).__name__,
            )
        finally:
            results.put(succeeded)
            connections.close_all()

    pool = ThreadPoolExecutor(max_workers=8)
    try:
        jobs = [pool.submit(run, peer) for peer in peers]
        remaining = len(jobs)
        failed = False
        while remaining and not stop_event.is_set():
            try:
                item = results.get(timeout=0.2)
            except Empty:
                continue
            if isinstance(item, bool):
                remaining -= 1
                failed |= not item
            else:
                yield item
        # An empty search is conclusive only if every selected peer replied.
        # Never forward the exception itself, which may contain credentials.
        if failed and not stop_event.is_set():
            raise ConnectionError("Peer search incomplete.")
    finally:
        pool.shutdown(wait=False, cancel_futures=True)

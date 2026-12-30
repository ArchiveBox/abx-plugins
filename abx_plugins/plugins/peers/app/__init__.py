"""Yield results as each adapter finds them, including slow individual lookups."""

import logging
import re
from concurrent.futures import ThreadPoolExecutor
from itertools import islice
from queue import Empty, SimpleQueue
from typing import Any

external_search_operator = "peer"

# Match whole tokens only. Quoted search phrases and URL substrings are
# literal content. Pass the rest of the query through with its quotes intact.
TOKEN = re.compile(r'(?:[^\s"]|"(?:[^"\\]|\\.)*")+')


def peer_filter(query):
    names = set()
    terms = []
    for token in TOKEN.findall(query):
        if token.lower().startswith("peer:"):
            names.add(token.partition(":")[2].strip('"').lower())
        else:
            terms.append(token)
    return names, " ".join(terms) if names else query


def stream_external_snapshots(query, *, search_mode, user, config, stop_event):
    from django.db import connections

    from . import archivebox, archives, bittorrent
    from .models import Peer
    from .state import state

    if not config.get("PEERS_ENABLED", True) or not user.is_staff:
        return
    adapters = {
        "archivebox": archivebox.search,
        "archiveorg": archives.internet_archive,
        "arquivo": archives.arquivo,
        "archivetoday": archives.archive_today,
        "ghostarchive": archives.ghostarchive,
        "bittorrent": bittorrent.search,
    }
    names, query = peer_filter(query)
    # A magnet can carry private tracker passkeys. Only dispatch the digest,
    # and never send a magnet or hash to unrelated web archives.
    digest = bittorrent.info_hash(query)
    if digest:
        query = digest
        adapters = {"bittorrent": bittorrent.search}
    elif "magnet:" in query.lower():
        return
    selected = Peer.objects.filter(status="connected", adapter__in=adapters)
    if names:
        selected = selected.filter(name__in=names)
    peers = list(selected)
    if not peers:
        return
    data = state()
    results = SimpleQueue()

    def run(peer):
        try:
            # Each provider yields the host's existing external row shape. A
            # slow title lookup must never delay another provider's first row.
            search = adapters[peer.adapter]
            options: dict[str, Any] = dict(
                data=data,
                search_mode=search_mode,
                user=user,
                stop_event=stop_event,
            )
            if peer.adapter == "bittorrent":
                options["origin"] = (
                    str(config.get("BASE_URL") or "").split(",")[0].rstrip("/")
                )
            items = search(peer, query, **options)
            for item in islice(items, 50):
                if stop_event.is_set():
                    break
                results.put(dict(item, external_server=peer.name))
        except Exception as exc:
            # Provider exceptions can include a query or an authenticated URL.
            logging.getLogger(__name__).warning(
                "Peer %s: %s",
                peer.name,
                type(exc).__name__,
            )
        finally:
            results.put(None)
            connections.close_all()

    pool = ThreadPoolExecutor(max_workers=8)
    try:
        jobs = [pool.submit(run, peer) for peer in peers]
        remaining = len(jobs)
        while remaining and not stop_event.is_set():
            try:
                item = results.get(timeout=0.2)
            except Empty:
                continue
            if item is None:
                remaining -= 1
            else:
                yield item
    finally:
        pool.shutdown(wait=False, cancel_futures=True)

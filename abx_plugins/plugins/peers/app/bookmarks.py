"""Shared import and tag reconciliation for authenticated bookmark peers."""

import json
import socket
from datetime import datetime
from ipaddress import ip_address
from types import ModuleType
from typing import Any
from urllib.parse import urlsplit
from uuid import NAMESPACE_URL, uuid5

from django.apps import apps
from django.core.cache import caches
from django.db import transaction
from django.utils import timezone

from .archives import public_result
from .transport import fetch, private_host

TITLES = {
    "linkwarden": "Linkwarden",
    "karakeep": "Karakeep",
    "raindrop": "Raindrop.io",
    "instapaper": "Instapaper",
}


def request(base, path, token, data, **options):
    from .archivebox import credential_url

    local = data.get("local", False)
    if token:
        # A bearer token can cover an entire account. Only a
        # local-mode instance can exchange it on plain HTTP over loopback.
        credential_url(base, {"local": local})
    host = urlsplit(base).hostname
    return fetch(
        base + "/api/v1/" + path,
        token=token,
        public=not (private_host(host) or (local and host == "localhost")),
        loopback=local,
        **options,
    )


def providers() -> dict[str, ModuleType]:
    from . import instapaper, karakeep, linkwarden, raindrop

    return dict(
        linkwarden=linkwarden,
        karakeep=karakeep,
        raindrop=raindrop,
        instapaper=instapaper,
    )


def address(adapter, url):
    from .archivebox import origin

    base = origin(url)
    # Hosted APIs have a fixed destination. Never forward their bearer
    # tokens to an address supplied by the browser.
    if adapter != "karakeep" and base != providers()[adapter].ORIGIN:
        raise ValueError("Choose the service's own server.")
    return base


def connection(adapter, args, data):
    from .models import Peer

    if adapter == "linkwarden":
        return providers()[adapter].connection(args, data)
    url = address(adapter, args["url"].strip())
    token = args.get("token", "").strip()
    if not token:
        raise ValueError("Enter an access token.")
    peer = Peer(
        pk=uuid5(NAMESPACE_URL, adapter + ":" + url),
        adapter=adapter,
        name=urlsplit(url).hostname,
        addresses=[url],
        api_key=token,
        status="connected",
        version="",
    )
    latest_id(peer, data)
    return peer


def search(peer, query, *, data, user, stop_event, **options):
    provider = providers()[peer.adapter]
    # Public Linkwarden collections provide previews without authentication.
    # Every other bookmark source exposes private account data.
    if peer.adapter == "linkwarden":
        yield from provider.search(
            peer,
            query,
            data=data,
            user=user,
            stop_event=stop_event,
        )
        return
    query = query.strip().removeprefix("url:")
    if not query or not user.is_superuser or stop_event.is_set():
        return
    for item, link in provider.matches(peer, query, data, stop_event):
        if stop_event.is_set():
            return
        url = item["url"]
        if not isinstance(url, str) or not url.startswith(("https://", "http://")):
            continue
        result = public_result(
            url,
            item["name"],
            link,
            date=item["createdAt"],
            tags=[tag["name"] for tag in item["tags"]],
        )
        result["permissions"] = "private"
        yield result


def position(peer, item) -> int:
    # Linkwarden IDs increase on insert. Karakeep uses opaque IDs and
    # Raindrop can import backdated bookmarks, so follow their date sort.
    if peer.adapter == "linkwarden":
        return item["id"]
    return int(datetime.fromisoformat(item["createdAt"]).timestamp() * 1000000)


def latest_id(peer, data):
    provider = providers()[peer.adapter]
    if peer.adapter == "instapaper":
        return provider.latest_id(peer, data)
    items, following = provider.bookmarks(peer, data)
    if peer.adapter == "linkwarden":
        return items[0]["id"] if items else 0
    # Record every ID on the boundary to handle multiple saves in one
    # timestamp without adopting previously unlinked account history.
    stamp = position(peer, items[0]) if items else 0
    seen = set()
    while items:
        seen.update(item["id"] for item in items if position(peer, item) == stamp)
        if not following or position(peer, items[-1]) != stamp:
            break
        items, following = provider.bookmarks(peer, data, following)
    return [stamp, sorted(seen)]


def import_url(url):
    # An account may contain shared collections. A contributor cannot
    # submit local services, credentials, or a second crawl input line.
    if (
        not isinstance(url, str)
        or not url
        or len(url) > 8192
        or "\\" in url
        or any(c.isspace() or ord(c) < 32 for c in url)
    ):
        return False
    try:
        parts = urlsplit(url)
        if (
            parts.scheme not in ("http", "https")
            or not parts.hostname
            or parts.username is not None
        ):
            return False
        addresses = socket.getaddrinfo(
            parts.hostname,
            parts.port,
            type=socket.SOCK_STREAM,
        )
        for _, _, _, _, addr in addresses:
            ip = ip_address(addr[0])
            ip = getattr(ip, "ipv4_mapped", None) or ip
            if not ip.is_global or ip.is_multicast or ip.is_reserved:
                return False
        return bool(addresses)
    except socket.gaierror as error:
        if error.errno == socket.EAI_AGAIN:
            raise
        return False
    except (ValueError, OverflowError):
        return False


def tag_names(item):
    crawl = apps.get_model("crawls.Crawl")
    # A missing tag list is not a request to remove every tag.
    tags = item["tags"]
    if not isinstance(tags, list) or any(
        not isinstance(tag["name"], str) for tag in tags
    ):
        raise ValueError("Invalid bookmark tags.")
    return {name[:100] for name in crawl.parse_tag_names([tag["name"] for tag in tags])}


def import_bookmarks(peer, items, directory):
    from .models import Snapshot
    from .publish import incoming_write, metadata, record_digest, save_receipt

    # A URL match alone never grants write access to an existing snapshot.
    # Only record IDs returned for fresh inserts by the normal crawl importer.
    links = {item["url"]: item for item in items if isinstance(item.get("url"), str)}
    existing = set(Snapshot.objects.filter(url__in=links).values_list("url", flat=True))
    records: list[dict[str, Any]] = [
        dict(
            url=url,
            title=item.get("name") or "",
            tags=sorted(tag_names(item)),
            bookmarked_at=item.get("createdAt"),
        )
        for url, item in links.items()
        if url not in existing and import_url(url)
    ]
    if not records:
        return
    crawl = apps.get_model("crawls.Crawl")
    # Commit the private seeds with their crawl so the runner cannot
    # discover them first without the bookmark title, date and tags.
    with incoming_write(peer):
        job = crawl.objects.create(
            urls="\n".join(record["url"] for record in records),
            label=TITLES[peer.adapter],
            created_by=peer.folder.owner,
            max_depth=0,
            # Inbound URLs can contain private paths and query strings.
            # Keep them out of automatic public Wayback submissions.
            config={
                "ONLY_NEW": True,
                "PERMISSIONS": "private",
                "PARSER": "url_list",
                "ARCHIVEDOTORG_ENABLED": False,
            },
            status=crawl.StatusChoices.QUEUED,
            retry_at=timezone.now(),
        )
        created = job.create_discovered_snapshots(None, records, depth=0)
        if not created:
            transaction.set_rollback(True)
            return
        for snapshot in created:
            item = links[snapshot.url]
            record = metadata(snapshot)
            save_receipt(
                directory / str(snapshot.pk),
                {
                    "id": item["id"],
                    "url": record["url"],
                    "title": record["title"],
                    "collection": item["collectionId"],
                    "tags": record["tags"],
                    "digest": record_digest(record),
                },
            )


def sync_tags(peer, items, directory):
    from .models import Snapshot
    from .publish import sync_snapshot_tags

    links = {(item.get("url"), item["id"]): item for item in items if item.get("url")}
    snapshots = (
        Snapshot.objects.filter(url__in={url for url, _ in links})
        .exclude(status="deleting")
        .only("url")
    )
    for snapshot in snapshots.iterator():
        receipt = directory / str(snapshot.pk)
        if not receipt.is_file():
            continue
        previous = json.loads(receipt.read_text())
        item = links.get((snapshot.url, previous["id"]))
        if not item or item["collectionId"] != previous["collection"]:
            continue
        sync_snapshot_tags(peer, snapshot, receipt, previous, tag_names(item))


def checkpoint(peer, newest):
    from .models import Folder
    from .publish import incoming_write

    with incoming_write(peer):
        rules = dict(peer.folder.rules, import_after=newest)
        if not Folder.objects.filter(pk=peer.folder_id, rules=peer.folder.rules).update(
            rules=rules,
        ):
            raise InterruptedError
        peer.folder.rules = rules


def receive(peer, directory, data, stop):
    from .publish import authorized, renew

    provider = providers()[peer.adapter]
    if peer.adapter == "instapaper":
        return provider.receive(peer, directory, data, stop)
    # Always check the head for new URLs. Older pages are revisited one
    # at a time for tag edits so a large collection cannot monopolize a worker.
    key = f"{peer.adapter}:{peer.pk}:{peer.created_at.isoformat()}"
    progress = caches["progress"]
    cursor = progress.get(key) if peer.sync_tags else None
    after = peer.import_after
    # Date-sorted APIs can return a second new bookmark at a previously
    # seen timestamp. Page through all ties before advancing the checkpoint.
    stamp, known = after if isinstance(after, list) else (after, [])
    newest = stamp or 0
    seen = set(known)
    page = cursor if after is None else None
    while True:
        if stop.is_set() or not authorized(peer):
            raise InterruptedError
        renew(peer)
        items, following = provider.bookmarks(peer, data, page)
        if peer.sync_tags and page == cursor:
            sync_tags(peer, items, directory)
            progress.set(key, following, 3600)
            cursor = None
        if after is None:
            break
        fresh = []
        for item in items:
            saved = position(peer, item)
            if saved < stamp:
                break
            if saved > stamp or (isinstance(after, list) and item["id"] not in known):
                fresh.append(item)
                if saved > newest:
                    newest = saved
                    seen.clear()
                if saved == newest:
                    seen.add(item["id"])
        if fresh:
            import_bookmarks(peer, fresh, directory)
        if not following or not items or position(peer, items[-1]) < stamp:
            break
        page = following
    if cursor:
        if stop.is_set() or not authorized(peer):
            raise InterruptedError
        items, following = provider.bookmarks(peer, data, cursor)
        sync_tags(peer, items, directory)
        progress.set(key, following, 3600)
    updated = [newest, sorted(seen)] if isinstance(after, list) else newest
    if updated != after:
        checkpoint(peer, updated)

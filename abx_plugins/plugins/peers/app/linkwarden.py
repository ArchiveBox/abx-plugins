"""Linkwarden bookmarks, scoped to an account or collection."""

import json
import re
import socket
from contextlib import contextmanager
from ipaddress import ip_address
from typing import Any
from urllib.parse import urlencode, urlsplit
from uuid import NAMESPACE_URL, uuid5

from django.apps import apps
from django.core.cache import caches
from django.db import transaction
from django.utils import timezone

from .archivebox import credential_url, origin
from .archives import count_label, public_result
from .transport import fetch, private_host


def collection(url, selected=""):
    parts = urlsplit(url.strip())
    base = origin(parts._replace(path="").geturl())
    if parts.path in ("", "/"):
        if selected and not re.fullmatch(r"[1-9][0-9]{0,9}", selected):
            raise ValueError("Choose a Linkwarden collection.")
        return base, int(selected) if selected else None, False
    match = re.fullmatch(r"/(public/)?collections/([1-9][0-9]{0,9})/?", parts.path)
    if not match:
        raise ValueError("Enter a Linkwarden server or collection URL.")
    return base, int(match[2]), bool(match[1])


def request(base, path, token, data, **options):
    local = data.get("local", False)
    if token:
        # Linkwarden accepts a bearer token for the entire account. Only a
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


def connection(args, data):
    from .models import Peer

    base, number, public = collection(args["url"], args.get("collection", ""))
    token = args.get("token", "").strip()
    if public and token:
        raise ValueError("Leave the access token blank for a public collection.")
    if not public and not token:
        raise ValueError("Enter a Linkwarden access token or a public collection URL.")
    url = base
    name = urlsplit(base).hostname
    assert name  # collection() validates the origin before returning it.
    if args.get("action") == "collections":
        if public:
            raise ValueError("Enter a server URL and access token.")
        items = request(base, "collections", token, data)["response"]
        return {
            "collections": {str(item["id"]): item["name"] for item in items},
            "counts": {
                str(item["id"]): (item.get("_count") or {}).get("links")
                for item in items
            },
        }
    if number:
        path = ("public/" if public else "") + f"collections/{number}"
        info = request(base, path, token, data).get("response")
        if (
            not isinstance(info, dict)
            or info.get("id") != number
            or (public and info.get("isPublic") is not True)
        ):
            raise ValueError("Linkwarden collection unavailable.")
        url += "/" + path
        name += f"-{number}"
    else:
        page = request(base, "search", token, data)
        if not isinstance(page.get("data"), dict) or not isinstance(
            page["data"].get("links"),
            list,
        ):
            raise ValueError("Enter a Linkwarden server URL.")
    return Peer(
        pk=uuid5(NAMESPACE_URL, url),
        adapter="linkwarden",
        name=name,
        addresses=[url],
        api_key=token,
        status="connected",
        version="",
    )


def search(peer, query, *, data, user, stop_event, **options):
    if not query.strip() or stop_event.is_set():
        return
    base, number, public = collection(peer.addresses[0])
    if not public and not user.is_superuser:
        return
    params = {"searchQueryString": query.strip()}
    if number:
        params["collectionId"] = str(number)
    path = "public/collections/links" if public else "search"
    page = request(
        base,
        path + "?" + urlencode(params),
        "" if public else peer.api_key,
        data,
    )
    if not page.get("data"):
        return
    for item in page["data"]["links"]:
        if stop_event.is_set():
            return
        link = item.get("id")
        if (
            not isinstance(link, int)
            or link <= 0
            or (number and item.get("collectionId") != number)
        ):
            continue
        # Linkwarden also stores uploads and bookmarklets. Never offer a
        # script URL or follow a file path supplied by a remote server.
        snapshot = base + ("/public" if public else "") + f"/links/{link}"
        url = item.get("url") or snapshot
        if not isinstance(url, str) or not url.startswith(("https://", "http://")):
            continue
        preview = ""
        if public and str(item.get("preview")).startswith("archives/preview/"):
            preview = f"{base}/api/v1/archives/{link}?format=1&preview=true"
        # Count the saved formats, not the preview (a smaller copy of image).
        formats = [
            label
            for field, label in (
                ("image", "Screenshot"),
                ("pdf", "PDF"),
                ("monolith", "HTML"),
                ("readable", "Readable"),
            )
            if str(item.get(field)).startswith("archives/")
        ]
        tags = [
            tag.get("name") for tag in item.get("tags") or [] if isinstance(tag, dict)
        ]
        result = public_result(
            url,
            item.get("name"),
            snapshot,
            preview,
            item.get("createdAt", ""),
            tags=tags or formats or ["Bookmark"],
            stats=count_label(len(formats), "format") if formats else "",
            description=item.get("metaDescription"),
        )
        if not public:
            result["permissions"] = "private"
        yield result


def publish(peer, record, previous, data):
    base, number, public = collection(peer.addresses[0])
    if public or not peer.api_key:
        raise ValueError("Choose a writable collection.")
    body = {
        "url": record["url"],
        "name": record["title"] or record["url"],
        "tags": [{"name": tag} for tag in record["tags"]],
    }
    if number:
        body["collection"] = {"id": number}
    path = "links"
    if previous:
        # PUT replaces the link. Preserve remote notes, pins and styling,
        # and never adopt an unrelated bookmark just because its URL matches.
        path += f"/{int(previous['id'])}"
        link = request(base, path, peer.api_key, data)["response"]
        if (
            link["id"] != previous["id"]
            or link["collection"]["id"] != previous["collection"]
        ):
            raise ValueError("Bookmark moved.")
        # Avoid overwriting an edit made between the paginated read and
        # this write. The next inbound pass merges the change first.
        if peer.sync_tags and tag_names(link) != set(previous["tags"]):
            raise ValueError("Bookmark tags changed.")
        # Keep independent remote tags when replacing our previous selection.
        for tag in link["tags"]:
            if (
                tag["name"] not in previous.get("tags", ())
                and tag["name"] not in record["tags"]
            ):
                body["tags"].append({"name": tag["name"]})
        body.update(
            id=link["id"],
            collection=link["collection"],
            description=link.get("description"),
        )
    link = request(
        base,
        path,
        peer.api_key,
        data,
        body=body,
        method="PUT" if previous else "POST",
        response_timeout=30,
    )["response"]
    if not isinstance(link, dict) or (number and link["collectionId"] != number):
        raise ValueError("Bookmark unavailable.")
    return {
        "id": int(link["id"]),
        "collection": int(link["collectionId"]),
        "tags": record["tags"],
    }


def bookmarks(peer, data, cursor=None):
    base, number, public = collection(peer.addresses[0])
    if public or not peer.api_key:
        raise ValueError("Choose an authenticated Linkwarden connection.")
    # Empty search with DateNewestFirst orders by descending bookmark ID.
    # Linkwarden's cursor is an ID, not an offset into a moving result set.
    params = {"sort": 0}
    if number:
        params["collectionId"] = number
    if cursor:
        params["cursor"] = cursor
    page = request(base, "search?" + urlencode(params), peer.api_key, data)["data"]
    links, following = page["links"], page.get("nextCursor")
    last = cursor
    for item in links:
        key = item["id"]
        if (
            type(key) is not int
            or key <= 0
            or (last and key >= last)
            or (number and item.get("collectionId") != number)
        ):
            raise ValueError("Invalid Linkwarden bookmark page.")
        last = key
    if following is not None and (not links or following != last):
        raise ValueError("Invalid Linkwarden cursor.")
    return links, following


def latest_id(peer, data):
    items, _ = bookmarks(peer, data)
    return items[0]["id"] if items else 0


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
            parts.hostname, parts.port, type=socket.SOCK_STREAM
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


def merge_tags(*, local, previous, remote):
    # Apply only the remote delta. Replacing or unioning the full sets
    # would lose concurrent additions or resurrect locally removed tags.
    return (local - (previous - remote)) | (remote - previous)


def tag_names(item):
    crawl = apps.get_model("crawls.Crawl")
    # A missing tag list is not a request to remove every tag.
    tags = item["tags"]
    if not isinstance(tags, list) or any(
        not isinstance(tag["name"], str) for tag in tags
    ):
        raise ValueError("Invalid Linkwarden tags.")
    return {name[:100] for name in crawl.parse_tag_names([tag["name"] for tag in tags])}


@contextmanager
def incoming_write(peer):
    from .publish import authorized, renew

    # Renew first to serialize with grant edits and avoid upgrading a
    # deferred SQLite read transaction while capture workers are writing.
    with transaction.atomic():
        renew(peer)
        if not authorized(peer):
            raise InterruptedError
        yield


def import_bookmarks(peer, items, directory):
    from .models import Snapshot
    from .publish import metadata, record_digest, save_receipt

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
            label="Linkwarden",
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
                    "collection": item["collectionId"],
                    "tags": record["tags"],
                    "digest": record_digest(record),
                },
            )


def sync_tags(peer, items, directory):
    from .models import Snapshot
    from .publish import metadata, record_digest, save_receipt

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
        old, remote = set(previous["tags"]), tag_names(item)
        if old == remote:
            continue
        with incoming_write(peer):
            current = Snapshot.objects.select_for_update().get(
                pk=snapshot.pk, url=snapshot.url
            )
            record = metadata(current)
            local = set(record["tags"])
            merged = merge_tags(local=local, previous=old, remote=remote)
            current.remove_tag_ids(
                list(
                    current.tags.filter(name__in=local - merged).values_list(
                        "pk", flat=True
                    )
                )
            )
            current.save_tags(merged - local, created_by=peer.folder.owner, append=True)
        # Avoid echoing the incoming edit as a PUT. Keep any concurrent
        # local title, URL or tag edit pending for the outgoing pass.
        if previous["digest"] == record_digest(dict(record, tags=previous["tags"])):
            previous["digest"] = record_digest(dict(record, tags=sorted(remote)))
        previous["tags"] = sorted(remote)
        save_receipt(receipt, previous)


def receive(peer, directory, data, stop):
    from .models import Folder
    from .publish import authorized, renew

    # Always check the head for new URLs. Older pages are revisited one
    # at a time for tag edits so a large collection cannot monopolize a worker.
    key = f"linkwarden:{peer.pk}:{peer.created_at.isoformat()}"
    progress = caches["progress"]
    cursor = progress.get(key) if peer.sync_tags else None
    after = peer.import_after
    newest = after
    page = cursor if after is None else None
    while True:
        if stop.is_set() or not authorized(peer):
            raise InterruptedError
        renew(peer)
        items, following = bookmarks(peer, data, page)
        if peer.sync_tags and page == cursor:
            sync_tags(peer, items, directory)
            progress.set(key, following, 3600)
            cursor = None
        if after is None:
            break
        fresh = [item for item in items if item["id"] > after]
        if fresh:
            newest = max(newest, fresh[0]["id"])
            import_bookmarks(peer, fresh, directory)
        if not following or len(fresh) < len(items):
            break
        page = following
    if cursor:
        if stop.is_set() or not authorized(peer):
            raise InterruptedError
        items, following = bookmarks(peer, data, cursor)
        sync_tags(peer, items, directory)
        progress.set(key, following, 3600)
    if newest != after:
        with incoming_write(peer):
            rules = dict(peer.folder.rules, import_after=newest)
            if not Folder.objects.filter(
                pk=peer.folder_id, rules=peer.folder.rules
            ).update(rules=rules):
                raise InterruptedError
            peer.folder.rules = rules

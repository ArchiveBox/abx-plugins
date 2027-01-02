"""Linkwarden bookmarks, scoped to an account or collection."""

import re
from urllib.parse import urlencode, urlsplit
from uuid import NAMESPACE_URL, uuid5

from .archivebox import origin
from .archives import count_label, public_result
from .bookmarks import request, tag_names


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

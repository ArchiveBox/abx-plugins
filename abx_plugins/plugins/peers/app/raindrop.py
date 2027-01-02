"""Raindrop.io bookmarks across all collections except Trash."""

from typing import Any
from urllib.parse import urlencode

from django.core.cache import caches

from .transport import fetch

ORIGIN = "https://raindrop.io"


def request(token, path, **options):
    if not token:
        raise ValueError("Enter a Raindrop.io access token.")
    # The web app, bookmark URLs and API use different origins. Never
    # derive a destination for the bearer token from a returned link.
    return fetch(
        "https://api.raindrop.io/rest/v1/" + path,
        public=True,
        token=token,
        **options,
    )


def bookmark_url(collection, bookmark):
    # Collection 0 is a search scope and -99 is Trash. Neither can own a
    # live bookmark. New bookmarks land in Unsorted (-1).
    if (
        type(collection) is not int
        or (collection != -1 and collection <= 0)
        or type(bookmark) is not int
        or bookmark <= 0
    ):
        raise ValueError("Invalid Raindrop.io bookmark.")
    return f"https://app.raindrop.io/my/{collection}/item/{bookmark}"


def bookmark(item) -> dict[str, Any]:
    collection = item["collection"]["$id"]
    link = bookmark_url(collection, item["_id"])
    tags = item["tags"]
    if not isinstance(tags, list) or not all(isinstance(tag, str) for tag in tags):
        raise ValueError("Invalid Raindrop.io tags.")
    return dict(
        id=item["_id"],
        collectionId=collection,
        name=item["title"],
        createdAt=item["created"],
        # An uploaded file's temporary URL must never become a new crawl.
        url=None if item.get("file") else item["link"],
        tags=[{"name": tag} for tag in tags],
        bookmark_url=link,
    )


def bookmarks(peer, data, cursor=None, *, query=""):
    # Raindrop.io uses zero-based offset pages of up to 50 entries. The
    # account-wide collection includes nested bookmarks and excludes Trash.
    page = cursor or 0
    params = dict(sort="-created", page=page, perpage=50)
    if query:
        params["search"] = query
    response = request(peer.api_key, "raindrops/0?" + urlencode(params))
    if response.get("result") is not True:
        raise ValueError("Raindrop.io bookmarks unavailable.")
    items = [bookmark(item) for item in response["items"]]
    return items, page + 1 if len(items) == 50 else None


def matches(peer, query, data, stop_event):
    items, _ = bookmarks(peer, data, query=query)
    for item in items:
        yield item, item["bookmark_url"]


def ready(peer, snapshot, data):
    # 120 API requests/minute/user. A write needs up to three calls.
    # Eight writes per 15-second worker pass leave room for reads and
    # searches. Rotate through pending changes so conflicts cannot block
    # later bookmarks forever. Receipts, not this cursor, track delivery.
    key = "raindrop:publish:" + peer.pk.hex
    cache = caches["progress"]
    if "raindrop_after" not in data:
        data["raindrop_after"] = cache.get(key, "")
        cache.delete(key)
    count = data.get("raindrop_count", 0)
    if str(snapshot.pk) <= data["raindrop_after"] or count >= 8:
        return False
    data["raindrop_count"] = count + 1
    if count + 1 == 8:
        cache.set(key, str(snapshot.pk), 3600)
    return True


def publish(peer, record, previous, data):
    from .bookmarks import tag_names
    from .publish import authorized, merge_tags

    token = peer.api_key
    path = "raindrop"
    url, title = record["url"], record["title"]
    body = {"tags": record["tags"]}
    if previous:
        path += f"/{int(previous['id'])}"
        current = bookmark(request(token, path)["item"])
        if (
            current["id"] != previous["id"]
            or current["collectionId"] != previous["collection"]
            or current["url"] != previous["url"]
        ):
            raise ValueError("Bookmark moved.")
        # A PUT replaces the tags array. If an edit arrived since our last
        # read, let the incoming pass merge it before writing over it.
        old = set(previous["tags"])
        if peer.sync_tags and tag_names(current) != old:
            raise ValueError("Bookmark tags changed.")
        # Apply the same delta in reverse for outgoing edits. An independent
        # deletion in Raindrop must survive a local title change.
        remote = {tag["name"] for tag in current["tags"]}
        body["tags"] = sorted(
            merge_tags(local=remote, previous=old, remote=set(record["tags"])),
        )
    else:
        body["collection"] = {"$id": -1}
    # Tag edits must leave remote titles, notes, collections and
    # highlights untouched. Only send locally edited metadata.
    if not previous or previous["title"] != title:
        body["title"] = (title or url)[:1000]
    if not previous or previous["url"] != url:
        # Multiple independent bookmarks can share a URL. Only a saved
        # receipt can authorize editing one of them.
        # The documented negative result is HTTP 200 with result=false
        # and an empty ids array. Any error must leave creation blocked.
        check = request(token, "import/url/exists", body={"urls": [url]})
        if check.get("result") is not False or check.get("ids") != []:
            raise ValueError("Bookmark already exists.")
        body["link"] = url
    # Connection settings may have changed while checking the bookmark.
    if not authorized(peer):
        raise InterruptedError
    response = request(token, path, method="PUT" if previous else "POST", body=body)
    if response.get("result") is not True:
        raise ValueError("Raindrop.io bookmark unavailable.")
    saved = bookmark(response["item"])
    if saved["url"] != url or (
        previous
        and (
            saved["id"] != previous["id"]
            or saved["collectionId"] != previous["collection"]
        )
    ):
        raise ValueError("Bookmark moved.")
    return {
        "id": saved["id"],
        "tags": record["tags"],
        "collection": saved["collectionId"],
        "url": url,
        "title": title,
    }

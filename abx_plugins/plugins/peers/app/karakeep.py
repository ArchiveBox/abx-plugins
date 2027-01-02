"""Karakeep link bookmarks. Text notes and uploaded files stay on Karakeep."""

import re
from typing import Any
from urllib.parse import urlencode

from .bookmarks import request, tag_names


def bookmark(item) -> dict[str, Any]:
    key = item["id"]
    if not isinstance(key, str) or not re.fullmatch(r"[a-zA-Z0-9_-]+", key):
        raise ValueError("Invalid Karakeep bookmark.")
    content = item["content"]
    return dict(
        id=key,
        collectionId="",
        url=content["url"] if content["type"] == "link" else None,
        name=item.get("title") or content.get("title"),
        tags=item["tags"],
        createdAt=item["createdAt"],
    )


def bookmarks(peer, data, cursor=None, *, query=""):
    if not peer.api_key:
        raise ValueError("Enter a Karakeep access token.")
    params = {"limit": "50", "includeContent": "false"}
    if cursor:
        params["cursor"] = cursor
    path = "bookmarks"
    if query:
        path += "/search"
        params["q"] = query
    page = request(
        peer.addresses[0],
        path + "?" + urlencode(params),
        peer.api_key,
        data,
    )
    items = [bookmark(item) for item in page["bookmarks"]]
    following = page["nextCursor"]
    if following and (not items or following == cursor):
        raise ValueError("Invalid Karakeep cursor.")
    return items, following


def matches(peer, query, data, stop_event):
    items, _ = bookmarks(peer, data, query=query)
    for item in items:
        yield item, f"{peer.addresses[0]}/dashboard/preview/{item['id']}"


def publish(peer, record, previous, data, *, receipt):
    from .publish import authorized, save_receipt

    base, token = peer.addresses[0], peer.api_key
    if not token:
        raise ValueError("Enter a Karakeep access token.")
    url, title = record["url"], record["title"]
    if not previous:
        # Karakeep returns an existing, unrelated bookmark with HTTP 200
        # on duplicate creation. Only a 201 grants us an ID we can edit.
        created = request(
            base,
            "bookmarks",
            token,
            data,
            body={"type": "link", "url": url, "title": title or None},
            expected=(201,),
        )
        item = bookmark(created)
        if not item["url"]:
            raise ValueError("Invalid Karakeep URL.")
        # Tag assignment is a separate operation. Keep the ID even if the
        # following call is interrupted, so a restart resumes the same link.
        previous = dict(
            id=item["id"],
            collection="",
            url=item["url"],
            title=title,
            tags=[],
            digest="",
        )
        save_receipt(receipt, previous)
    else:
        item = bookmark(request(base, "bookmarks/" + previous["id"], token, data))
        if item["id"] != previous["id"] or item["url"] != previous["url"]:
            raise ValueError("Bookmark moved.")
    path = "bookmarks/" + item["id"]
    remote = tag_names(item)
    old, local = set(previous["tags"]), set(record["tags"])
    if peer.sync_tags and remote != old:
        raise ValueError("Bookmark tags changed.")
    changes = {}
    if previous.get("title") != title:
        changes["title"] = title or None
    if previous["url"] != url:
        changes["url"] = url
    if changes:
        if not authorized(peer):
            raise InterruptedError
        item = bookmark(request(base, path, token, data, method="PATCH", body=changes))
    # Add first, then detach only tags explicitly removed in ArchiveBox.
    # Karakeep may have labelled the link independently in the meantime.
    for method, names in (
        ("POST", (local - old) - remote),
        ("DELETE", (old - local) & remote),
    ):
        if names:
            if not authorized(peer):
                raise InterruptedError
            request(
                base,
                path + "/tags",
                token,
                data,
                method=method,
                body={"tags": [{"tagName": name} for name in sorted(names)]},
            )
    return dict(
        id=item["id"],
        collection="",
        tags=record["tags"],
        title=title,
        url=item["url"],
    )

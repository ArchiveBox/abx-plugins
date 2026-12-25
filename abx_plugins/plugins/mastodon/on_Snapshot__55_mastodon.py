#!/usr/bin/env -S abxpkg run --script --deps-from=./config.json:required_binaries python3
# /// script
# requires-python = ">=3.12"
# ///
"""Reconstruct the public ancestor chain and reply tree of a Mastodon status."""

import re
from html import unescape
from abx_plugins.plugins.base.public_api import capture
from abx_plugins.plugins.base.social import _post, _counter


def message(data):
    account = data["account"]
    body = re.sub(r"<(?:br\s*/?|/p)>", "\n", data["content"])
    item = _post(
        unescape(re.sub("<[^>]+>", "", body)).strip(),
        "@" + account["acct"],
        date=data["created_at"],
        url=data["url"] or data["uri"],
        identifier=data["uri"],
        comments=data["replies_count"],
    )
    item["author"]["url"] = account["url"]
    item["interactionStatistic"] = [
        _counter("LikeAction", data["favourites_count"]),
        _counter("ShareAction", data["reblogs_count"]),
    ]
    if data.get("spoiler_text"):
        item["headline"] = data["spoiler_text"]
    return item


def extract(url, api):
    match = re.fullmatch(
        r"/(?:@[^/]+|users/[^/]+/statuses|web/statuses)/(\d+)/?",
        url.path,
    )
    if not match:
        return None
    endpoint = f"https://{url.hostname}/api/v1/statuses/{match[1]}"
    status = api.fetch(endpoint)
    api.save("status.json", status)
    context = api.fetch(endpoint + "/context", optional=True) or {}
    if context:
        api.save("context.json", context)
    # IDs are local to the instance. The canonical ActivityPub URI remains
    # stable when a participant lives on another server.
    items = [*context.get("ancestors", []), status, *context.get("descendants", [])]
    nodes = {item["id"]: message(item) for item in items}
    # Select the contiguous ancestor chain. A removed ancestor can leave
    # earlier messages in the context with no path to this post.
    root = nodes[status["id"]]
    by_id = {item["id"]: item for item in items}
    current = status
    for _ in context.get("ancestors", []):
        if not (current := by_id.get(current["in_reply_to_id"])):
            break
        root = nodes[current["id"]]
    for item in items:
        node = nodes[item["id"]]
        parent = nodes.get(item["in_reply_to_id"])
        if parent is not None:
            node.update({"@type": "Comment", "parentItem": {"@id": parent["@id"]}})
            parent.setdefault("comment", []).append(node)
    return root


if __name__ == "__main__":
    capture(__file__, extract)

#!/usr/bin/env -S abxpkg run --script --deps-from=./config.json:required_binaries python3
# /// script
# requires-python = ">=3.12"
# ///
"""Capture the public AT Protocol thread, including quoted posts."""

import re
from urllib.parse import urlencode, urlsplit
from abx_plugins.plugins.base.public_api import capture
from abx_plugins.plugins.base.social import _counter, _post


def extract(url, api):
    match = re.fullmatch(r"/profile/([\w.:-]+)/post/([a-z0-9]+)/?", url.path)
    if not match:
        return None
    actor, key = match.groups()
    params = urlencode(
        {
            "uri": f"at://{actor}/app.bsky.feed.post/{key}",
            "depth": 6,
            "parentHeight": 6,
        },
    )
    raw = api.fetch(
        "https://public.api.bsky.app/xrpc/app.bsky.feed.getPostThread?" + params,
    )
    if not raw.get("thread", {}).get("post"):
        return None
    api.save("thread.json", raw)

    def post(item, parent=None):
        record = item["record"]
        handle = item["author"]["handle"]
        uri = item["uri"]
        link = f"https://bsky.app/profile/{handle}/post/{uri.split('/')[-1]}"
        result = _post(
            record.get("text", ""),
            "@" + handle,
            date=record.get("createdAt"),
            url=link,
            comments=item.get("replyCount"),
            identifier=uri,
            reply=parent,
        )
        result["author"]["url"] = f"https://bsky.app/profile/{handle}"
        result["interactionStatistic"] = [
            metric
            for key, action in [
                ("likeCount", "LikeAction"),
                ("repostCount", "ShareAction"),
            ]
            if (metric := _counter(action, item.get(key)))
        ]
        embed = item.get("embed", {})
        media = embed.get("media", embed)
        images = media.get("images", [])
        if media.get("thumbnail"):
            images = [{"fullsize": media["thumbnail"], "alt": media.get("alt", "")}]
        for index, image in enumerate(images):
            src = image["fullsize"]
            local = None
            # Reply counts can be huge. Preserve their references in the
            # thread, but only fetch the selected post's own attachments.
            if uri == raw["thread"]["post"]["uri"] and urlsplit(src).hostname in {
                "cdn.bsky.app",
                "video.bsky.app",
            }:
                local = api.image(src, f"image-{index + 1}")
            result.setdefault("image", []).append(
                {
                    "@type": "ImageObject",
                    "url": src,
                    "contentUrl": local or src,
                    "caption": image.get("alt", ""),
                },
            )
        quote = embed.get("record", {})
        quote = quote.get("record", quote)
        if quote.get("value") and quote.get("author"):
            result["sharedContent"] = post({**quote, "record": quote["value"]}, uri)
        elif external := media.get("external"):
            result["sharedContent"] = {
                "@type": "WebPage",
                "url": external["uri"],
                "headline": external.get("title"),
            }
        return result

    def thread(node, parent=None):
        entry = post(node["post"], parent)
        entry["comment"] = [
            thread(child, entry["@id"])
            for child in node.get("replies", [])
            if child.get("post")
        ]
        return entry

    # Parent objects contain only the path to the selected reply. Never
    # invent siblings or download their attachments to reconstruct it.
    node = raw["thread"]
    result = thread(node)
    while (node := node.get("parent")) and node.get("post"):
        parent = post(node["post"])
        result.update({"@type": "Comment", "parentItem": {"@id": parent["@id"]}})
        parent["comment"] = [result]
        result = parent
    return result


if __name__ == "__main__":
    capture(__file__, extract)

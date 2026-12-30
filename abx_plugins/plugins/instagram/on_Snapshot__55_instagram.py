#!/usr/bin/env -S abxpkg run --script python3
# /// script
# requires-python = ">=3.12"
# ///
"""Read saved Instagram posts, reels and comment likes."""

from urllib.parse import urlsplit
from abx_plugins.plugins.jsonld.social import capture, _post, _get


def _comments(obj, parent):
    # Instagram returns comment connections as edges, including threaded replies.
    for key in (
        "comments_connection",
        "edge_media_to_parent_comment",
        "edge_threaded_comments",
        "preview_comments",
        "comments",
    ):
        entries = obj.get(key)
        if isinstance(entries, dict):
            entries = entries.get("edges")
        if not isinstance(entries, list):
            continue
        for edge in entries:
            if not isinstance(edge, dict):
                continue
            c = edge.get("node", edge)
            if not isinstance(_get(c, "text"), str):
                continue
            key_id = c.get("pk") or c.get("id")
            target = c.get("parent_comment_id")
            yield _post(
                c["text"],
                _get(c, "user", "username") or _get(c, "owner", "username"),
                identifier=key_id,
                date=c.get("created_at"),
                likes=c.get("comment_like_count"),
                reply=target if target and target != "0" else parent,
            )
            yield from _comments(c, key_id or parent)


def posts(records, url):
    # The caption, counters and comment connection can be separate
    # fragments with the same shortcode. Ignore suggested posts.
    path = urlsplit(url).path.split("/")
    media = {}
    for obj in records:
        code = obj.get("code") or obj.get("shortcode")
        if code and code in path:
            media.update({k: v for k, v in obj.items() if v is not None})
    if media:
        post = _post(
            _get(media, "caption", "text"),
            _get(media, "user", "username") or _get(media, "owner", "username"),
            date=media.get("taken_at"),
            likes=media.get("like_count"),
            comments=media.get("comment_count"),
            url=url,
        )
        post["comment"] = list(_comments(media, url))
        yield post


capture(
    __file__,
    r"/(?:[^/]+/)?(?:p|reel|tv)/[\w-]+/?",
    records=posts,
)

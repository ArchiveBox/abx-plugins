#!/usr/bin/env -S abxpkg run --script python3
# /// script
# requires-python = ">=3.12"
# ///
"""Read saved TikTok videos, photo posts and replies."""

from urllib.parse import urlsplit
from abx_plugins.plugins.jsonld.social import capture, _post, _get


def _comments(obj, parent):
    # Replies can appear as siblings with an explicit target or as nested lists.
    for key in ("comments", "reply_comment"):
        entries = obj.get(key)
        if not isinstance(entries, list):
            continue
        for c in entries:
            if not isinstance(_get(c, "text"), str):
                continue
            key_id = c.get("cid") or c.get("id")
            target = c.get("reply_to_reply_id")
            if not target or target == "0":
                target = c.get("reply_id")
            yield _post(
                c["text"],
                _get(c, "user", "uniqueId"),
                identifier=key_id,
                date=c.get("createTime"),
                likes=c.get("digg_count"),
                reply=target if target and target != "0" else parent,
            )
            yield from _comments(c, key_id or parent)


def posts(records, url):
    for obj in records:
        video = _get(obj, "itemInfo", "itemStruct")
        if (
            isinstance(video, dict)
            and video.get("desc")
            and str(video.get("id")) in urlsplit(url).path.split("/")
        ):
            post = _post(
                video.get("desc"),
                _get(video, "author", "uniqueId"),
                date=video.get("createTime"),
                likes=_get(video, "stats", "diggCount"),
                comments=_get(video, "stats", "commentCount"),
                url=url,
            )
            post["comment"] = list(_comments(video, url))
            yield post


capture(
    __file__,
    r"/@[^/]+/(?:video|photo)/\d+",
    records=posts,
    body="browse-video-desc video-desc",
    author="browse-username",
    comment="DivCommentItemContainer",
    text="comment-level-1 comment-level-2",
    user="comment-username-1 comment-username-2",
    likes="comment-like-count",
)

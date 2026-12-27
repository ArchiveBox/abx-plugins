#!/usr/bin/env -S abxpkg run --script python3
# /// script
# requires-python = ">=3.12"
# ///
"""Read saved Threads conversation threads and individual reply likes."""

from urllib.parse import urlsplit
from abx_plugins.plugins.jsonld.social import capture, _post, _get


def posts(records, url):
    # Only descend from the requested shortcode. Other threads in the
    # payload are recommendations, even when the same author wrote them.
    posts = {}
    root = None
    for obj in records:
        info = obj.get("text_post_app_info")
        code = obj.get("code")
        author = _get(obj, "user", "username")
        if not (isinstance(info, dict) and code and author and obj.get("pk")):
            continue
        key = str(obj.get("pk"))
        posts[key] = _post(
            _get(obj, "caption", "text"),
            author,
            url=f"https://www.threads.com/@{author}/post/{code}",
            identifier=key,
            reply=info.get("reply_to_post_id"),
            likes=obj.get("like_count"),
            comments=info.get("direct_reply_count"),
            date=obj.get("taken_at"),
        )
        if code == urlsplit(url).path.rstrip("/").split("/")[-1]:
            root = key
    if root:
        for key, post in posts.items():
            parent = str(_get(post, "parentItem", "@id"))
            if key != root and parent in posts:
                posts[parent].setdefault("comment", []).append(post)
        yield posts[root]


capture(
    __file__,
    r"/@[^/]+/post/[\w-]+",
    records=posts,
)

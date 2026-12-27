#!/usr/bin/env -S abxpkg run --script python3
# /// script
# requires-python = ">=3.12"
# ///
"""Read saved MAX public channel messages and responses."""

from abx_plugins.plugins.jsonld.social import capture, _get


def supplement(post, meta):
    if author := _get(post, "author", "name"):
        post["author"]["name"] = author.splitlines()[0].strip()
        if not post.get("articleBody") and meta("og:title"):
            post["articleBody"] = meta("og:description")


capture(
    __file__,
    r"/[\w-]+/[\w-]{8,}",
    supplement=supplement,
    body="description",
    author="name",
    comment="comment",
    text="messageText",
    user="author",
    likes="reactionsCount",
)

#!/usr/bin/env -S abxpkg run --script python3
# /// script
# requires-python = ">=3.12"
# ///
"""Read saved LinkedIn updates, articles and comment reactions."""

from abx_plugins.plugins.jsonld.social import capture


def supplement(post, meta):
    # A reshare also contains the original author's text. LinkedIn gives
    # the outer post and its own byline in the page metadata.
    title, sep, author = meta("name").rpartition(" | ")
    if sep and author and title == meta("description"):
        post.update(author=author, articleBody=title)


capture(
    __file__,
    r"/(?:posts/[^/?]+|feed/update/urn:li:activity:\d+|pulse/[^/?]+)",
    supplement=supplement,
    body="attributed-text-segment-list__content",
    comment="comment",
    text="comment__text",
    user="comment__author",
    likes="comment__reactions-count",
)

#!/usr/bin/env -S abxpkg run --script python3
# /// script
# requires-python = ">=3.12"
# ///
"""Read saved Snapchat Spotlight posts, stories and engagement."""

from abx_plugins.plugins.jsonld.social import capture

capture(
    __file__,
    r"/(?:@[^/]+/)?(?:spotlight|story)/[\w-]+",
    comment="comment-item",
    text="comment-text",
    user="comment-author",
    likes="like-count",
)

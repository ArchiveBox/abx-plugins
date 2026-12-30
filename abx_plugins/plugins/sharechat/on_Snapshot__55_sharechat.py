#!/usr/bin/env -S abxpkg run --script python3
# /// script
# requires-python = ">=3.12"
# ///
"""Read saved ShareChat photo posts, videos and comments."""

from abx_plugins.plugins.jsonld.social import capture

capture(
    __file__,
    r"/post/[\w-]+",
    comment="comment-container",
    text="comment-text",
    user="user-name",
    likes="like-count",
)

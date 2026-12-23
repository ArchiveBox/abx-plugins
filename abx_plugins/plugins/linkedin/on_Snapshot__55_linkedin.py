#!/usr/bin/env -S abxpkg run --script --deps-from=./config.json:required_binaries python3
# /// script
# requires-python = ">=3.12"
# ///
"""Read saved LinkedIn updates, articles and comment reactions."""

from abx_plugins.plugins.base.social import capture

capture(
    __file__,
    r"/(?:posts/[^/?]+|feed/update/urn:li:activity:\d+|pulse/[^/?]+)",
    body="attributed-text-segment-list__content",
    comment="comment",
    text="comment__text",
    user="comment__author",
    likes="comment__reactions-count",
)

#!/usr/bin/env -S abxpkg run --script --deps-from=./config.json:required_binaries python3
# /// script
# requires-python = ">=3.12"
# ///
"""Read saved Bilibili videos, articles and reply votes."""

from abx_plugins.plugins.base.social import capture

capture(
    __file__,
    r"/(?:en/)?(?:video/(?:BV[\w]+|av\d+)|opus/\d+|read/cv\d+)",
    body="basic-desc-info",
    author="up-name",
    comment="reply-item sub-reply-item",
    text="reply-content",
    user="user-name sub-user-name",
    likes="reply-like",
)

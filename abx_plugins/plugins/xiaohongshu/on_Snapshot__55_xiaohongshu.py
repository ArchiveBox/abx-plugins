#!/usr/bin/env -S abxpkg run --script --deps-from=./config.json:required_binaries python3
# /// script
# requires-python = ">=3.12"
# ///
"""Read saved Xiaohongshu notes, photos and comment threads."""

from abx_plugins.plugins.base.social import capture

capture(
    __file__,
    r"/(?:explore|discovery/item)/[a-f0-9]{24}",
    body="detail-desc",
    headline="detail-title",
    author="author-wrapper",
    comment="comment-item",
    text="note-text",
    user="author",
    likes="like-wrapper",
)

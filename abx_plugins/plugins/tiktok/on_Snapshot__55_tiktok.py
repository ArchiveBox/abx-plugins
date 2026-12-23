#!/usr/bin/env -S abxpkg run --script --deps-from=./config.json:required_binaries python3
# /// script
# requires-python = ">=3.12"
# ///
"""Read saved TikTok videos, photo posts and replies."""

from abx_plugins.plugins.base.social import capture

capture(
    __file__,
    r"/@[^/]+/(?:video|photo)/\d+",
    body="browse-video-desc video-desc",
    author="browse-username",
    comment="DivCommentItemContainer",
    text="comment-level-1 comment-level-2",
    user="comment-username-1 comment-username-2",
    likes="comment-like-count",
)

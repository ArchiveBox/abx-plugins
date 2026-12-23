#!/usr/bin/env -S abxpkg run --script --deps-from=./config.json:required_binaries python3
# /// script
# requires-python = ">=3.12"
# ///
"""Read saved Kuaishou short videos and comment likes."""

from abx_plugins.plugins.base.social import capture

capture(
    __file__,
    r"/short-video/[\w-]+",
    body="video-info-title",
    author="profile-user-name-title",
    comment="comment-item",
    text="comment-item-content",
    user="author-name",
    likes="likeop",
)

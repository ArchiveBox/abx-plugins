#!/usr/bin/env -S abxpkg run --script --deps-from=./config.json:required_binaries python3
# /// script
# requires-python = ">=3.12"
# ///
"""Read saved YouTube videos, Shorts and comment threads."""

from abx_plugins.plugins.base.social import capture

capture(
    __file__,
    r"/(?:watch\?(?:[^#]*&)?v=[\w-]{11}|(?:shorts/|live/|embed/)?[\w-]{11})",
    comment="ytd-comment-view-model ytd-comment-renderer",
    text="content-text",
    user="author-text",
    likes="vote-count-middle",
)

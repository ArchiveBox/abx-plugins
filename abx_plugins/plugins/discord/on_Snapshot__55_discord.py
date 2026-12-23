#!/usr/bin/env -S abxpkg run --script --deps-from=./config.json:required_binaries python3
# /// script
# requires-python = ">=3.12"
# ///
"""Read saved Discord message permalinks and community discussion threads."""

from abx_plugins.plugins.base.social import capture

capture(
    __file__,
    r"/(?:m/\d+|channels/\d+/\d+/\d+|hc/[\w-]+/community/posts/\d+)",
    comment="comment",
    text="comment-body",
    user="comment-author",
    votes="vote-sum",
    body="post-body",
    headline="post-title",
    author="post-author",
)

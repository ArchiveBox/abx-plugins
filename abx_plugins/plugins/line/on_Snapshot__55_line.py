#!/usr/bin/env -S abxpkg run --script --deps-from=./config.json:required_binaries python3
# /// script
# requires-python = ">=3.12"
# ///
"""Read saved LINE VOOM posts and LINE TODAY discussions."""

from abx_plugins.plugins.base.social import capture

capture(
    __file__,
    r"/(?:post/[\w-]+|[\w-]+/v\d+/article/[\w-]+)",
    body="articleContent article-content",
    author="authorName",
    comment="commentItem",
    text="commentText",
    user="userName",
    likes="likeCount",
)

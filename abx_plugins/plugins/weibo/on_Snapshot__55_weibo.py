#!/usr/bin/env -S abxpkg run --script --deps-from=./config.json:required_binaries python3
# /// script
# requires-python = ">=3.12"
# ///
"""Read saved Weibo posts, articles and replies."""

from abx_plugins.plugins.base.social import capture

capture(
    __file__,
    r"/(?:ttarticle/p/show\?id=\d+|(?:detail|status|\d+)/\w+)",
    body="contentBody weibo-text",
    headline="articleTitle",
    author="author1",
    comment="list_li",
    text="WB_text",
    user="W_fb",
    likes="woo-like-count",
)

#!/usr/bin/env -S abxpkg run --script --deps-from=./config.json:required_binaries python3
# /// script
# requires-python = ">=3.12"
# ///
"""Read saved QQ Qzone posts and Tencent News discussions."""

from abx_plugins.plugins.base.social import capture

capture(
    __file__,
    r"/(?:rain/a/[\w-]+|\d+/(?:blog|mood)/[\w-]+)",
    body="blogContent content-article",
    comment="qnc-comment mod-comments-item",
    user="qnc-comment__nickname comments-item-nick",
    text="qnc-comment__content-container comments-content",
    likes="qnc-comment__like-btn like-count",
)

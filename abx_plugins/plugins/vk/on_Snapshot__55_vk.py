#!/usr/bin/env -S abxpkg run --script --deps-from=./config.json:required_binaries python3
# /// script
# requires-python = ">=3.12"
# ///
"""Read saved VK wall posts, videos and discussions."""

from abx_plugins.plugins.base.social import capture

capture(
    __file__,
    r"/(?:wall|video|clip)-?\d+_\d+",
    body="wall_post_text wall_post_text_wrapper post_text",
    author="post_author post-header-title PostHeaderTitle__authorName",
    comment="reply wall_comments_comment_root",
    text="wall_reply_text comment-text",
    user="author comment-owner",
    likes="like_button_count comment-like",
    reactions="post_footer_action_like",
)

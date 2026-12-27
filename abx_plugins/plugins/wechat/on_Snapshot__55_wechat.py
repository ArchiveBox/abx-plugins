#!/usr/bin/env -S abxpkg run --script python3
# /// script
# requires-python = ">=3.12"
# ///
"""Read saved WeChat public account articles and comments."""

from abx_plugins.plugins.jsonld.social import capture

capture(
    __file__,
    r"/s(?:/[\w-]+|\?[^#]*__biz=)",
    body="js_content",
    author="js_name",
    headline="activity-name",
    comment="discuss_item",
    text="discuss_message",
    user="nickname",
    likes="like_num",
)

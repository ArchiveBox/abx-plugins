#!/usr/bin/env -S abxpkg run --script --deps-from=./config.json:required_binaries python3
# /// script
# requires-python = ">=3.12"
# ///
"""Read saved MAX public channel messages and responses."""

from abx_plugins.plugins.base.social import capture

capture(
    __file__,
    r"/[\w-]+/[\w-]{8,}",
    body="description",
    author="name",
    comment="comment",
    text="messageText",
    user="author",
    likes="reactionsCount",
)

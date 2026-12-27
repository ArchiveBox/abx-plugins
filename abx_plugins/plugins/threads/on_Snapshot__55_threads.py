#!/usr/bin/env -S abxpkg run --script python3
# /// script
# requires-python = ">=3.12"
# ///
"""Read saved Threads conversation threads and individual reply likes."""

from abx_plugins.plugins.base.social import capture

capture(
    __file__,
    r"/@[^/]+/post/[\w-]+",
)

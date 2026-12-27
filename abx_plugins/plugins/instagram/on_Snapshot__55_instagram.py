#!/usr/bin/env -S abxpkg run --script python3
# /// script
# requires-python = ">=3.12"
# ///
"""Read saved Instagram posts, reels and comment likes."""

from abx_plugins.plugins.base.social import capture

capture(
    __file__,
    r"/(?:[^/]+/)?(?:p|reel|tv)/[\w-]+/?",
)

#!/usr/bin/env -S abxpkg run --script --deps-from=./config.json:required_binaries python3
# /// script
# requires-python = ">=3.12"
# ///
"""Read saved Facebook group posts, permalinks and reactions."""

from abx_plugins.plugins.base.social import capture

capture(
    __file__,
    r"/(?:groups/[^/]+(?:/(?:posts|permalink)/\d+)?/?|(?:[^/]+/)?(?:posts|videos|reel)/[^/]+/?|(?:permalink|story)\.php\?[^#]*story_fbid=\d+)",
)

#!/usr/bin/env -S abxpkg run --script --deps-from=./config.json:required_binaries python3
# /// script
# requires-python = ">=3.12"
# ///
"""Read saved Reddit submissions, nested comments and scores."""

from abx_plugins.plugins.base.social import capture

capture(
    __file__,
    r"/(?:r/[^/]+/)?comments/[a-zA-Z0-9]+",
)

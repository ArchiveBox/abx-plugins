#!/usr/bin/env -S abxpkg run --script --deps-from=./config.json:required_binaries python3
# /// script
# requires-python = ">=3.12"
# ///
"""Read saved X (Twitter) posts, reply chains and engagement."""

from abx_plugins.plugins.base.social import capture

capture(
    __file__,
    r"/(?:i/web|[^/]+)/status/\d+",
)

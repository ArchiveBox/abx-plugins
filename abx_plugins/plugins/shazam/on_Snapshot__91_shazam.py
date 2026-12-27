#!/usr/bin/env -S abxpkg run --script --deps-from=./config.json:required_binaries python3
# /// script
# requires-python = ">=3.12"
# ///
from abx_plugins.plugins.base.utils import load_config
from abx_plugins.plugins.base.audio import identify


if __name__ == "__main__":
    config = load_config()
    identify(config, "shazam", 5, 10800)

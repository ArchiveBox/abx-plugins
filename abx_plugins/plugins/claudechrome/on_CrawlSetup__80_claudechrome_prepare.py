#!/usr/bin/env -S abxpkg run --script --deps-from=../chrome/config.json:required_binaries,config.json:required_binaries python3
# /// script
# requires-python = ">=3.12"
# ///

import os
import json
import sys
from pathlib import Path

from abx_plugins.plugins.base.utils import PROCESS_EXIT_SKIPPED, load_config

config = load_config(hydrate_binaries=False, hydrate_user_agent=False)
if not config.CLAUDECHROME_ENABLED:
    print("CLAUDECHROME_ENABLED=False", file=sys.stderr)
    raise SystemExit(PROCESS_EXIT_SKIPPED)
for key in ("CLAUDECHROME_PROMPT", "ANTHROPIC_API_KEY"):
    if not (getattr(config, key) or "").strip():
        print(f"{key} not set", file=sys.stderr)
        raise SystemExit(PROCESS_EXIT_SKIPPED)

EXTENSION_NAME = "claudechrome"

extensions_dir = Path(os.environ["CHROMEWEBSTORE_EXTENSIONS_DIR"])
metadata_path = extensions_dir / f"{EXTENSION_NAME}.extension.json"
if not metadata_path.is_file():
    raise RuntimeError(f"Chrome extension metadata was not prepared: {metadata_path}")
metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
manifest_path = Path(metadata["unpacked_path"]) / "manifest.json"
if not manifest_path.is_file():
    raise RuntimeError(f"Chrome extension manifest was not prepared: {manifest_path}")

print("Claude for Chrome preparation started", file=sys.stderr, flush=True)

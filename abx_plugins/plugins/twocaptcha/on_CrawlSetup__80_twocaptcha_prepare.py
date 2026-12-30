#!/usr/bin/env -S abxpkg run --script --deps-from=../chrome/config.json:required_binaries,config.json:required_binaries python3
# /// script
# requires-python = ">=3.12"
# ///

import os
import json
from pathlib import Path

from abx_plugins.plugins.base.utils import load_config, write_text_atomic


EXTENSION_NAME = "twocaptcha"

config = load_config(hydrate_binaries=False, hydrate_user_agent=False)
if not config.TWOCAPTCHA_ENABLED:
    raise SystemExit(0)

extensions_dir = Path(os.environ["CHROMEWEBSTORE_EXTENSIONS_DIR"])
metadata_path = extensions_dir / f"{EXTENSION_NAME}.extension.json"
if not metadata_path.is_file():
    raise RuntimeError(f"Chrome extension metadata was not prepared: {metadata_path}")
metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
manifest_path = Path(metadata["unpacked_path"]) / "manifest.json"
if not manifest_path.is_file():
    raise RuntimeError(f"Chrome extension manifest was not prepared: {manifest_path}")

# Content scripts run at document start, even when the later setup and
# snapshot hooks skip. A keyless install can replace an embedded widget
# with an empty container. Opt out before launch, leaving the shared cache
# and extensions installed by the browser owner alone.
prepared = Path(os.environ["CRAWL_DIR"]) / "chrome" / "extensions" / metadata_path.name
if config.TWOCAPTCHA_API_KEY.strip() in ("", "YOUR_API_KEY_HERE"):
    prepared.parent.mkdir(parents=True, exist_ok=True)
    write_text_atomic(
        prepared,
        json.dumps(
            {"name": EXTENSION_NAME, "version": metadata["version"], "enabled": False},
        ),
    )
else:
    # A resumed crawl may now have credentials. Never persist the key here.
    prepared.unlink(missing_ok=True)

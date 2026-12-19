#!/usr/bin/env -S abxpkg run --script --deps-from=./config.json:required_binaries python3
# /// script
# ///
"""Run one native abx-dl CLI in this snapshot's VM after Chrome flushes."""

import json
import os
import sys
from pathlib import Path

from abx_plugins.plugins.unkernel.run import main, request
from abx_plugins.plugins.base.utils import load_config

if not load_config(
    Path(__file__).with_name("config.json"), hydrate_binaries=False
).UNKERNEL_ENABLED:
    sys.exit(0)

snapshot = str(Path(os.environ["SNAP_DIR"]).resolve())
# Embedded crawls can use a shared Chrome profile without creating each
# snapshot's default persona directory. Prepare it before the read-only mount.
(Path(os.environ["PERSONAS_DIR"]) / "Default").mkdir(parents=True, exist_ok=True)
code = 1
try:
    with request(
        "start",
        {"snapshot": snapshot, "persona": os.environ["PERSONAS_DIR"]},
    ) as response:
        vm = json.load(response)
    print(f"Unkernel snapshot {vm['id']} ready", flush=True)
    code = main()
finally:
    # Preserve the original failure if the daemon has already gone away.
    failed = code != 0
    try:
        # The hook deadline bounds cleanup. The daemon must finish flushing
        # filesystem writes before a successful snapshot can return.
        with request("stop", {"snapshot": snapshot}):
            pass
    except Exception as error:
        if not failed:
            raise
        print(f"Unkernel cleanup failed: {error}", file=sys.stderr)
sys.exit(code)

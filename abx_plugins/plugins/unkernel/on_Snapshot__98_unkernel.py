#!/usr/bin/env -S abxpkg run --script --deps-from=./config.json:required_binaries python3
# /// script
# ///
"""Run one native abx-dl CLI in this snapshot's VM after Chrome flushes."""

import json
import os
import sys
from pathlib import Path

from abx_plugins.plugins.unkernel.run import main, request

snapshot = str(Path(os.environ["SNAP_DIR"]).resolve())
# Embedded crawls can use a shared Chrome profile without creating each
# snapshot's default persona directory. Prepare it before the read-only mount.
(Path(os.environ["PERSONAS_DIR"]) / "Default").mkdir(parents=True, exist_ok=True)
try:
    with request(
        "start",
        {"snapshot": snapshot, "persona": os.environ["PERSONAS_DIR"]},
    ) as response:
        vm = json.load(response)
    print(f"Unkernel snapshot {vm['id']} ready", flush=True)
    code = main()
finally:
    with request("stop", {"snapshot": snapshot}):
        pass
sys.exit(code)

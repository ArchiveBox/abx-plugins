#!/usr/bin/env -S abxpkg run --script --deps-from=./config.json:required_binaries python3
# /// script
# ///
"""Own one snapshot VM until the existing background cleanup stops it."""

import json
import os
import signal
import threading
from pathlib import Path

from abx_plugins.plugins.unkernel.run import request

stopped = threading.Event()
for signum in (signal.SIGINT, signal.SIGTERM):
    signal.signal(signum, lambda *_: stopped.set())
snapshot = str(Path(os.environ["SNAP_DIR"]).resolve())
try:
    with request("start", {"snapshot": snapshot}) as response:
        vm = json.load(response)
    print(f"Unkernel snapshot {vm['id']} ready", flush=True)
    stopped.wait()
finally:
    with request("stop", {"snapshot": snapshot}):
        pass

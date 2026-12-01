#!/usr/bin/env -S abxpkg run --script --deps-from=./config.json:required_binaries python3
# /// script
# ///
"""Transport one unchanged hook's argv, output and signals to its snapshot VM."""

import base64
import json
import os
from pathlib import Path
import signal
import sys
import urllib.request
import uuid


def endpoint():
    state = Path(os.environ["CRAWL_DIR"]) / "unkernel/session.json"
    return json.loads(state.read_text())["endpoint"]


def request(route, data):
    return urllib.request.urlopen(
        urllib.request.Request(
            endpoint() + route,
            data=json.dumps(data).encode(),
            headers={"Content-Type": "application/json"},
        ),
    )


def main():
    hook = Path(sys.argv[1]).resolve()
    snapshot = Path(os.environ["SNAP_DIR"]).resolve()
    plugins = Path(__file__).resolve().parents[3]
    guest = "/mnt/snapshot"
    env = dict(os.environ)
    # Provider paths describe the host installation. The same hook resolves
    # its binaries from the image's existing abxpkg cache instead.
    for key in list(env):
        if key.endswith("_BINARY") or key in {
            "NODE_PATH",
            "PYTHONHOME",
            "VIRTUAL_ENV",
            "UV_PROJECT_ENVIRONMENT",
            "ABX_INSTALL_CACHE",
        }:
            env.pop(key)
        else:
            env[key] = (
                env[key]
                .replace(str(snapshot), guest)
                .replace(str(plugins), "/mnt/plugins")
            )
    env.update(
        SNAP_DIR=guest,
        CRAWL_DIR=guest,
        DATA_DIR=guest,
        TMP_DIR="/tmp/abx",
        # Node/Bun use the inherited temporary directory without Python's
        # fallback when the host's macOS /var/folders path is absent in Linux.
        TMPDIR="/tmp",
        TMP="/tmp",
        TEMP="/tmp",
        ABXPKG_LIB_DIR="/opt/abx/lib",
        PYTHONPATH="/mnt/plugins",
        HOME="/home/user",
        PATH="/opt/abx/tools/abxpkg/bin:/opt/abx/bin:/opt/abx/lib/node/bin:/opt/abx/lib/env/bin:/usr/local/bin:/usr/bin:/bin",
        UV_TOOL_DIR="/opt/abx/tools",
        UV_TOOL_BIN_DIR="/opt/abx/bin",
        UV_PYTHON_INSTALL_DIR="/opt/abx/python",
    )
    job = str(uuid.uuid4())

    def forward(signum, _frame):
        with request("kill", {"id": job, "signal": signal.Signals(signum).name}):
            pass

    for signum in (signal.SIGINT, signal.SIGTERM):
        signal.signal(signum, forward)
    payload = {
        "id": job,
        "snapshot": str(snapshot),
        "file": "/mnt/plugins/" + str(hook.relative_to(plugins)),
        "args": sys.argv[2:],
        "cwd": guest + "/" + str(Path.cwd().relative_to(snapshot)),
        "env": env,
    }
    with request("run", payload) as response:
        for line in response:
            result = json.loads(line)
            for name, output in (
                ("stdout", sys.stdout.buffer),
                ("stderr", sys.stderr.buffer),
            ):
                if name in result:
                    output.write(base64.b64decode(result[name]))
                    output.flush()
            if result.get("error"):
                print(result["error"], file=sys.stderr)
            if "exitCode" in result:
                return (
                    result["exitCode"]
                    if result["exitCode"] is not None
                    else 128 + result.get("signal", 1)
                )
    raise RuntimeError("Unkernel disconnected without a hook exit status")


if __name__ == "__main__":
    sys.exit(main())

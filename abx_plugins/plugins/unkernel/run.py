#!/usr/bin/env -S abxpkg run --script --deps-from=./config.json:required_binaries python3
# /// script
# ///
"""Run the real abx-dl CLI once on a PTY in the snapshot VM."""

import argparse
import base64
import json
import os
from pathlib import Path
import signal
import sys
import urllib.error
import urllib.request
import uuid

from abx_plugins.plugins.base.utils import load_config


def endpoint():
    state = Path(os.environ["CRAWL_DIR"]) / ".abx-dl/unkernel/session.json"
    return json.loads(state.read_text())["endpoint"]


def request(route, data, *, timeout=None):
    try:
        return urllib.request.urlopen(
            urllib.request.Request(
                endpoint() + route,
                data=json.dumps(data).encode(),
                headers={"Content-Type": "application/json"},
            ),
            timeout=timeout,
        )
    except urllib.error.HTTPError as error:
        # Preserve the VM's actual startup failure in the normal hook log.
        raise RuntimeError(error.read().decode()) from error


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--url", required=True)
    parser.add_argument("--snapshot-id", required=True)
    parser.add_argument("--depth", default=0, type=int)
    args = parser.parse_args()
    snapshot = Path(os.environ["SNAP_DIR"]).resolve()
    personas = str(Path(os.environ["PERSONAS_DIR"]).resolve())
    guest = "/mnt/snapshot"
    config = load_config(
        Path(__file__).with_name("config.json"), hydrate_binaries=False
    )
    env = dict(os.environ)
    for key, value in json.loads(env.pop("UNKERNEL_CONFIG", "{}")).items():
        if key != "UNKERNEL_PLUGINS":
            env[key] = (
                json.dumps(value)
                if isinstance(value, (dict, list, bool))
                else str(value)
            )
    # Provider paths describe the host installation. The same hook resolves
    # its binaries from the image's existing abxpkg cache instead.
    for key in list(env):
        if key.endswith("_BINARY") or key in {
            "NODE_PATH",
            "NODE_MODULE_DIR",
            "NODE_MODULES_DIR",
            "PYTHONHOME",
            "PYTHONPATH",
            "VIRTUAL_ENV",
            "UV_PROJECT_ENVIRONMENT",
            "ABX_INSTALL_CACHE",
            "NO_COLOR",
        }:
            env.pop(key)
        elif key != "EXTRA_CONTEXT":
            env[key] = (
                env[key].replace(personas, "/mnt/persona").replace(str(snapshot), guest)
            )
    env.update(
        SNAP_DIR=guest,
        CRAWL_DIR=guest,
        DATA_DIR=guest,
        PERSONAS_DIR="/mnt/persona",
        CONFIG_DIR="/home/user/.config/abx",
        TMP_DIR="/tmp/abx",
        # Node/Bun use the inherited temporary directory without Python's
        # fallback when the host's macOS /var/folders path is absent in Linux.
        TMPDIR="/tmp",
        TMP="/tmp",
        TEMP="/tmp",
        ABXPKG_LIB_DIR="/opt/abx/lib",
        HOME="/home/user",
        PATH="/opt/abx/tools/abxpkg/bin:/opt/abx/bin:/opt/abx/lib/node/bin:/opt/abx/lib/env/bin:/usr/local/bin:/usr/bin:/bin",
        UV_TOOL_DIR="/opt/abx/tools",
        UV_TOOL_BIN_DIR="/opt/abx/bin",
        UV_PYTHON_INSTALL_DIR="/opt/abx/python",
        UNKERNEL_GUEST="1",
        UNKERNEL_PLUGINS=json.dumps(config.UNKERNEL_PLUGINS),
        TERM="xterm-256color",
        COLORTERM="truecolor",
    )
    job = str(uuid.uuid4())

    def forward(signum, _frame):
        with request(
            "kill", {"id": job, "signal": signal.Signals(signum).name}, timeout=5
        ):
            pass

    for signum in (signal.SIGINT, signal.SIGTERM):
        signal.signal(signum, forward)
    payload = {
        "id": job,
        "snapshot": str(snapshot),
        "file": "/opt/abx/bin/abx-dl",
        "args": [
            "--plugins=" + ",".join(config.UNKERNEL_PLUGINS),
            "--snapshot-id=" + args.snapshot_id,
            "--depth=" + str(args.depth),
            "--dir=" + guest,
            "--timeout=" + env.get("TIMEOUT", "120"),
            args.url,
        ],
        "cwd": guest,
        "env": env,
    }
    with request("run", payload) as response:
        for line in response:
            result = json.loads(line)
            for name in ("stdout", "stderr"):
                if name in result:
                    data = base64.b64decode(result[name])
                    # Use the runner's existing stderr sidecar, excluded from
                    # final artifact hashes while the terminal is still live.
                    sys.stderr.buffer.write(data)
                    sys.stderr.buffer.flush()
            if result.get("error"):
                print(result["error"], file=sys.stderr)
            if "exitCode" in result:
                print(
                    json.dumps(
                        {
                            "type": "ArchiveResult",
                            "snapshot_id": args.snapshot_id,
                            "plugin": "unkernel",
                            "status": "succeeded"
                            if result.get("exitCode") == 0
                            else "failed",
                            "output_str": f"abx-dl exit={result.get('exitCode')}",
                        },
                    ),
                    flush=True,
                )
                if result["exitCode"] is not None:
                    return result["exitCode"]
                # The SDK reports either a signal number or a POSIX name.
                signum = result.get("signal")
                if isinstance(signum, str):
                    signum = signal.Signals.__members__.get(signum)
                return 128 + (signum or 1)
    raise RuntimeError("Unkernel disconnected without a hook exit status")


if __name__ == "__main__":
    sys.exit(main())

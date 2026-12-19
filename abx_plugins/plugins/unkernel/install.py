"""Preinstall the existing manifests' native dependencies in the guest image."""

import json
from pathlib import Path

import abx_plugins

from abx_plugins.plugins.base.utils import load_config, load_required_binary

root = Path(abx_plugins.__file__).resolve().parent / "plugins"
names = json.loads((root / "unkernel/config.json").read_text())["properties"][
    "UNKERNEL_PLUGINS"
]["default"]
# Only these inherited dependencies are native. dom/chrome stay in the host
# browser; recursively installing every required_plugin would bake Chrome too.
for name in dict.fromkeys([*names, "claudecode", "opencode"]):
    path = root / name / "config.json"
    config = load_config(path, hydrate_binaries=False).model_dump()
    for record in json.loads(path.read_text()).get("required_binaries", []):
        print(f"Installing {name}: {record['name']}", flush=True)
        binary = load_required_binary(record, config=config, install=True)
        if not binary.loaded_abspath:
            raise RuntimeError(f"Could not install {name}: {record['name']}")

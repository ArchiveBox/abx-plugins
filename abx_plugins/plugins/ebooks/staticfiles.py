"""Include the reader in offline file previews."""

import json
from pathlib import Path

ROOT = Path(__file__).parent
ASSETS = json.loads((ROOT / "config.json").read_text())["static_assets"]["file-preview"]


def serve_static_asset_response(path, config, response_factory):
    if path in ASSETS:
        file = ROOT / "static" / path.removeprefix("_static/")
        return response_factory(
            file.read_bytes(),
            content_type="text/javascript" if file.suffix == ".js" else "text/plain",
        )

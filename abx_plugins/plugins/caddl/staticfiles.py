"""Present saved CAD files from any extractor using the local Three.js player."""

import json
from functools import lru_cache
from pathlib import Path


@lru_cache(maxsize=1)
def _manifest():
    return json.loads(Path(__file__).with_name("config.json").read_text())


def serve_static_asset_response(path, config, response_factory):
    if path not in _manifest()["static_assets"]["file-preview"]:
        return None
    asset = Path(__file__).parent / "static" / path.removeprefix("_static/")
    mime = "text/javascript" if asset.suffix == ".js" else "text/plain"
    return response_factory(asset.read_bytes(), content_type=mime)

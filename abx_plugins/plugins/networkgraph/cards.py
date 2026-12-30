"""Embed the installed renderer in isolated preview and offline documents."""

from base64 import b64encode
from functools import lru_cache
from pathlib import Path
import json

from .views import ASSET_HOSTS, ASSET_SUFFIXES, BOILERPLATE_PATHS, METADATA_DOMAINS


@lru_cache(maxsize=1)
def _embed_assets():
    # Snapshot origins and offline previews cannot fetch admin assets.
    static = Path(__file__).parent / "static"
    # Keep the worker and previews on the same layout code. Resolve the
    # module's one relative import here so offline documents need no server.
    vendor = b64encode((static / "vendor/layout.min.mjs").read_bytes()).decode("ascii")
    return {
        "styles": (static / "graph.css").read_text(),
        "quadtree": (static / "vendor/d3-quadtree.min.js").read_text(),
        "polygon": (static / "vendor/d3-polygon.min.js").read_text(),
        "solver": (static / "layout.mjs")
        .read_text()
        .replace(
            "./vendor/layout.min.mjs",
            "data:text/javascript;base64," + vendor,
        ),
        "zoom": (static / "zoom.js").read_text(),
        "embed": (static / "embed.js").read_text(),
    }


@lru_cache(maxsize=1)
def link_filters():
    return json.dumps(
        {
            "domains": sorted(METADATA_DOMAINS),
            "assets": sorted(ASSET_HOSTS),
            "paths": {name: sorted(paths) for name, paths in BOILERPLATE_PATHS.items()},
            "suffixes": ASSET_SUFFIXES,
        },
    )


def template_context(slot, context):
    if slot == "links":
        return {
            "links": (Path(__file__).parent / "static/card.js").read_text(),
            "filters": link_filters(),
        }
    return _embed_assets() if slot == "embed" else {}

"""Embed the installed renderer in isolated preview and offline documents."""

from functools import lru_cache
from pathlib import Path


@lru_cache(maxsize=1)
def _embed_assets():
    # Snapshot origins and offline previews cannot fetch admin assets.
    static = Path(__file__).parent / "static"
    return {
        "styles": (static / "graph.css").read_text(),
        "quadtree": (static / "vendor/d3-quadtree.min.js").read_text(),
        "zoom": (static / "zoom.js").read_text(),
        "embed": (static / "embed.js").read_text(),
    }


def template_context(slot, context):
    return _embed_assets() if slot == "embed" else {}

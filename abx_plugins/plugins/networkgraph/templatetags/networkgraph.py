"""Embed the installed renderer in isolated preview and offline documents."""

from functools import lru_cache
from pathlib import Path

from django import template
from django.utils.safestring import mark_safe

register = template.Library()
STATIC = Path(__file__).resolve().parents[1] / "static"


@register.simple_tag
@lru_cache(maxsize=1)
def networkgraph_script():
    # Use installed assets only. Preview documents run on snapshot origins
    # without access to authenticated admin scripts or a CDN.
    vendor = (STATIC / "vendor/d3-quadtree.min.js").read_text()
    zoom = (STATIC / "zoom.js").read_text()
    embed = (STATIC / "embed.js").read_text()
    return mark_safe(f"{vendor}\nfunction networkGraph(frame) {{\n{zoom}\n{embed}\n}}")


@register.simple_tag
@lru_cache(maxsize=1)
def networkgraph_styles():
    return mark_safe((STATIC / "graph.css").read_text())

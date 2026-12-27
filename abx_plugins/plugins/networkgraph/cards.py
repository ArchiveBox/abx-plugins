"""Embed the installed renderer in isolated preview and offline documents."""

from base64 import b64encode
from functools import lru_cache
from pathlib import Path


from .views import graph_url, is_boilerplate_url
from urllib.parse import urlsplit


def snapshot_detail_card(host, request, *, snapshot_id):
    from django.urls import reverse
    from django.utils.translation import gettext as _

    if not host.request_config(request).get("NETWORKGRAPH_ENABLED", True):
        return None

    def thumbnail():
        # Ask for actual crawl edges and saved links only when the card is
        # visible. Depth-zero captures can still have many outgoing URLs.
        neighbors = host.snapshot_relationships(
            request,
            snapshot_id=snapshot_id,
            limit=5,
        )
        if not neighbors or not neighbors["root"]:
            return ""
        saved = host.snapshot_outlinks(request, snapshot_id=snapshot_id)
        return graph_thumbnail(neighbors, saved)

    return {
        "path": reverse("networkgraph-index") + f"?snapshot={snapshot_id}",
        "title": _("Graph"),
        "output_group": "metadata",
        "thumbnail": thumbnail,
    }


def graph_thumbnail(neighbors, saved):
    from django.utils.html import format_html, format_html_join
    from django.utils.text import Truncator

    root = neighbors["root"]["url"]
    parent = neighbors["parent"]
    targets = [child["url"] for child in neighbors["children"]]
    # Show distinct destinations first, then fill spare rows with other
    # pages on the same site. Never invent edges for an isolated snapshot.
    seen = {graph_url(root)}
    domains = set()
    rows, extra = [], []

    # A page link is more useful here than a CDN asset or an origin hint.
    def page_link(url):
        target = graph_url(url)
        if not target:
            return False
        path = urlsplit(target).path.lower()
        return bool(path.strip("/")) and not path.endswith(
            (".jpg", ".jpeg", ".png", ".webp", ".gif", ".svg", ".avif"),
        )

    for url in [*targets, *sorted(saved, key=page_link, reverse=True)]:
        target = graph_url(url)
        if not target or target in seen or is_boilerplate_url(target):
            continue
        seen.add(target)
        parts = urlsplit(target)
        domain = (parts.hostname or "").removeprefix("www.")
        if domain in domains:
            extra.append(
                (target, parts.path + ("?" + parts.query if parts.query else "")),
            )
        else:
            domains.add(domain)
            rows.append((target, domain))
        if len(rows) == 5:
            break
    rows = (rows + extra)[:5]

    def label(url):
        if not graph_url(url):
            return Truncator(url).chars(16, truncate="…")
        return Truncator((urlsplit(url).hostname or "").removeprefix("www.")).chars(
            16,
            truncate="…",
        )

    links = format_html_join(
        "",
        '<g><title>{}</title><path d="M60 72 C101 72 94 {} 136 {}" stroke="#a6b7cd" fill="none" stroke-width="1.6"/>'
        '<circle cx="136" cy="{}" r="4" fill="#287c86"/><text x="146" y="{}">{}</text></g>',
        (
            (target, y, y, y, y + 4, Truncator(text).chars(18, truncate="…"))
            for index, (target, text) in enumerate(rows)
            for y in [72 + (2 * index - len(rows) + 1) * 14]
        ),
    )
    incoming = ""
    if parent and not is_boilerplate_url(root):
        incoming = format_html(
            '<g><title>{}</title><path d="M60 26V72" stroke="#a6b7cd" stroke-width="1.6"/>'
            '<circle cx="60" cy="26" r="4" fill="#5375ad"/><text x="60" y="16" text-anchor="middle">{}</text></g>',
            parent["url"],
            label(parent["url"]),
        )
    return format_html(
        '<svg viewBox="0 0 280 144" width="100%" height="100%" font-family="system-ui,sans-serif" '
        'font-size="11" fill="#273952" xmlns="http://www.w3.org/2000/svg">{}{}'
        '<g><title>{}</title><circle cx="60" cy="72" r="14" fill="#f7e3eb"/>'
        '<circle cx="60" cy="72" r="8" fill="#9e204c"/>'
        '<text x="60" y="112" font-weight="600" text-anchor="middle">{}</text></g></svg>',
        incoming,
        links,
        root,
        label(root),
    )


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


def template_context(slot, context):
    return _embed_assets() if slot == "embed" else {}

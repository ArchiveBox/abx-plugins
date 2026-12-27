"""Register Graph with the ArchiveBox admin and snapshot detail page."""

from functools import partial
from inspect import signature
import json
from pathlib import Path
import re
from urllib.parse import urlsplit
from uuid import UUID

from django.apps import AppConfig as DjangoAppConfig

from .views import catalog, graph_url, is_boilerplate_url, overview, page_references

ROOT = Path(__file__).parent


class AppConfig(DjangoAppConfig):
    name = "abx_plugins.plugins.networkgraph"
    label = "abx_networkgraph"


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


def get_urlpatterns(host):
    from django.urls import path

    return [
        path("admin/graph/", partial(view, host=host), name="networkgraph-index"),
        path(
            "admin/graph/data/",
            partial(view, host=host, data=True),
            name="networkgraph-data",
        ),
        path(
            "admin/graph/assets/<path:asset>",
            partial(view, host=host),
            name="networkgraph-asset",
        ),
    ]


def view(request, *, host, data=False, asset=None):
    from django.contrib.auth.views import redirect_to_login
    from django.http import Http404, HttpResponseForbidden, HttpResponseNotAllowed

    filtering = data and request.GET.get("scan") == "filter"
    if request.method != ("POST" if filtering else "GET"):
        return HttpResponseNotAllowed(["POST" if filtering else "GET"])
    user = host.authenticate(request)
    if not user or not user.is_authenticated:
        return redirect_to_login(request.get_full_path())
    # Older hosts only support admin-wide collection reads. Never expose
    # those reads to a member without the host's scoped viewer contract.
    if not user.is_active or not (
        host.can_view_snapshots(request)
        if hasattr(host, "can_view_snapshots")
        else user.is_superuser
    ):
        return HttpResponseForbidden()
    config = host.request_config(request)
    if not config.get("NETWORKGRAPH_ENABLED", True):
        raise Http404
    return graph_response(request, host=host, config=config, data=data, asset=asset)


def graph_response(request, *, host, config, data, asset):
    from django.core.exceptions import ValidationError
    from django.http import Http404, JsonResponse
    from django.shortcuts import render
    from django.views.static import serve

    if asset is not None:
        if asset not in {
            "vendor/d3-quadtree.min.js",
            "vendor/d3-polygon.min.js",
            "clusters.js",
            "links.js",
            "zoom.js",
            "explorer.js",
            "graph.mjs",
            "graph.css",
            "layout.mjs",
            "vendor/layout.min.mjs",
        }:
            raise Http404
        return serve(request, asset, document_root=str(ROOT / "static"))
    if len(request.META.get("QUERY_STRING", "")) > 4096:
        return JsonResponse({}, status=400)
    snapshot = request.GET.get("snapshot")
    if snapshot is not None:
        try:
            snapshot = UUID(snapshot).hex
        except ValueError:
            return JsonResponse({}, status=400)
    if not data:
        context = {
            **host.admin_context(request),
            "admin_url": host.route_urls(request)["admin"] + "/",
            "graph_snapshot": snapshot,
        }
        return render(request, "networkgraph/index.html", context)
    # Search membership can change between calls (streaming search, smart
    # folder edits). Never reuse a collection-wide response for a list URL.
    scan = request.GET.get("scan", "overview")
    try:
        if scan == "overview":
            result = overview(host, request)
            result["batch"] = min(
                32,
                max(1, int(config.get("NETWORKGRAPH_BATCH_SIZE", 8))),
            )
        elif scan == "filter":
            ids = (
                request.POST.get("ids", "").split(",")
                if request.POST.get("ids")
                else []
            )
            domains = (
                request.POST.get("domains", "").split(",")
                if request.POST.get("domains")
                else []
            )
            query = request.POST.get("q", "").strip()
            if (
                not query
                or len(ids) > 16384
                or len(domains) > 512
                or bool(ids) == bool(domains)
            ):
                raise ValueError
            if not hasattr(host, "collection_matches"):
                return JsonResponse({}, status=501)
            result = {
                "matches": host.collection_matches(
                    request,
                    query=query,
                    ids=ids,
                    domains=domains,
                ),
            }
        elif scan == "search":
            domain = request.GET.get("domain", "")
            if not re.fullmatch(r"[\w.-]{1,253}", domain):
                raise ValueError
            # The link operator finds recorded parents. A word also finds
            # indexed text on machines whose URL files are in remote storage.
            # Only the saved URLs from these candidates become graph edges.
            query = "linksto:" + json.dumps(domain)
            word = re.search(r"[a-z0-9]{3,}", domain.split(".")[0])
            if word and word[0] not in {"and", "not"}:
                query = f"{word[0]} OR {query}"
            if "query" not in signature(host.collection_records).parameters:
                return JsonResponse({"records": [], "available": False})
            result = catalog(host, request, query=query, limit=32)
        elif scan == "catalog":
            result = catalog(
                host,
                request,
                after=request.GET.get("after"),
                root=request.GET.get("root"),
                domain=request.GET.get("domain"),
                indexed=request.GET.get("indexed") == "1",
                connected=request.GET.get("connected") == "1",
            )
        elif scan == "references":
            ids = request.GET.getlist("id")
            if not 1 <= len(ids) <= 32:
                raise ValueError
            result = page_references(
                host,
                request,
                ids,
                request.GET.get("resolve") == "1",
                html=request.GET.get("html") == "1",
            )
        elif scan == "icons":
            result = host.domain_favicons(
                request,
                request.GET.getlist("domain"),
                # Normal badges share the cached domain icon with list views.
                # Keep explicit replay candidates available to existing clients.
                fallbacks=request.user.is_superuser
                and request.GET.get("fallbacks") != "0",
            )
        else:
            raise ValueError
    except (ValueError, ValidationError):
        return JsonResponse({}, status=400)
    return JsonResponse(result, headers={"Cache-Control": "private, no-store"})

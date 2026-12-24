"""Collection graph routes; capture and permission operations belong to the host."""

from collections import Counter
from concurrent.futures import ThreadPoolExecutor
import errno
from functools import partial
from hashlib import sha256
from itertools import batched, islice
import json
import os
from pathlib import Path
import re
import stat
from urllib.parse import urldefrag, urlsplit
from uuid import UUID

ROOT = Path(__file__).parent
METADATA_DOMAINS = frozenset(
    {
        "cloudflareinsights.com",
        "google-analytics.com",
        "googletagmanager.com",
        "ogp.me",
        "schema.org",
        "w.org",
        "w3.org",
    },
)
ASSET_HOSTS = frozenset(
    {
        "ajax.googleapis.com",
        "cdn.jsdelivr.net",
        "cdnjs.cloudflare.com",
        "code.jquery.com",
        "fonts.googleapis.com",
        "fonts.gstatic.com",
        "maxcdn.bootstrapcdn.com",
        "oss.maxcdn.com",
        "stackpath.bootstrapcdn.com",
        "unpkg.com",
    },
)
ASSET_SUFFIXES = (".css", ".js", ".mjs", ".woff", ".woff2", ".ttf", ".eot")
BOILERPLATE_PATHS = {
    "gmpg.org": {"/xfn/1", "/xfn/11"},
    "getbootstrap.com": {""},
    "reddit.com": {"/submit"},
    "facebook.com": {"/sharer", "/sharer/sharer.php"},
    "linkedin.com": {"/sharing/share-offsite", "/shareArticle"},
    "x.com": {"/intent/tweet", "/intent/post", "/share"},
    "twitter.com": {"/intent/tweet", "/intent/post", "/share"},
    "disqus.com": {
        "",
        "/privacy-policy",
        "/data-sharing-settings",
        "/home",
        "/home/notifications",
    },
    "docs.disqus.com": {"/help/83", "/kb/terms-and-policies"},
    "help.disqus.com": {"/customer/portal/articles/466260-terms-of-service"},
}
CC_REFERENCE = re.compile(
    r"^/(?:licenses/[^/]+|publicdomain/(?:zero|mark))/\d+(?:\.\d+)+(?:/|$)",
)


def is_boilerplate_url(url):
    if not url:
        return False
    try:
        parts = urlsplit(url)
        hostname = (parts.hostname or "").rstrip(".").removeprefix("www.")
    except ValueError:
        return False
    path = parts.path.rstrip("/")
    # Snapshot links carry full URLs and bypass the collection's domain filter.
    if any(
        hostname == domain or hostname.endswith("." + domain)
        for domain in METADATA_DOMAINS
    ):
        return True
    if hostname in ASSET_HOSTS or path.lower().endswith(ASSET_SUFFIXES):
        return True
    if path in BOILERPLATE_PATHS.get(hostname, ()):
        return True
    if hostname == "creativecommons.org":
        return path == "/ns" or bool(CC_REFERENCE.match(path))
    if hostname == "i.creativecommons.org":
        return path.startswith("/l/")
    if hostname == "disqus.com" or hostname.endswith(".disqus.com"):
        return path == "/embed" or path.startswith("/embed/")
    return hostname == "disquscdn.com" or hostname.endswith(".disquscdn.com")


def target_domains(host, request, urls):
    group = getattr(host, "group_snapshot_urls", None) or host.resolve_snapshot_urls
    return group(request, urls)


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
        saved = (
            host.snapshot_outlinks(request, snapshot_id=snapshot_id)
            if hasattr(host, "snapshot_outlinks")
            else ()
        )
        return graph_thumbnail(neighbors, saved)

    return {
        "path": reverse("networkgraph-index") + f"?snapshot={snapshot_id}",
        "title": _("Graph"),
        "output_group": "metadata",
        "thumbnail": thumbnail if hasattr(host, "snapshot_outlinks") else thumbnail(),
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
    if parent:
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
    from django.core import signing
    from django.core.cache import cache
    from django.http import (
        Http404,
        HttpResponse,
        HttpResponseForbidden,
        HttpResponseNotAllowed,
        JsonResponse,
        StreamingHttpResponse,
    )
    from django.template import engines
    from django.views.static import serve

    if request.method != "GET":
        return HttpResponseNotAllowed(["GET"])
    user = host.authenticate(request)
    if not user or not user.is_authenticated:
        return redirect_to_login(request.get_full_path())
    if not user.is_active or not user.is_superuser:
        return HttpResponseForbidden()
    config = host.request_config(request)
    if not config.get("NETWORKGRAPH_ENABLED", True):
        raise Http404
    if asset is not None:
        if asset not in {
            "graph.mjs",
            "snapshot.mjs",
            "graph.css",
            "rank.js",
            "vendor/3d-force-graph.min.js",
            "vendor/three.core.js",
            "vendor/graphology.umd.min.js",
            "vendor/graphology-library.min.js",
            "vendor/d3-binarytree.min.js",
            "vendor/d3-quadtree.min.js",
            "vendor/d3-octree.min.js",
            "vendor/d3-dispatch.min.js",
            "vendor/d3-timer.min.js",
            "vendor/d3-force-3d.min.js",
        }:
            raise Http404
        return serve(request, asset, document_root=str(ROOT / "static"))
    batch = max(1, min(32, int(config.get("NETWORKGRAPH_BATCH_SIZE", 8))))
    if len(request.META.get("QUERY_STRING", "")) > 4096:
        return JsonResponse({}, status=400)
    snapshot = request.GET.get("snapshot")
    if snapshot is not None:
        try:
            snapshot = str(UUID(snapshot))
        except ValueError:
            return JsonResponse({}, status=400)
        if not hasattr(host, "snapshot_neighborhood_records"):
            raise Http404
        if data:
            from asgiref.sync import sync_to_async
            from django.core.handlers.asgi import ASGIRequest

            records = host.snapshot_neighborhood_records(request, ids=(snapshot,))
            if not records or not graph_url(records[0]["url"]):
                raise Http404
            frames = (
                json.dumps(frame, separators=(",", ":")) + "\n"
                for frame in snapshot_neighborhood(host, request, records[0])
            )

            async def async_frames():
                read = sync_to_async(next)
                while (frame := await read(frames, None)) is not None:
                    yield frame

            return StreamingHttpResponse(
                async_frames() if isinstance(request, ASGIRequest) else frames,
                content_type="application/x-ndjson",
                headers={
                    "Cache-Control": "private, no-store",
                    "X-Accel-Buffering": "no",
                },
            )
    if not data:
        context = {
            **host.admin_context(request),
            "admin_url": host.route_urls(request)["admin"] + "/",
            "graph_snapshot": snapshot,
        }
        return HttpResponse(
            engines["django"]
            .from_string((ROOT / "templates/index.html").read_text())
            .render(context, request),
        )
    key = (
        "collection-graph:v6:"
        + sha256(
            f"{config['DATA_DIR']}:{batch}:{request.GET.urlencode()}".encode(),
        ).hexdigest()
    )
    result = cache.get(key)
    if result is None:
        try:
            if request.GET.get("scan") == "links":
                result = outlink_page(
                    host,
                    request,
                    request.GET.get("after") or None,
                    batch,
                )
            elif request.GET.get("scan") == "1":
                result = collection_page(
                    host,
                    request,
                    request.GET.get("after") or None,
                )
            elif domain := request.GET.get("domain"):
                if len(domain) > 253:
                    raise ValueError
                after = request.GET.get("after") or None
                result = neighbors(host, request, domain, after, batch)
            else:
                cursor = (
                    signing.loads(
                        request.GET["cursor"],
                        salt="domain-page",
                        max_age=3600,
                    )
                    if request.GET.get("cursor")
                    else None
                )
                result = host.domain_records(request, cursor=cursor, limit=batch)
                if result["cursor"] is not None:
                    result["cursor"] = signing.dumps(
                        result["cursor"],
                        salt="domain-page",
                        compress=True,
                    )
        except (ValueError, signing.BadSignature):
            return JsonResponse({}, status=400)
        # These domains predominantly appear as document namespace references.
        if "nodes" in result:
            result["nodes"] = [
                node for node in result["nodes"] if node["id"] not in METADATA_DOMAINS
            ]
        if "links" in result:
            result["links"] = [
                edge
                for edge in result["links"]
                if not METADATA_DOMAINS.intersection((edge["source"], edge["target"]))
            ]
        cache.set(key, result, timeout=30)
    return JsonResponse(result, headers={"Cache-Control": "private, no-store"})


def iter_saved_targets(record, *, default_paths, max_line=None):
    if saved_files := record.get("saved_url_outputs"):
        directory, paths = saved_files()
    else:
        directory, paths = record["output_dir"], record.get("paths", default_paths)
    root = Path(directory)
    for relative in paths:
        try:
            with open(
                root / relative,
                "rb",
                opener=lambda path, flags: os.open(
                    path,
                    flags | os.O_NOFOLLOW | os.O_NONBLOCK,
                ),
            ) as stream:
                if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                    continue
                while line := stream.readline(max_line or -1):
                    if max_line and len(line) == max_line and not line.endswith(b"\n"):
                        while line and not line.endswith(b"\n"):
                            line = stream.readline(max_line)
                        continue
                    try:
                        item = json.loads(line)
                    except (ValueError, UnicodeError):
                        continue
                    url = item.get("url") if isinstance(item, dict) else None
                    if (
                        isinstance(url, str)
                        and len(url) <= 8192
                        and not is_boilerplate_url(url)
                    ):
                        yield url
        except (FileNotFoundError, NotADirectoryError, IsADirectoryError):
            continue
        except OSError as error:
            if error.errno != errno.ELOOP:
                raise


def saved_targets(record, *, default_paths):
    return set(iter_saved_targets(record, default_paths=default_paths))


def graph_url(url):
    if not isinstance(url, str) or len(url) > 8192:
        return None
    try:
        parts = urlsplit(url)
        if parts.scheme in {"http", "https"} and parts.hostname:
            return urldefrag(url).url
    except ValueError:
        pass
    return None


def snapshot_neighborhood(host, request, root_capture):
    root = graph_url(root_capture["url"])
    captures = {root: root_capture}
    positions = {root: 0}
    edges = set()
    sampled_domains = set()
    backlinks = {}
    looked_up = {root}
    remote_budget = 16

    checked_icons = set()

    def frame(urls, links, same_domain=False):
        # Apply the collection's public suffix rules without changing which
        # URLs enter the BFS frontier. Only look up each site's saved icon once.
        domains = target_domains(host, request, list(urls))
        icons = {}
        if len(checked_icons) < 30:
            pending = [
                d for d in dict.fromkeys(domains.values()) if d not in checked_icons
            ]
            pending = pending[: 30 - len(checked_icons)]
            if pending:
                checked_icons.update(pending)
                icons = host.domain_favicons(
                    request,
                    pending,
                    preferred={
                        domains[url]: captures[url]["id"]
                        for url in urls
                        if url in captures and url in domains
                    },
                )
        return {
            "nodes": [
                {
                    "id": url,
                    "column": positions[url],
                    "count": int(url in captures),
                    "domain": domains.get(url),
                    "favicon": icons.get(domains.get(url)),
                }
                for url in urls
            ],
            "links": [
                {
                    "source": source,
                    "target": target,
                    "value": 1,
                    **({"same_domain": True} if same_domain else {}),
                }
                for source, target in links
            ],
            "captures": [
                {
                    **{
                        key: captures[url][key]
                        for key in (
                            "id",
                            "url",
                            "title",
                            "status",
                            "size",
                            "created",
                            "downloaded",
                        )
                    },
                    "domain": url,
                }
                for url in urls
                if url in captures
            ],
        }

    def neighbors(source):
        nonlocal remote_budget
        record = captures.get(source)
        if record:
            for parent in record.get("parents", ()):
                yield parent["url"], parent["id"], -1
            for child in record.get("children", ()):
                yield child["url"], child["id"], 1
            local = False
            for url in iter_saved_targets(record, default_paths=(), max_line=65536):
                local = True
                yield url, None, 1
            # Peer captures may have only published outputs. Keep the number
            # of remote reads bounded across the traversal, including misses.
            if (
                not local
                and remote_budget
                and (remote := record.get("remote_outlinks"))
            ):
                remote_budget -= 1
                for url in remote():
                    yield url, None, 1
        if source == root:
            # No reverse index exists for saved links. Sample one recent page
            # once, matching every subsequent frontier against the same URLs.
            for record in host.outlink_records(request, limit=32)["records"]:
                candidate = graph_url(record["url"])
                if not candidate or candidate == root or is_boilerplate_url(candidate):
                    continue
                targets = iter_saved_targets(record, default_paths=(), max_line=65536)
                for url in islice(targets, 512):
                    if target := graph_url(url):
                        backlinks.setdefault(target, set()).add(
                            (candidate, record["id"]),
                        )
        for url, pk in backlinks.get(source, ()):
            yield url, pk, -1

    def discover(frontier, depth, following):
        for source in frontier:
            for url, capture_id, direction in neighbors(source):
                target = graph_url(url)
                if (
                    not target
                    or target == source
                    or (target != root and is_boilerplate_url(target))
                ):
                    continue
                edge = (target, source) if direction == -1 else (source, target)
                if edge in edges:
                    continue
                edges.add(edge)
                if target not in positions:
                    positions[target] = direction * depth
                    following.append(target)
                yield target, capture_id, edge

    def related(frontier, depth, following):
        # When exact captures run out, try the most common hosts just once.
        # Use separate, undirected edges so proximity never invents a hyperlink.
        sources = {}
        counts = Counter()
        for url in frontier:
            domain = urlsplit(url).hostname
            if (
                domain
                and domain not in sampled_domains
                and re.fullmatch(r"[\w.-]+", domain)
            ):
                sources.setdefault(domain, url)
                counts[domain] += 1
        for domain, _ in counts.most_common(4):
            sampled_domains.add(domain)
            try:
                page = host.snapshot_records(
                    request,
                    domain=domain,
                    after=None,
                    limit=32,
                )
            except ValueError:
                continue
            # A new crawl can put many empty rows ahead of saved pages.
            candidates = sorted(
                page["records"],
                key=lambda row: bool(row["paths"] or row["size"]),
                reverse=True,
            )
            for record in candidates[:6]:
                target = graph_url(record["url"])
                if not target or target in positions or is_boilerplate_url(target):
                    continue
                positions[target] = depth
                following.append(target)
                edge = (sources[domain], target)
                yield target, record["id"], edge

    def resolve(chunk, same_domain=False):
        ids = tuple(
            dict.fromkeys(
                capture_id
                for target, capture_id, _ in chunk
                if capture_id and target not in captures
            ),
        )
        urls = tuple(
            dict.fromkeys(
                target
                for target, capture_id, _ in chunk
                if not capture_id and target not in looked_up and target not in captures
            ),
        )
        looked_up.update(urls)
        if ids or urls:
            for record in host.snapshot_neighborhood_records(
                request,
                ids=ids,
                urls=urls,
            ):
                if url := graph_url(record["url"]):
                    captures.setdefault(url, record)
        return frame(
            dict.fromkeys(target for target, _, _ in chunk),
            [edge for _, _, edge in chunk],
            same_domain,
        )

    yield frame((root,), ())
    frontier = [root]
    remaining = 8192
    for depth in range(1, 4):
        following = []
        # Resolve each small batch before advancing the frontier. A URL can
        # have multiple parents, but only its shortest path schedules a read.
        # A depth limit alone doesn't protect the renderer from huge fanouts.
        for chunk in batched(
            islice(discover(frontier, depth, following), remaining),
            16,
        ):
            yield resolve(chunk)
            remaining -= len(chunk)
            if not remaining:
                return
        if not any(url in captures for url in following):
            for chunk in batched(
                islice(related(frontier, depth, following), remaining),
                16,
            ):
                yield resolve(chunk, same_domain=True)
                remaining -= len(chunk)
                if not remaining:
                    return
        if not following:
            return
        frontier = following


def saved_domain_targets(host, request, records, default_paths):
    with ThreadPoolExecutor(max_workers=4) as executor:
        url_sets = list(
            executor.map(partial(saved_targets, default_paths=default_paths), records),
        )
    candidates = sorted(set().union(*url_sets))
    domains = {}
    for start in range(0, len(candidates), 256):
        domains.update(
            target_domains(host, request, candidates[start : start + 256]),
        )
    return [{domains[url] for url in urls if url in domains} for urls in url_sets]


def neighbors(host, request, domain, after, batch):
    page = host.snapshot_records(request, domain=domain, after=after, limit=batch)
    edges = Counter()
    nodes = set()
    captures = [
        record
        for record in page["records"]
        if record["domain"] and not is_boilerplate_url(record["url"])
    ]
    saved = saved_domain_targets(
        host,
        request,
        captures,
        ("parse_dom_outlinks/urls.jsonl",),
    )
    for record, targets in zip(captures, saved, strict=True):
        source = record["domain"]
        nodes.add(source)
        targets.update(
            {
                target
                for target, url in record["child_links"]
                if not is_boilerplate_url(url)
            }
            if "child_links" in record
            else set(record["children"]),
        )
        for target in targets:
            if target and target != source:
                edges[source, target] += 1
                nodes.add(target)
        parent = record["parent"]
        if (
            parent
            and parent != source
            and not is_boilerplate_url(record.get("parent_url"))
        ):
            edges[parent, source] += 1
            nodes.add(parent)
    return {
        "nodes": [
            {"id": name, "scope": f"*.{name}" if ":" not in name else name}
            for name in sorted(nodes)
        ],
        "links": [
            {"source": source, "target": target, "value": count}
            for (source, target), count in edges.items()
        ],
        "cursor": page["cursor"],
        "sampled": len(page["records"]),
        "captures": [
            {
                key: record[key]
                for key in (
                    "id",
                    "url",
                    "domain",
                    "title",
                    "status",
                    "size",
                    "created",
                    "downloaded",
                )
            }
            for record in captures
        ],
    }


def collection_page(host, request, after):
    page = host.collection_records(request, after=after, limit=512)
    nodes = {}
    edges = Counter()
    for record in page["records"]:
        domain = record["domain"]
        if not domain or is_boilerplate_url(record.get("url")):
            continue
        node = nodes.setdefault(
            domain,
            {
                "id": domain,
                "scope": record.get("scope", f"*.{domain}"),
                "count": 0,
                "size": 0,
                "favicon": "",
            },
        )
        node["count"] += 1
        node["size"] += record["size"]
        if record["favicon"]:
            node["favicon"] = record["favicon"]
        parent = record["parent"]
        if (
            parent
            and parent != domain
            and not is_boilerplate_url(record.get("parent_url"))
        ):
            edges[parent, domain] += 1
    return {
        "nodes": list(nodes.values()),
        "links": [
            {"source": source, "target": target, "value": count}
            for (source, target), count in edges.items()
        ],
        "sampled": len(page["records"]),
        "cursor": page["cursor"],
    }


def outlink_page(host, request, after, batch):
    page = host.outlink_records(request, after=after, limit=batch)
    records = [
        record
        for record in page["records"]
        if record["domain"] and not is_boilerplate_url(record.get("url"))
    ]
    saved = saved_domain_targets(host, request, records, page["paths"])
    edges = Counter()
    for record, targets in zip(records, saved, strict=True):
        source = record["domain"]
        for domain in targets:
            if domain and source != domain:
                edges[source, domain] += 1
    return {
        "links": [
            {"source": source, "target": target, "value": count}
            for (source, target), count in edges.items()
        ],
        "sampled": len(page["records"]),
        "cursor": page["cursor"],
    }

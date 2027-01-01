"""Register Graph with the ArchiveBox admin and snapshot detail page."""

import errno
import json
import os
import re
import stat
from collections import Counter, defaultdict
from html.parser import HTMLParser
from inspect import signature
from itertools import batched, groupby
from pathlib import Path
from urllib.parse import urldefrag, urljoin, urlsplit
from uuid import UUID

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


def overview(host, request):
    # An older host can only supply domain pairs. On current hosts, filter
    # the destination before paths are collapsed and source votes divided.
    filters = (
        {"exclude_url": is_boilerplate_url}
        if "exclude_url" in signature(host.domain_records).parameters
        else {}
    )
    domains, pairs = host.domain_records(request, **filters)
    nodes = {}
    total = 0
    for name, pattern, n in domains:
        total += n
        if not name:
            name = pattern = "(no domain)"
        if name in METADATA_DOMAINS:
            continue
        node = nodes.setdefault(
            name,
            {"id": name, "scope": pattern, "count": 0, "hosts": 0},
        )
        node["count"] += n
        node["hosts"] += 1
    counts = Counter()
    weights = defaultdict(float)
    # Each source URL casts one vote across its distinct target domains.
    # Recaptures and boilerplate must not amplify or dilute those votes.
    for _, group in groupby(pairs, key=lambda row: row[0]):
        targets = {(a, b) for _, a, b in group if a != b and a in nodes and b in nodes}
        for edge in targets:
            counts[edge] += 1
            weights[edge] += 1 / len(targets)
    return {
        "sampled": total,
        "nodes": list(nodes.values()),
        "links": [
            {"source": a, "target": b, "value": n, "strength": weights[a, b]}
            for (a, b), n in counts.items()
        ],
    }


def redirect_target(original, results):
    # Historical redirect hooks wrote navigation JSON to stdout. Only
    # a confirmed redirect from this exact URL joins two URL families.
    for output, log in results:
        values = [output]
        for line in (log or "").splitlines():
            if line.startswith("{"):
                try:
                    values.append(json.loads(line))
                except ValueError:
                    continue
        for value in values:
            if (
                isinstance(value, dict)
                and value.get("is_redirect")
                and value.get("original_url") == original
            ):
                if target := graph_url(value.get("final_url")):
                    return target
    return None


def catalog(host, request, **filters):
    # The host reads link and redirect metadata for every row. Keep the
    # first site window small so broad domains become interactive promptly.
    if filters.get("domain") is not None:
        filters["limit"] = 256 if filters.get("after") else 64
    elif "after" in filters and not filters.get("root"):
        filters["limit"] = 128
    if filters.get("domain") == "(no domain)":
        filters["domain"] = ""
    page = host.collection_records(
        request,
        url_plugins=("parse_dom_outlinks", "parse_txt_urls"),
        outputs=("redirects",),
        **filters,
    )
    for row in page["records"]:
        # Lazy catalog pages must not put a suppressed crawl edge back
        # when a domain opens. The capture itself remains addressable.
        if row["parent"] and is_boilerplate_url(row["url"]):
            row["parent"] = None
        outputs = row.pop("outputs")
        row["final"] = redirect_target(row["url"], outputs.get("redirects", ()))
        row["indexed"] = row.pop("has_urls")
    return page


class SavedAnchors(HTMLParser):
    """Read hyperlinks without running captured scripts or loading external resources."""

    def __init__(self):
        super().__init__()
        self.base = None
        self.hrefs = {}

    def handle_starttag(self, tag, attrs):
        if tag not in {"a", "area", "base"}:
            return
        href = (dict(attrs).get("href") or "").strip()
        if not href or href.startswith("#") or len(href) > 8192:
            return
        if tag == "base":
            if self.base is None:
                self.base = href
        elif len(self.hrefs) < 2048:
            self.hrefs[href] = None

    def links(self, html, url):
        # A bounded read may end mid-tag. Only accept complete start tags.
        try:
            self.feed(html.decode("utf-8", errors="replace"))
        except (ValueError, AssertionError):
            pass
        try:
            base = graph_url(urljoin(url, self.base or "")) or url
        except ValueError:
            base = url
        for href in self.hrefs:
            try:
                target = graph_url(urljoin(base, href))
            except ValueError:
                continue
            if target and target != graph_url(url) and not is_boilerplate_url(target):
                yield target


def page_references(host, request, ids, resolve, html=False):
    """Keep source IDs and extraction methods for arrows, URL matching and clustering."""
    page = host.outlink_records(request, ids=ids)
    sources = {}
    targets = set()
    for record in page:
        pairs = set(record.get("remote", ()))
        for path in record["paths"]:
            method = Path(path).parent.name
            for url in iter_saved_targets(record["output_dir"], path):
                pairs.add((url, method))
        links = {}
        original = graph_url(record["url"])
        for url, method in sorted(pairs):
            target = graph_url(url)
            if not target or target == original or is_boilerplate_url(target):
                continue
            if (
                method == "parse_dom_outlinks"
                or target not in links
                or (
                    method == "parse_txt_urls" and links[target] != "parse_dom_outlinks"
                )
            ):
                links[target] = method
        targets.update(links)
        sources[record["id"]] = links
    # Never scan a library's HTML in the background. On drill-down, older
    # snapshots may only have source-text matches, or no URL manifest at all.
    # Keep the saved path so exports distinguish these anchors from hook output.
    files = {}
    if html and hasattr(host, "snapshot_output_files"):
        missing = [
            pk
            for pk, links in sources.items()
            if "parse_dom_outlinks" not in links.values()
        ]
        if missing:
            files = host.snapshot_output_files(
                request,
                ids=missing,
                paths=(
                    "dom/output.html",
                    "output.html",
                    "singlefile/singlefile.html",
                    "singlefile.html",
                ),
            )
        for record in page:
            pk = record["id"]
            if pk not in files:
                continue
            path, data = files[pk]
            for target in SavedAnchors().links(data, record["url"]):
                sources[pk][target] = path
                targets.add(target)
    domains = {}
    for chunk in batched(sorted(targets), 256):
        domains.update(host.group_snapshot_urls(request, list(chunk)))
    # A direct snapshot can open before the collection's first batch. Resolve
    # destinations in SQL now so these links already have their archive status.
    matches = []
    if resolve and len(ids) == 1:
        for chunk in batched(sorted(targets), 512):
            matches.extend(catalog(host, request, urls=chunk)["records"])
    return {
        "unavailable": [
            record["id"]
            for record in page
            if not record["paths"]
            and not record.get("remote")
            and record["id"] not in files
        ],
        "records": matches,
        "sources": {
            pk: [[url, domains.get(url), method] for url, method in links.items()]
            for pk, links in sources.items()
        },
    }


def iter_saved_targets(directory, relative):
    """Stream a regular URL output without following symlinks or reading huge lines."""
    max_line = 65536
    root = Path(directory)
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
                return
            while line := stream.readline(max_line):
                if len(line) == max_line and not line.endswith(b"\n"):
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
        return
    except OSError as error:
        if error.errno != errno.ELOOP:
            raise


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


ROOT = Path(__file__).parent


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

"""Bandwidth reports and the shared Domain Rate Limits editor."""

from collections import Counter, defaultdict
from datetime import timedelta
from pathlib import Path

from django import http
from django.contrib.auth.views import redirect_to_login
from django.core.cache import caches
from django.core.exceptions import ValidationError
from django.core.validators import URLValidator
from django.template import engines
from django.utils.timezone import now
from django.views.static import serve

from .limits import SCOPES, TRANSFER_SCOPES, get_transfer_limits

ROOT = Path(__file__).parent
RANGES = {"30m": 1800, "1h": 3600, "24h": 86400, "1w": 604800}
RANGES.update({"1mo": 2592000, "3mo": 7776000, "1y": 31536000, "all": 0})
DOWNLOADERS = (
    "wget",
    "archivewebpage",
    "responses",
    "ytdlp",
    "gallerydl",
    "git",
    "papersdl",
    "forumdl",
)
METRICS = dict(
    bytes="Estimated transfer",
    disk="Disk",
    hits="Requests",
    snapshots="Snapshots",
)


def save(post, prior, storage):
    domains = [d.strip().lower().rstrip(".") for d in post.getlist("domain")]
    limits = {}
    validate = URLValidator()
    for d in domains:
        if not d or d in limits or any(c in d for c in "/@?#"):
            raise ValueError
        if d not in ("*", storage) and d not in prior:
            validate("https://" + d)
        # Editing requests must preserve limits for disconnected storage.
        limits[d] = {k: v for k, v in prior.get(d, {}).items() if k in TRANSFER_SCOPES}
    for scope in (*SCOPES, *TRANSFER_SCOPES):
        targets = domains if scope in SCOPES else (("*", storage) if storage else ())
        for d, value in zip(targets, post.getlist(scope), strict=True):
            if value.isdecimal():
                limits[d][scope] = int(value)
            elif value:
                raise ValueError
            else:
                limits[d].pop(scope, None)
    limits["*"].setdefault("min:iface__ip_public", 0)
    return {d: v for d, v in limits.items() if v}


def view(request, *, host, data=False, asset=None):
    user = host.authenticate(request)
    if not user or not user.is_authenticated:
        return redirect_to_login(request.get_full_path())
    if not user.is_active or not user.is_superuser:
        return http.HttpResponseForbidden()
    config = host.request_config(request)
    if not config.get("BANDWIDTH_ENABLED", True):
        raise http.Http404
    if request.method != "GET" and (data or asset or request.method != "POST"):
        return http.HttpResponseNotAllowed(["GET"])
    if asset:
        if asset not in ("bandwidth.css", "bandwidth.mjs"):
            raise http.Http404
        return serve(request, asset, document_root=str(ROOT / "static"))
    query = request.GET
    period = query.get("range", "24h")
    if period not in RANGES:
        return http.HttpResponseBadRequest()
    storage = host.storage_domain(request)
    rules = config["BANDWIDTH_PER_DOMAIN"]
    if request.method == "POST":
        try:
            rules = save(request.POST, rules, storage)
        except (KeyError, ValueError, ValidationError):
            return http.HttpResponseBadRequest("Invalid domain or limit.")
        host.save_plugin_config(request, "bandwidth", {"BANDWIDTH_PER_DOMAIN": rules})
        return http.HttpResponseRedirect(f"?tab=limits&range={period}&saved=1")
    private = {"Cache-Control": "private, no-store"}
    if data:
        source = query.get("source", "downloads")
        if source in ("downloads", "storage"):
            import psutil

            limits = get_transfer_limits(config, storage)
            result: dict = limits.sample() if limits else {}
            if source == "downloads":
                hooks = host.process_records(request)
                net = psutil.net_io_counters(pernic=True) if hooks else {}
                live = []
                for k in hooks.keys() & net.keys():
                    v = net[k]
                    live.append(dict(id=k, rx=v.bytes_recv, tx=v.bytes_sent))
                result = dict(storage=result, running=sum(hooks.values()))
                result["interfaces"] = live
        elif source in ("transfers", "plugins", "disk", "starts", "links"):
            result = history(host, request, source, period)
        else:
            return http.HttpResponseBadRequest()
        return http.JsonResponse(result, headers=private)

    def render(file):
        template = (ROOT / "templates" / file).read_text()
        return engines["django"].from_string(template).render(ctx, request)

    ctx: dict = dict(period=period, ranges=RANGES, seconds=RANGES[period])
    metric = query.get("metric", "bytes")
    if metric not in METRICS:
        return http.HttpResponseBadRequest()
    ctx.update(
        metric=metric,
        metrics=METRICS,
        title="Bytes" if metric == "bytes" else METRICS[metric],
    )
    ctx["columns"] = ("crawls", "plugins", "sites")
    if query.get("tab") == "limits":
        embedded = query.get("embedded") == "1"
        selected = query.get("domain")
        # Use the Machine form's own values, including any unsaved edits.
        values = {"*": {}} if embedded else {"*": {}, **rules}
        for d in (storage, selected):
            if d:
                values.setdefault(d, {})

        def row(d, scopes):
            rule = values.get(d, {})
            return d, [(k, label, rule.get(k, "")) for k, label in scopes.items()]

        ctx.update(
            storage=storage,
            embedded=embedded,
            selected=selected,
            saved=query.get("saved"),
            rules=[row(d, SCOPES) for d in (*values, "")],
            transfers=[row(d, TRANSFER_SCOPES) for d in ("*", storage) if storage],
        )
        ctx["editor"] = render("limits.html")
        if embedded:
            return http.HttpResponse(ctx["editor"], headers=private)
    ctx.update(host.admin_context(request))
    return http.HttpResponse(render("index.html"), headers=private)


def history(host, request, source, period):
    seconds = RANGES[period]
    since = now() - timedelta(seconds=seconds) if seconds else None
    kind, key = request.GET.get("kind"), request.GET.get("id")
    group = "disk" if source == "links" else source
    if source == "links" and request.GET.get("metric") == "bytes":
        group = "transfers"
    elif source == "links" and kind == "plugins" and key:
        return dict(host.archive_result_sizes(request, since, source, (key,)))
    # Cache the rendered groups briefly so changing tabs can reuse the query.
    cache_key = f"bandwidth:{group}:{period}"
    cache = caches["progress"]

    if (result := cache.get(cache_key)) is None:
        plugins = DOWNLOADERS if group == "transfers" else ()
        rows = host.archive_result_sizes(request, since, group, plugins)
        width = max(60, seconds // 96) if seconds else 3600
        result = summarize(group, rows, width)
        cache.set(cache_key, result, 30 if 0 < seconds <= 86400 else 300)
    if source == "links":
        return result["links"].get((kind, key), {})
    return result[source] if group != "plugins" else result


def summarize(group, rows, width) -> dict:
    if group == "plugins":
        return {"plugins": {k: dict(disk=b, snapshots=n) for k, b, n in rows}}
    if group == "starts":
        counts = Counter()
        peaks = defaultdict(lambda: [None, 0, None, 0])
        for _, _, domain, _, _, stamp, hits, ip in rows:
            # The editor estimates peaks in fixed UTC minutes and days. Only
            # admission needs a rolling window, so no per-site timeline is kept.
            if domain:
                peak = peaks[domain]
                for i, network in enumerate((ip, None)):
                    if not i and not ip:
                        continue
                    for j, span in ((i, 60), (i + 2, 86400)):
                        bucket = domain, network, span, stamp // span
                        counts[bucket] += hits
                        peak[j] = max(peak[j] or 0, counts[bucket])
        return dict(starts=dict(peaks))
    links = defaultdict(dict)
    if group == "transfers":
        tables = ("crawls", "sites", "plugins", "events")
        totals = {k: defaultdict(Counter) for k in tables}
        for pk, crawl, domain, url, label, stamp, sizes in rows:
            # Both record the same browser load. Prefer the response bodies
            # and use the web archive only when no responses were saved.
            if sizes["responses"]:
                del sizes["archivewebpage"]
            size = sum(n for n in sizes.values() if n)
            totals["events"][int(stamp // width) * width]["bytes"] += size
            totals["crawls"][crawl].setdefault("name", label or url)
            entries = [("crawls", crawl, size), ("sites", domain, size)]
            entries.extend(("plugins", k, n) for k, n in sizes.items() if n)
            for kind, key, amount in entries:
                totals[kind][key]["bandwidth"] += amount
                if len(links[kind, key]) < 20:
                    links[kind, key][pk] = url
        return dict(transfers=totals, links=links)
    events, sites, crawls = (defaultdict(Counter) for _ in range(3))
    for pk, crawl, domain, url, label, stamp, size, hits in rows:
        event = events[int(stamp // width) * width]
        event.update(disk=size, hits=hits, snapshots=1)
        crawls[crawl].setdefault("name", label or url)
        for kind, key, table in (("crawls", crawl, crawls), ("sites", domain, sites)):
            if kind == "sites" and not (hits and domain):
                continue
            table[key].update(disk=size, hits=hits, snapshots=1)
            if len(links[kind, key]) < 20:
                links[kind, key][pk] = url
    return dict(disk=dict(events=events, crawls=crawls, sites=sites), links=links)

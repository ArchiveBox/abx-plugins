"""Bandwidth reports and the shared Domain Rate Limits editor."""

from collections import Counter, defaultdict
from datetime import timedelta
from time import time
from itertools import chain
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
RANGES = {
    "30m": ("Last 30 minutes", 1800),
    "1h": ("Last 1 hour", 3600),
    "24h": ("Last 24 hours", 86400),
    "1w": ("Last 1 week", 7 * 86400),
    "1mo": ("Last 1 month", 30 * 86400),
    "3mo": ("Last 3 months", 90 * 86400),
    "1y": ("Last 1 year", 365 * 86400),
    "all": ("All time", 0),
}
# Wget uses host/path. In response filenames the URL is escaped, so
# requiring the scheme separator skips inline data and the response index.
FILE_HOSTS = {"wget": ("", "/"), "responses": ("_3A_2F_2F", "_2F")}
DOWNLOADERS = (*FILE_HOSTS, "archivewebpage", "ytdlp", "gallerydl", "git")
DOWNLOADERS += ("papersdl", "forumdl")
METRICS = {"bytes": "Estimated transfer", "disk": "Disk"}
METRICS.update(hits="Requests", snapshots="Snapshots")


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
            limits = get_transfer_limits(config, storage)
            result: dict = limits.sample() if limits else {}
            if source == "downloads":
                result = dict(sample(host.process_records(request)), storage=result)
        elif source in ("transfers", "plugins", "disk", "starts", "links"):
            result = history(host, request, source, period)
        else:
            return http.HttpResponseBadRequest()
        return http.JsonResponse(result, headers=private)

    def render(file):
        template = (ROOT / "templates" / file).read_text()
        return engines["django"].from_string(template).render(ctx, request)

    label, seconds = RANGES[period]
    ctx: dict = dict(period=period, ranges=RANGES, seconds=seconds, range_label=label)
    metric = query.get("metric", "bytes")
    if metric not in METRICS:
        return http.HttpResponseBadRequest()
    ctx.update(metric=metric, storage=storage)
    ctx["columns"] = ("crawls", "plugins", "sites")
    if query.get("tab") == "limits":
        embedded = query.get("embedded") == "1"
        selected = query.get("domain")
        # Use the Machine form's own values, including any unsaved edits.
        values = {} if embedded else rules
        domains = dict.fromkeys(filter(None, ("*", *values, storage, selected)))

        def row(d, scopes):
            rule = values.get(d, {})
            return d, [(k, label, rule.get(k, "")) for k, label in scopes.items()]

        ctx.update(scopes=SCOPES, embedded=embedded, selected=selected)
        ctx["saved"] = query.get("saved")
        ctx["rules"] = [row(d, SCOPES) for d in domains]
        ctx["transfers"] = [row(d, TRANSFER_SCOPES) for d in ("*", storage) if storage]
        ctx["editor"] = render("limits.html")
        if embedded:
            return http.HttpResponse(ctx["editor"], headers=private)
    ctx.update(host.admin_context(request))
    return http.HttpResponse(render("index.html"), headers=private)


def history(host, request, source, period):
    seconds = RANGES[period][1]
    since = now() - timedelta(seconds=seconds) if seconds else None
    kind, key = request.GET.get("kind"), request.GET.get("id")
    group = source
    if source == "links":
        group = "transfers"
        if request.GET.get("metric") != "bytes" and kind == "plugins" and key:
            return dict(host.archive_result_sizes(request, since, source, (key,)))
    # Cache the rendered groups briefly so changing tabs can reuse the query.
    cache_key = f"bandwidth:{group}:{period}:2"
    cache = caches["progress"]

    if (result := cache.get(cache_key)) is None:
        # One database pass on a cold range. Refresh only today's files on
        # subsequent visits, dropping expired snapshots as the range slides.
        read = host.archive_result_sizes
        start, prior = since, []
        if group == "transfers" and since and seconds > 86400:
            start = now().replace(hour=0, minute=0, second=0, microsecond=0)
            days = cache_key + ":days"
            end, rows = cache.get(days, (since, ()))
            cutoff = since.timestamp()
            prior = [r for r in rows if r[5] > cutoff]
            if end < start:
                prior.extend(read(request, end, group, DOWNLOADERS, FILE_HOSTS, start))
                cache.set(days, (start, prior), seconds)
        plugins = DOWNLOADERS if group == "transfers" else ()
        current = read(request, start, group, plugins, FILE_HOSTS)
        width = max(60, seconds // 96) if seconds else 3600
        result = summarize(group, chain(prior, current), width)
        cache.set(cache_key, result, 30 if 0 < seconds <= 86400 else 300)
    if source == "links":
        return result["links"].get(
            (kind, key, request.GET.get("metric") == "bytes"),
            {},
        )
    return result[source] if group != "plugins" else result


def summarize(group, rows, width) -> dict:
    if group == "plugins":
        return {
            "plugins": {
                k: dict(disk=b, snapshots=n, time=t.total_seconds() if t else 0)
                for k, b, n, t in rows
            },
        }
    if group == "starts":
        counts = Counter()
        peaks = defaultdict(lambda: [None, 0, None, 0])
        for _, _, domain, _, _, stamp, hits, ip in rows:
            # The editor estimates peaks in fixed UTC minutes and days. Only
            # admission needs a rolling window, so no per-site timeline is kept.
            for j, span in enumerate((60, 60, 86400, 86400)):
                if not domain or not ip and j % 2 == 0:
                    continue
                bucket = domain, None if j % 2 else ip, span, stamp // span
                counts[bucket] += hits
                peak = peaks[domain]
                peak[j] = max(peak[j] or 0, counts[bucket])
        return dict(starts=dict(peaks))
    links = defaultdict(dict)
    tables = {k: defaultdict(Counter) for k in ("crawls", "sites", "events", "plugins")}

    def add(kind, key, **stats):
        tables[kind][key].update(stats)
        # A third-party response may be the only connection to a site.
        # Keep the detail links tied to the metric that opened the row.
        targets = links[kind, key, "bandwidth" in stats]
        if len(targets) < 20:
            targets[pk] = url

    for pk, crawl, domain, url, label, stamp, *values in rows:
        event = tables["events"][int(stamp // width) * width]
        tables["crawls"][crawl].setdefault("name", label or url)
        size, hits, elapsed = values[:3]
        if elapsed:
            tables["crawls"][crawl]["time"] += elapsed.total_seconds()
        stats = dict(disk=size, hits=hits, snapshots=1)
        event.update(stats)
        add("crawls", crawl, **stats)
        if hits and domain:
            add("sites", domain, **stats)
        if group == "transfers" and values[3]:
            sizes = values[3]
            # Wget keeps a duplicate in warc/. For the same browser load,
            # prefer individual responses over the whole web archive.
            sizes.get("wget", {}).pop("warc", None)
            if sizes.get("responses"):
                sizes.pop("archivewebpage", None)
            total = 0
            for name, value in sizes.items():
                hosts = value if isinstance(value, dict) else {domain: value}
                amount = sum(hosts.values())
                total += amount
                add("plugins", name, bandwidth=amount)
                for site, size in hosts.items():
                    add("sites", site, bandwidth=size)
            event["bytes"] += total
            add("crawls", crawl, bandwidth=total)
    return {group: tables, "links": links}


def sample(rows):
    import psutil

    processes, interfaces = [], {}
    for pid, started, plugin, crawl, iface, local, public in rows:
        if not pid or not started or not plugin or not crawl:
            continue
        try:
            process = psutil.Process(pid)
            with process.oneshot():
                # PIDs can be reused between the database read and this poll.
                if abs(process.create_time() - started.timestamp()) >= 2:
                    continue
                cpu = process.cpu_times()
        except (OSError, psutil.Error):
            continue
        processes.append((plugin, str(crawl), cpu.user + cpu.system))
        if iface:
            interfaces[iface] = (local, public)

    # One counter read per machine, even with hundreds of hook descendants.
    # These are interface rates. Only plugin reports attribute bytes to a site.
    devices = []
    if interfaces:
        counters = psutil.net_io_counters(pernic=True)
        for name in interfaces.keys() & counters.keys():
            local, public = interfaces[name]
            stats = counters[name]
            devices.append(
                dict(
                    id=name,
                    local=local,
                    public=public,
                    rx=stats.bytes_recv,
                    tx=stats.bytes_sent,
                ),
            )
    return {"time": time(), "processes": processes, "interfaces": devices}

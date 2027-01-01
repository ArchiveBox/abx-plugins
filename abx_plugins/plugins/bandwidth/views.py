"""Live process and network telemetry sampled only by authenticated requests."""

import time
from collections import Counter, defaultdict, deque
from datetime import datetime, timedelta, timezone
from pathlib import Path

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


def view(request, *, host, data=False, asset=None):
    from django.contrib.auth.views import redirect_to_login
    from django.core.cache import cache, caches
    from django.http import (
        Http404,
        HttpResponse,
        HttpResponseForbidden,
        HttpResponseNotAllowed,
        JsonResponse,
    )
    from django.template import engines
    from django.views.static import serve

    if request.method != "GET" and (
        request.method != "POST" or data or asset is not None
    ):
        return HttpResponseNotAllowed(["GET"])
    user = host.authenticate(request)
    if not user or not user.is_authenticated:
        return redirect_to_login(request.get_full_path())
    if not user.is_active or not user.is_superuser:
        return HttpResponseForbidden()
    config = host.request_config(request)
    if not config.get("BANDWIDTH_ENABLED", True):
        raise Http404
    period = request.GET.get("range", "24h")
    if period not in RANGES:
        return JsonResponse({}, status=400)
    storage = host.storage_domain(request)
    if request.method == "POST":
        from django.core.exceptions import ValidationError
        from django.core.validators import URLValidator
        from django.http import HttpResponseRedirect

        limits = {}
        try:
            domains = [
                d.strip().lower().rstrip(".") for d in request.POST.getlist("domain")
            ]
            if "*" not in domains or (storage and storage not in domains):
                raise ValueError
            validate = URLValidator()
            for domain in domains:
                if not domain or domain in limits:
                    raise ValueError
                prior = config["BANDWIDTH_PER_DOMAIN"].get(domain, {})
                if domain not in ("*", storage) and not prior:
                    # Site grouping retains non-default ports and IPv6 brackets.
                    if any(char in domain for char in "/@?#"):
                        raise ValueError
                    validate("https://" + domain)
                # Retain transfers for destinations no longer connected.
                limits[domain] = {k: prior[k] for k in TRANSFER_SCOPES if k in prior}
            for scope in (*SCOPES, *TRANSFER_SCOPES):
                if scope in TRANSFER_SCOPES and not storage:
                    continue
                targets = domains if scope in SCOPES else ("*", storage)
                for domain, value in zip(
                    targets,
                    request.POST.getlist(scope),
                    strict=True,
                ):
                    if not value:
                        limits[domain].pop(scope, None)
                    elif value.isdecimal():
                        limits[domain][scope] = int(value)
                    else:
                        raise ValueError
            # A missing default restores the manifest value on reload.
            limits["*"].setdefault("min:iface__ip_public", 0)
        except (ValueError, ValidationError):
            return HttpResponse(
                "Enter unique domains and nonnegative whole numbers.",
                status=400,
            )
        # Observed domains stay visible in the editor without persisting
        # thousands of empty overrides when a single limit is changed.
        limits = {key: value for key, value in limits.items() if value or key == "*"}
        host.save_plugin_config(request, "bandwidth", {"BANDWIDTH_PER_DOMAIN": limits})
        return HttpResponseRedirect(f"?tab=limits&saved=1&range={period}")
    if asset is not None:
        if asset not in {"bandwidth.mjs", "bandwidth.css"}:
            raise Http404
        return serve(request, asset, document_root=str(ROOT / "static"))
    range_label, range_seconds = RANGES[period]
    since = (
        datetime.now(timezone.utc) - timedelta(seconds=range_seconds)
        if range_seconds
        else None
    )
    private = {"Cache-Control": "private, no-store"}
    if not data:

        def render(name):
            template = (ROOT / "templates" / name).read_text()
            return engines["django"].from_string(template).render(context, request)

        editing = request.GET.get("tab") == "limits"
        embedded = editing and request.GET.get("embedded") == "1"
        # The Machine form owns the selected machine's values, including
        # unsaved edits after validation errors. Supply just the controls.
        limits = {"*": {}} if embedded else {"*": {}, **config["BANDWIDTH_PER_DOMAIN"]}
        selected = request.GET.get("domain", "") if editing else ""
        if storage:
            limits.setdefault(storage, {})
        if selected:
            # Opening a site must not freeze inherited values into overrides.
            limits.setdefault(selected, {})

        def fields(domain, scopes):
            return [
                (key, label, limits[domain].get(key, ""))
                for key, label in scopes.items()
            ]

        context = {
            "embedded": embedded,
            "limits": [(domain, fields(domain, SCOPES)) for domain in limits]
            if editing
            else [],
            "transfers": [
                (d, fields(d, TRANSFER_SCOPES)) for d in ("*", storage) if storage
            ],
            "scopes": SCOPES,
            "storage": storage,
            "editing": editing,
            "selected_domain": selected,
            "saved": request.GET.get("saved") == "1",
            "columns": (
                ("crawls", "Crawls"),
                ("plugins", "Plugins"),
                ("sites", "Sites"),
            ),
            "ranges": RANGES,
            "selected_range": period,
            "range_label": range_label,
            "range_seconds": range_seconds,
            "admin_url": host.route_urls(request)["admin"] + "/",
        }
        if editing:
            context["editor"] = render("limits.html")
            if embedded:
                return HttpResponse(context["editor"], headers=private)
        context.update(host.admin_context(request))
        return HttpResponse(render("index.html"))
    source = request.GET.get("source", "downloads")
    kind, key_id = request.GET.get("kind"), request.GET.get("id")
    key = f"bandwidth-history:{config['DATA_DIR']}:{period}"
    if source in {"storage", "downloads"}:
        transfers = get_transfer_limits(config, storage)
        if source == "storage":
            return JsonResponse(transfers.sample() if transfers else {})
        result = cache.get_or_set(key, lambda: sample(host.process_records(request)), 2)
        assert result is not None
        if transfers:
            result["storage"] = transfers.sample()
    elif source == "links" and kind == "plugins" and key_id:
        result = host.archive_result_sizes(request, since, plugin=key_id)
    elif source in {"disk", "starts", "links", "plugins", "transfers"}:
        # The two pages share the same counts. Separate the expensive log
        # reads so opening the editor never waits for download diagnostics.
        def history():
            if source == "plugins":
                plugins = host.archive_result_sizes(request, since, plugins=True)
                return {"plugins": plugins}
            if source == "transfers":
                rows = host.completed_downloads(request, since)
                return completed_downloads(rows, width)
            return summarize(*host.archive_result_sizes(request, since), width)

        width = max(60, range_seconds // 96) if since else 3600
        key += ":" + (source if source in {"plugins", "transfers"} else "disk")
        ttl = 30 if 0 < range_seconds <= 86400 else 300
        result = caches["progress"].get_or_set(key, history, ttl)
        assert result is not None
        if source == "links":
            result = result["links"].get((kind, key_id), {})
        elif source in {"disk", "starts"}:
            result = result[source]
    else:
        return JsonResponse({}, status=400)
    return JsonResponse(result, headers=private)


def completed_downloads(rows, width):
    groups = {kind: Counter() for kind in ("crawls", "plugins", "sites", "events")}
    for (stamp, crawl, plugin, domain), size in rows:
        groups["crawls"][crawl] += size
        groups["plugins"][plugin] += size
        groups["sites"][domain] += size
        groups["events"][int(stamp // width) * width] += size
    return {
        kind: {
            key: {"bytes" if kind == "events" else "bandwidth": size}
            for key, size in totals.items()
        }
        for kind, totals in groups.items()
    }


def summarize(labels, rows, width):
    crawls, sites, events = {}, {}, {}
    links = defaultdict(dict)
    counts = defaultdict(Counter)
    seen, started = set(), set()
    for pk, crawl, url, domain, stamp, size, elapsed, hits, ip in rows:
        bucket = int(stamp // width) * width
        event = events.setdefault(bucket, dict(disk=0, snapshots=0, hits=0))
        event["disk"] += size
        event["hits"] += hits
        job = crawls.setdefault(crawl, dict(disk=0, time=0, snapshots=0))
        job["disk"] += size
        job["time"] += elapsed
        if pk not in seen:
            # Keep the detail panel's links in the same cache entry. Looking
            # them up by site on click can repeat a full scan of the range.
            if len(links["crawls", crawl]) < 20:
                links["crawls", crawl][pk] = url
            seen.add(pk)
            job["snapshots"] += 1
            event["snapshots"] += 1
        if hits and domain:
            site = sites.setdefault(domain, dict(hits=0, snapshots=0))
            site["hits"] += hits
            if pk not in started:
                if len(links["sites", domain]) < 20:
                    links["sites", domain][pk] = url
                started.add(pk)
                site["snapshots"] += 1
            counts[domain, None][stamp] += hits
            if ip:
                counts[domain, ip][stamp] += hits
    for crawl, job in crawls.items():
        label, url = labels.get(crawl, ("", ""))
        job.update(name=url or label or "Crawl #" + crawl[-8:], label=label)

    # A sparse rolling day needs only occupied minutes, even for All time.
    peaks = defaultdict(lambda: [None, 0, None, 0])
    for (domain, ip), minutes in counts.items():
        peak = peaks[domain]
        i = 0 if ip else 1
        peak[i] = max(peak[i] or 0, max(minutes.values()))
        day = deque()
        total = 0
        for stamp, hits in sorted(minutes.items()):
            while day and day[0][0] <= stamp - 86400:
                total -= day.popleft()[1]
            day.append((stamp, hits))
            total += hits
            peak[i + 2] = max(peak[i + 2] or 0, total)
    return dict(
        disk=dict(crawls=crawls, sites=sites, events=events),
        starts=dict(peaks),
        links=dict(links),
    )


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
    return {"time": time.time(), "processes": processes, "interfaces": devices}

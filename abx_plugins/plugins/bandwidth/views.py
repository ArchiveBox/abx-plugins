"""Live process and network telemetry sampled only by authenticated requests."""

import time
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlencode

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
    from django.core.cache import cache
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
    storage = host.storage_domain(request)
    if request.method == "POST":
        from django.core.exceptions import ValidationError
        from django.core.validators import validate_domain_name
        from django.http import HttpResponseRedirect

        limits = {}
        try:
            domains = [
                d.strip().lower().rstrip(".") for d in request.POST.getlist("domain")
            ]
            if "*" not in domains or (storage and storage not in domains):
                raise ValueError
            columns = [request.POST.getlist(key) for key in SCOPES]
            for domain, *values in zip(domains, *columns, strict=True):
                if not domain or domain in limits:
                    raise ValueError
                prior = config["DOMAIN_RATE_LIMITS"].get(domain, {})
                if domain not in ("*", storage) and not prior:
                    validate_domain_name(domain)
                # Keep disconnected destinations when editing request limits.
                rule = {k: prior[k] for k in TRANSFER_SCOPES if k in prior}
                for scope, value in zip(SCOPES, values):
                    if value:
                        if not value.isdecimal():
                            raise ValueError
                        rule[scope] = int(value)
                limits[domain] = rule
            # Only the default and the storage host have transfer controls.
            # Their positions in the editable list may change independently.
            if storage:
                for scope in TRANSFER_SCOPES:
                    values = request.POST.getlist(scope)
                    for domain, value in zip(("*", storage), values, strict=True):
                        if value and not value.isdecimal():
                            raise ValueError
                        if value:
                            limits[domain][scope] = int(value)
                        else:
                            limits[domain].pop(scope, None)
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
        host.save_plugin_config(request, "bandwidth", {"DOMAIN_RATE_LIMITS": limits})
        return HttpResponseRedirect(
            "?tab=limits&saved=1&"
            + urlencode({"range": request.GET.get("range", "24h")}),
        )
    if asset is not None:
        if asset not in {"bandwidth.mjs", "bandwidth.css"}:
            raise Http404
        return serve(request, asset, document_root=str(ROOT / "static"))
    interval = max(1000, min(10000, int(config.get("BANDWIDTH_POLL_MS", 2000))))
    period = request.GET.get("range", "24h")
    if period not in RANGES:
        return JsonResponse({}, status=400)
    range_label, range_seconds = RANGES[period]
    since = (
        datetime.now(timezone.utc) - timedelta(seconds=range_seconds)
        if range_seconds
        else None
    )
    if not data:
        limits = {"*": {}, **config["DOMAIN_RATE_LIMITS"]}
        editing = request.GET.get("tab") == "limits"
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
            **host.admin_context(request),
            "poll_ms": interval,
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
        return HttpResponse(
            engines["django"]
            .from_string((ROOT / "templates/index.html").read_text())
            .render(context, request),
        )
    source = request.GET.get("source", "downloads")
    before = request.GET.get("history") or None
    transfers = (
        get_transfer_limits(config, storage)
        if source in {"storage", "downloads"}
        else None
    )
    if source == "storage":
        return JsonResponse(transfers.sample() if transfers else {})
    if source not in {"starts", "disk", "downloads"} or (before and len(before) > 36):
        return JsonResponse({}, status=400)

    # Reuse a single recent page across viewers. Live polls must never page
    # through the collection or repeat the more expensive historical joins.
    live = source == "downloads"
    limit = int(config["BANDWIDTH_MAX_PROCESSES"])
    key = f"live-network:{config['DATA_DIR']}:{source}:{period}:{limit}"
    result = None if before else cache.get(key)
    if result is None:
        try:
            if live:
                result = sample(host.process_records(request, limit=limit))
            elif source == "starts":
                result = host.hook_start_history(request, before=before, since=since)
            else:
                result = host.archive_result_sizes(request, before=before, since=since)
                result["downloads"] = completed_downloads(
                    host,
                    request,
                    result["activity"],
                )
        except ValueError:
            return JsonResponse({}, status=400)
        if not before:
            cache.set(key, result, timeout=interval / 1000 if live else 30)
    if live and transfers:
        result["storage"] = transfers.sample()
    return JsonResponse(result, headers={"Cache-Control": "private, no-store"})


def completed_downloads(host, request, activity):
    # Output size includes generated files. Only count transferred bytes
    # reported by the owning plugin, reading at most 32 bounded log tails.
    reporters = host.download_reporters(
        request,
        list({row[3] for row in activity if row[6]}),
    )
    jobs = {row[6]: row[3] for row in activity if row[6] and row[3] in reporters}
    totals = defaultdict(int)
    for pid, log in host.process_log_tails(request, list(jobs)[:32]).items():
        for name, size in reporters[jobs[pid]](log):
            totals[pid, name] += size
    domains = host.group_domains(
        request,
        list(dict.fromkeys(name for _, name in totals)),
    )
    return [
        (pid, domains.get(name, name), size) for (pid, name), size in totals.items()
    ]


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
        for name, counters in psutil.net_io_counters(pernic=True).items():
            if name in interfaces:
                local, public = interfaces[name]
                devices.append(
                    dict(
                        id=name,
                        local=local,
                        public=public,
                        rx=counters.bytes_recv,
                        tx=counters.bytes_sent,
                    ),
                )
    return {"time": time.time(), "processes": processes, "interfaces": devices}

"""Django admin UI and the separate, cookie-independent peer endpoint."""

import hashlib
import json
import secrets
import time
from copy import copy
from pathlib import Path
from urllib.parse import urlencode

from django.contrib.auth.views import redirect_to_login
from django.http import (
    Http404,
    HttpResponse,
    HttpResponseForbidden,
    HttpResponseNotAllowed,
    JsonResponse,
)
from django.template import engines
from django.urls import reverse

from .protocol import ERRORS, exchange, lookup, receive
from .state import hostname, listing, offer, profile, state

ROOT = Path(__file__).parent


def directory_for(host, request):
    config = host.request_config(request)
    if not config.get("PEERS_ENABLED", True):
        raise Http404
    return config["DATA_DIR"]


def endpoint(request, *, host):
    directory = directory_for(host, request)
    if request.method == "GET":
        with state(directory) as data:
            result = profile(data)
            if data["advertise"][1] or data.get("published"):
                result["registration"] = hashlib.sha256(
                    data["registration"].encode(),
                ).hexdigest()
        return JsonResponse(result)
    if request.method != "POST":
        return HttpResponseNotAllowed(["GET", "POST"])
    try:
        if (
            request.content_type == "application/json"
            and int(request.META.get("CONTENT_LENGTH") or 0) <= 65536
            and len(request.body) <= 65536
        ):
            return JsonResponse(receive(directory, json.loads(request.body)))
    except ERRORS:
        pass
    return HttpResponse(status=400)


def count(host, request, scope, query):
    if scope not in ("public", "all", "specific") or (
        scope == "specific" and not query
    ):
        return 0
    # The host applies its own authorized list filters and operators. Sum
    # the grouped counts without fetching any snapshots or following edges.
    selection = copy(request)
    selection.GET = {}
    if scope != "all":
        params = (
            {"q": query} if scope == "specific" else {"permissions__exact": "public"}
        )
        selection.GET["search_url"] = (
            reverse("admin:core_snapshot_changelist") + "?" + urlencode(params)
        )
    counts, _ = host.domain_records(selection)
    return sum(n for _, _, n in counts)


def refresh_counts(directory, host, request):
    # Polling the page must not rerun every saved search every four seconds.
    # A simultaneous edit always wins over an older count.
    with state(directory) as data:
        pending = {
            k: p
            for k, p in data["peers"].items()
            if p.get("share")
            and p["share"] != "none"
            and p.get("counted", 0) < time.time() - 60
        }
    criteria = {(p["share"], p["query"]) for p in pending.values()}
    totals = {
        (scope, query): count(host, request, scope, query) for scope, query in criteria
    }
    if pending:
        with state(directory) as current:
            for key, previous in pending.items():
                peer = current["peers"].get(key)
                if peer and all(
                    previous[k] == peer[k] for k in ("session", "share", "query")
                ):
                    peer.update(
                        count=totals[peer["share"], peer["query"]],
                        counted=time.time(),
                    )


def change(directory, request, host):
    args = request.POST
    action = args["action"]
    key = args.get("key")
    with state(directory) as data:
        peer = data["peers"].get(key)
        if action == "rename":
            data["name"] = hostname(args["name"])
            return
        if action == "advertise":
            index = int(args["index"])
            enabled = args["enabled"] == "true"
            if index == 1 and enabled and not data.get("public"):
                raise ValueError("Set BASE_URL to your public HTTPS server URL first.")
            if index == 2 and not data.get("tailnetUrl"):
                raise ValueError("No tailnet detected.")
            if index not in (0, 1, 2):
                raise ValueError
            data["advertise"][index] = enabled
            if index == 1:
                data.update(renew=0, error="")
            return
    if action == "lookup":
        remote = lookup(args["url"], local=data.get("local", False))
        if remote["key"] == data["key"] or remote["key"] in data["peers"]:
            raise ValueError("This server is already listed.")
        return remote
    expected = {
        "send": None,
        "accept": "incoming",
        "save": "connected",
        "remove": "connected",
        "cancel": "sent",
        "decline": "incoming",
    }
    if action not in expected or (peer and peer["state"]) != expected[action]:
        raise ValueError("This connection has changed. Refresh the page.")
    if action in ("remove", "cancel", "decline"):
        if peer is None:
            raise ValueError("Unknown peer.")
        with state(directory) as current:
            if current["peers"][key]["session"] != peer["session"]:
                raise ValueError
            del current["peers"][key]
        # Revocation takes effect locally even if the peer is offline. Its
        # next authenticated poll will also learn the session has ended.
        if peer.get("url"):
            try:
                exchange(data, peer, peer["url"], "remove")
            except ERRORS:
                pass
        return
    choice = offer(args["share"], args.get("query", ""), args.get("name", ""), 0)
    choice["count"] = count(host, request, choice["share"], choice["query"])
    choice["counted"] = time.time()
    if action == "send":
        target = data["discovered"].get(key)
        remote = lookup(
            target["url"] if target else args["url"],
            target["source"] if target else 2,
            local=data.get("local", False),
        )
        if remote["key"] != key or key == data["key"]:
            raise ValueError("Server identity changed.")
        remote.update(
            choice,
            state="sent",
            session=secrets.token_hex(32),
            requestedByPeer=False,
            local=data.get("local", False),
        )
        reply, _ = exchange(data, remote, remote["url"], "invite")
        if reply["state"] != "incoming":
            raise ValueError("Request was not accepted.")
        with state(directory) as current:
            if key in current["peers"]:
                raise ValueError("This connection has changed.")
            current["peers"][key] = remote
        return
    with state(directory) as current:
        if peer and current["peers"][key]["session"] == peer["session"]:
            current["peers"][key].update(
                choice,
                state="connected",
                local=data.get("local", False),
            )
        else:
            raise ValueError("This connection has changed.")


def admin(request, *, host):
    user = host.authenticate(request)
    if not user or not user.is_authenticated:
        return redirect_to_login(request.get_full_path())
    if not user.is_active or not user.is_staff:
        return HttpResponseForbidden()
    directory = directory_for(host, request)
    if request.method == "POST":
        if not user.is_superuser:
            return HttpResponseForbidden()
        try:
            remote = change(directory, request, host)
            if remote:
                return JsonResponse({"remote": remote})
        except ERRORS as exc:
            return JsonResponse(
                {
                    "error": str(exc)
                    if type(exc) is ValueError and str(exc)
                    else "Could not update this connection.",
                },
                status=400,
            )
    elif request.method != "GET":
        return HttpResponseNotAllowed(["GET", "POST"])
    elif "count" in request.GET:
        if not user.is_superuser:
            return HttpResponseForbidden()
        return JsonResponse(
            {
                "count": count(
                    host,
                    request,
                    request.GET["count"],
                    request.GET.get("q", "")[:4096],
                ),
            },
        )
    if request.method == "GET" and user.is_superuser:
        refresh_counts(directory, host, request)
    with state(directory) as data:
        result = listing(data)
    if "data" in request.GET or request.method == "POST":
        return JsonResponse(result)
    context = {
        **host.admin_context(request),
        "admin_url": host.route_urls(request)["admin"],
        "initial": result,
        "stylesheet": (ROOT / "peers.css").read_text(),
        "script": (ROOT / "peers.js").read_text(),
    }
    return HttpResponse(
        engines["django"]
        .from_string((ROOT / "templates/index.html").read_text())
        .render(context, request),
    )

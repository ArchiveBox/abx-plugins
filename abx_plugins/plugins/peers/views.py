"""Django admin UI and the separate, cookie-independent peer endpoint."""

import hashlib
import json
import secrets
from django.db import transaction
from django.core.cache import caches
from .app.models import Peer, Folder
from copy import copy
from pathlib import Path
from urllib.parse import urlencode

from django.contrib.auth.views import redirect_to_login
from django.http import (
    Http404,
    HttpResponse,
    StreamingHttpResponse,
    HttpResponseForbidden,
    HttpResponseNotAllowed,
    JsonResponse,
)
from django.template import engines
from django.urls import reverse

from .app.protocol import ERRORS, notify, lookup, receive
from .app.protocol import credential_url, connect, fetch, PATH, QUERIES
from .app.state import hostname, listing, offer, profile, state, METHODS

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
            result = receive(directory, json.loads(request.body), request)
            return (
                result
                if isinstance(result, StreamingHttpResponse)
                else JsonResponse(result)
            )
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


def change(directory, request, host):
    args = request.POST
    action = args["action"]
    key = args.get("key")
    with state(directory) as data:
        peer = Peer.objects.filter(pk=key).first() if key else None
        if action == "rename":
            name = hostname(args["name"])
            host.save_plugin_config(request, "peers", {"PEERS_NAME": name})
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
            setting = METHODS[index]
            host.save_plugin_config(request, "peers", {setting: enabled})
            return
    if action == "lookup":
        remote = lookup(args["url"], local=data.get("local", False))
        key = remote["key"]
        if key == data["key"] or Peer.objects.filter(pk=key).exists():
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
    if action not in expected or (peer and peer.status) != expected[action]:
        raise ValueError("This connection has changed. Refresh the page.")
    if action in ("remove", "cancel", "decline"):
        if peer is None:
            raise ValueError("Unknown peer.")
        notify(peer, data, "remove")
        peer.revoke()
        return
    choice = offer(args["share"], args.get("query", ""), "", 0)
    query = QUERIES.get(choice["share"], choice["query"])
    if action == "send":
        target = data["discovered"].get(key, {})
        remote = lookup(
            args.get("url") or target["url"],
            target.get("source", 2),
            local=data.get("local", False),
        )
        if remote["key"] != key or key == data["key"]:
            raise ValueError("Server identity changed.")
        url = credential_url(remote["url"], data)
        # Reject invalid smart-folder predicates before sending an invitation.
        if query:
            Folder(rules={"query": query}, name="Shares").clean()
        token = secrets.token_hex(16)
        choice["count"] = count(host, request, choice["share"], choice["query"])
        # Provide one return address so approval can be delivered immediately.
        # Only connected peers exchange the full address list.
        reply_url = (
            data.get("public")
            if url.startswith("https:")
            else data.get("tailnetUrl") or data.get("lanUrl")
        )
        if data.get("local"):
            reply_url = data.get("lanUrl")
        if not reply_url:
            raise ValueError("Set a reachable server URL before connecting.")
        body = dict(
            **profile(data),
            action="invite",
            token=token,
            offer=choice,
            reply=reply_url,
        )
        reply = fetch(url + PATH, body, loopback=data.get("local", False))
        if reply["state"] != "incoming" or reply["key"] != key:
            raise ValueError("Request was not accepted.")
        with transaction.atomic():
            connect(reply, "sent", token, [url]).grant(query, request.user)
    elif peer:
        with transaction.atomic():
            peer.status = "connected"
            peer.grant(query, request.user)
        # The remote side calls back with its share, so never hold a database
        # transaction open across the network request.
        notify(peer, data, "update")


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
    if request.method == "GET" and "measure" in request.GET:
        from .app.discovery import measure
        from .app.state import HEX

        if not HEX.fullmatch(request.GET["measure"]):
            raise Http404
        entry = Peer.objects.filter(
            pk=request.GET["measure"],
            status="connected",
        ).first()
        if entry:
            with state(directory) as data:
                measure(data, entry)
    caches["progress"].set("peers:browse", True, 6)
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

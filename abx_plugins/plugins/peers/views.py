"""Django admin UI for managing peer connections."""

import secrets
from pathlib import Path

from django.conf import settings
from django.contrib.auth.views import redirect_to_login
from django.db import transaction
from django.http import Http404, HttpResponse, HttpResponseForbidden, JsonResponse
from django.template import engines
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_protect
from django.views.decorators.http import require_http_methods

from .app.models import Folder, Peer, Snapshot
from .app.protocol import (
    ERRORS,
    PATH,
    QUERIES,
    connect,
    credential_url,
    fetch,
    lookup,
    notify,
)
from .app.state import METHODS, hostname, listing, offer, profile, state

ROOT = Path(__file__).parent


def count(scope, query):
    if scope not in ("all", "public", "specific") or (
        scope == "specific" and not query
    ):
        return 0
    # Compile the same smart-folder predicate used by the grant, without
    # saving a preview folder or materializing snapshots or domain groups.
    folder = Folder(name="Shares", rules={"query": QUERIES.get(scope, query)})
    return Snapshot.objects.in_folder(
        folder.pk,
        folders=[folder, *Folder.objects.all()],
    ).count()


def change(request, host, data):
    args = request.POST
    action, key = args["action"], args.get("key")
    if action == "rename":
        host.save_plugin_config(
            request,
            "peers",
            {"PEERS_NAME": hostname(args["name"])},
        )
        return
    if action == "advertise":
        index, enabled = int(args["index"]), args["enabled"] == "true"
        if index == 1 and enabled and not data.get("public"):
            raise ValueError("Set BASE_URL to your public HTTPS server URL first.")
        if index == 2 and not data.get("tailnetUrl"):
            raise ValueError("No tailnet detected.")
        if index not in range(len(METHODS)):
            raise ValueError
        host.save_plugin_config(request, "peers", {METHODS[index]: enabled})
        return
    if action == "lookup":
        remote = lookup(args["url"], local=data.get("local", False))
        key = remote["key"]
        if key == data["key"] or Peer.objects.filter(pk=key).exists():
            raise ValueError("This server is already listed.")
        return remote
    peer = Peer.objects.filter(pk=key).first() if key else None
    expected = {
        "send": None,
        "accept": "incoming",
        "save": "connected",
        "remove": "connected",
        "cancel": "sent",
        "decline": "incoming",
    }
    if expected[action] != (peer and peer.status):
        raise ValueError("This connection has changed. Refresh the page.")
    if peer and action in ("remove", "cancel", "decline"):
        notify(peer, data, "remove")
        peer.revoke()
        return
    choice = offer(args["share"], args.get("query", ""), "", 0)
    query = QUERIES.get(choice["share"], choice["query"])
    if peer:
        with transaction.atomic():
            peer.status = "connected"
            peer.grant(query, request.user)
        # The other server calls back with its offer. Commit before calling it.
        notify(peer, data, "update")
        return

    target = data["discovered"].get(key, {})
    local = data.get("local", False)
    remote = lookup(
        args.get("url") or target["url"],
        target.get("source", 2),
        local=local,
    )
    if remote["key"] != key or key == data["key"]:
        raise ValueError("Server identity changed.")
    url = credential_url(remote["url"], data)
    if query:
        Folder(rules={"query": query}, name="Shares").clean()
    # Send only one callback address until both admins have approved.
    reply_url = data.get("lanUrl")
    if not local:
        reply_url = (
            data.get("public")
            if url.startswith("https:")
            else data.get("tailnetUrl") or reply_url
        )
    if not reply_url:
        raise ValueError("Set a reachable server URL before connecting.")
    token = secrets.token_hex(16)
    choice["count"] = count(choice["share"], choice["query"])
    body = dict(**profile(data), token=token, offer=choice, reply=reply_url)
    reply = fetch(url + PATH, body, loopback=local)
    if reply["state"] != "incoming" or reply["key"] != key:
        raise ValueError("Request was not accepted.")
    with transaction.atomic():
        connect(reply, "sent", token, [url]).grant(query, request.user)


@never_cache
@csrf_protect
@require_http_methods(["GET", "POST"])
def admin(request):
    from .app.discovery import browse, measure
    from .app.state import HEX

    host = settings.ARCHIVEBOX_HOST
    user = host.authenticate(request)
    if not user or not user.is_authenticated:
        return redirect_to_login(request.get_full_path())
    args = request.GET
    write = request.method == "POST"
    if not user.is_active or not user.is_staff:
        return HttpResponseForbidden()
    if (write or "count" in args) and not user.is_superuser:
        return HttpResponseForbidden()
    if not host.request_config(request).get("PEERS_ENABLED", True):
        raise Http404
    data = state()
    try:
        if write:
            if remote := change(request, host, data):
                return JsonResponse({"remote": remote})
            data = state()
        elif "count" in args:
            return JsonResponse(
                {"count": count(args["count"], args.get("q", "")[:4096])},
            )
        elif "measure" in args:
            if not HEX.fullmatch(args["measure"]):
                raise Http404
            if peer := Peer.objects.filter(
                pk=args["measure"],
                status="connected",
            ).first():
                measure(data, peer)
        elif "data" in args:
            browse(data)
    except ERRORS as exc:
        reason = str(exc) if type(exc) is ValueError else ""
        return JsonResponse(
            {"error": reason or "Could not update this connection."},
            status=400,
        )
    result = listing(data)
    if write or "data" in args:
        return JsonResponse(result)
    template = engines["django"].from_string(
        (ROOT / "templates/index.html").read_text(),
    )
    context = dict(
        host.admin_context(request),
        admin_url=host.route_urls(request)["admin"],
        initial=result,
        stylesheet=(ROOT / "peers.css").read_text(),
        script=(ROOT / "peers.js").read_text(),
    )
    return HttpResponse(template.render(context, request))

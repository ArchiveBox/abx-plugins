"""Django admin UI for managing peer connections."""

from pathlib import Path

from django.conf import settings
from django.contrib.auth.views import redirect_to_login
from django.http import Http404, HttpResponse, HttpResponseForbidden, JsonResponse
from django.shortcuts import get_object_or_404
from django.template import engines
from django.utils.html import format_html
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_protect
from django.views.decorators.http import require_http_methods

from .app import archivebox, bittorrent
from .app.archivebox import ERRORS
from .app.models import Peer
from .app.state import METHODS, hostname, listing, state

ROOT = Path(__file__).parent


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
    peer = Peer.objects.filter(pk=key).first() if key else None
    if action == "tracker":
        return bittorrent.add(args)
    if peer and peer.adapter != "archivebox":
        # Public peers never exchange tokens or receive a local grant, even
        # when an admin submits an ArchiveBox-only action by hand.
        if action in ("enable", "disable"):
            peer.status = "connected" if action == "enable" else "available"
            peer.save(update_fields=["status", "modified_at"])
        elif action == "delete" and bittorrent.custom(peer):
            peer.delete()
        else:
            raise ValueError("Invalid peer action.")
        return
    return archivebox.change(request, data, peer)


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
                {"count": archivebox.count(args["count"], args.get("q", "")[:4096])},
            )
        elif "measure" in args:
            if not HEX.fullmatch(args["measure"]):
                raise Http404
            if peer := Peer.objects.filter(
                pk=args["measure"],
                adapter="archivebox",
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


@never_cache
@require_http_methods(["GET"])
def torrent(request, key, digest):
    host = settings.ARCHIVEBOX_HOST
    user = host.authenticate(request)
    if not user or not user.is_staff or not user.is_active:
        return HttpResponseForbidden()
    if (
        not host.request_config(request).get("PEERS_ENABLED", True)
        or bittorrent.info_hash(digest) != digest
    ):
        raise Http404
    peer = get_object_or_404(Peer, pk=key, adapter="bittorrent", status="connected")
    # A magnet is a local client action. Keep the library's external links
    # HTTP-only, and make opening a torrent a separate explicit click.
    magnet = bittorrent.magnet(peer, digest)
    browse = ""
    name = peer.name
    if path := request.GET.get("zim"):
        # Recheck the publisher's hash before offering their magnet. The URL
        # can be edited and the remote edition can change between requests.
        if peer.catalog_url != bittorrent.KIWIX:
            raise Http404
        try:
            magnet = bittorrent.zim_magnet(path, peer.addresses[0])
        except (ValueError, OSError) as exc:
            raise Http404 from exc
        if bittorrent.info_hash(magnet) != digest:
            raise Http404
        name = path.split("/")[-1]
        browse = format_html(
            '<a class="button" href="{}">Browse archive</a>',
            bittorrent.BROWSE + name.removesuffix(".zim"),
        )
    content = format_html(
        '<section class="module" style="overflow-wrap:anywhere;max-width:48rem;margin:2rem auto;padding:1.5rem">'
        "<h1>{}</h1><p>{}</p><p>Info hash &nbsp; <code>{}</code></p>"
        '<div style="display:flex;gap:12px;flex-wrap:wrap;margin-top:1.5rem">'
        '{}<a class="button" href="{}">Open in BitTorrent client</a></div></section>',
        name,
        peer.name if browse else "BitTorrent",
        digest,
        browse,
        magnet,
    )
    template = engines["django"].from_string(
        '{% extends "admin/base.html" %}{% block content %}{{ content }}{% endblock %}',
    )
    return HttpResponse(
        template.render(dict(host.admin_context(request), content=content), request),
    )

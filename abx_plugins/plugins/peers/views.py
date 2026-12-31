"""Django admin UI for managing peer connections."""

from pathlib import Path

from django.conf import settings
from django.contrib.auth.views import redirect_to_login
from django.db import connection, models
from django.http import Http404, HttpResponse, HttpResponseForbidden, JsonResponse
from django.shortcuts import get_object_or_404
from django.template import engines
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_protect
from django.views.decorators.http import require_http_methods

from .app import adapters, archivebox, bittorrent, browsertrix, icons, kiwix, linkwarden
from .app.archivebox import ERRORS
from .app.models import Peer
from .app.state import METHODS, hostname, listing, removable, state

ROOT = Path(__file__).parent


def change(request, host, data, defaults):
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
    if action == "enable" and key in defaults:
        # Only installed presets supply addresses. A submitted ID cannot
        # redirect a catalog or tracker request to an arbitrary server.
        peer = defaults[key]
        Peer.objects.update_or_create(
            pk=peer.pk,
            adapter=peer.adapter,
            defaults=dict(
                status="connected",
                name=peer.name,
                addresses=peer.addresses,
                catalog_url=peer.catalog_url,
            ),
        )
        return
    peer = Peer.objects.filter(pk=key).first() if key else None
    if peer and peer.adapter not in adapters() and peer.pk.hex not in defaults:
        raise ValueError("Invalid peer action.")
    if adapter := {
        "browsertrix": browsertrix,
        "linkwarden": linkwarden,
        "kiwix": kiwix,
    }.get(action):
        # PostgreSQL enforces the column limit on the *encrypted* value.
        # Reject an oversized token before making any authenticated request.
        if token := args.get("token"):
            field = Peer._meta.get_field("api_key")
            if (
                connection.vendor == "postgresql"
                and isinstance(field, models.CharField)
                and field.max_length
                and len(field.get_prep_value(token)) > field.max_length
            ):
                raise ValueError(
                    "This token is too long to store. Choose a public collection or use a shorter token.",
                )
        return adapter.add(args, data)
    if action == "tracker":
        return bittorrent.add(args)
    if peer and peer.adapter != "archivebox":
        # Public peers never exchange tokens or receive a local grant, even
        # when an admin submits an ArchiveBox-only action by hand.
        if action in ("enable", "disable"):
            peer.status = "connected" if action == "enable" else "available"
            peer.save(update_fields=["status", "modified_at"])
        elif action == "delete" and removable(peer, defaults):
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
    config = host.request_config(request)
    if not config.get("PEERS_ENABLED", True):
        raise Http404
    trackers = bittorrent.tracker_plugins(config)
    defaults = bittorrent.tracker_peers(trackers)
    for peer in (browsertrix.default_peer(), *kiwix.default_peers()):
        defaults[peer.pk.hex] = peer
    data = state()
    try:
        if write:
            if remote := change(request, host, data, defaults):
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
    result = listing(data, trackers, defaults)
    if write or "data" in args:
        return JsonResponse(result)
    template = engines["django"].from_string(
        (ROOT / "templates/index.html").read_text(),
    )
    context = dict(
        host.admin_context(request),
        admin_url=host.route_urls(request)["admin"],
        initial=result,
        peer_icons=icons(trackers),
        catalogs=bittorrent.CATALOGS,
        browsertrix_url=browsertrix.CLOUD_URL,
        peer_types={
            "archivebox": ("ArchiveBox", "nativeFields"),
            "browsertrix": ("Browsertrix", "browsertrixFields"),
            "linkwarden": ("Linkwarden", "linkwardenFields"),
            "kiwix": ("Kiwix", "kiwixFields"),
            "bittorrent": ("BitTorrent", "trackerFields"),
            **{
                name: (tracker.title, "trackerChoices")
                for name, tracker in trackers.items()
            },
        },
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
    config = host.request_config(request)
    if not config.get("PEERS_ENABLED", True) or bittorrent.info_hash(digest) != digest:
        raise Http404
    trackers = bittorrent.tracker_plugins(config)
    peer = get_object_or_404(
        Peer,
        pk=key,
        adapter__in=["bittorrent", *trackers],
        status="connected",
    )
    tracker = trackers.get(peer.adapter)
    if tracker and (not peer.addresses or peer.addresses[0] not in tracker.urls):
        raise Http404
    # Hash-only results have no web page. Resolve the enabled tracker's
    # magnet on click, keeping tracker URLs out of the search parameters.
    return HttpResponse(
        status=302,
        headers={"Location": bittorrent.magnet(peer.addresses[0], digest)},
    )

"""Django admin UI for managing peer connections."""

from pathlib import Path
from urllib.parse import urlsplit

from django.conf import settings
from django.contrib.auth.views import redirect_to_login
from django.core.cache import caches
from django.db import connection, models, transaction
from django.http import (
    FileResponse,
    Http404,
    HttpResponse,
    HttpResponseForbidden,
    JsonResponse,
)
from django.shortcuts import get_object_or_404, redirect
from django.template import engines
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_protect
from django.views.decorators.http import require_http_methods

from .app import adapters, archivebox, bittorrent, bookmarks, browsertrix, icons, kiwix
from .app.archivebox import ERRORS
from .app.models import Peer
from .app.state import METHODS, hostname, listing, offer, removable, state
from .app.publish import capability, public_only, unpublish

ROOT = Path(__file__).parent


def validate_connection(adapter, args, data, peer=None):
    # Use the same address, collection and authentication checks on add,
    # preview and edit. No live connection changes during a network lookup.
    provider = {
        "browsertrix": browsertrix,
        "kiwix": kiwix,
        "bittorrent": bittorrent,
    }.get(adapter)
    args = args.copy()
    token = args.get("token", "").strip()
    if token:
        # PostgreSQL limits the encrypted value, not the submitted token.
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
    elif peer and peer.api_key:
        # A tracker key belongs to one exact feed. For access tokens,
        # collection changes are safe only within the saved API origin.
        if adapter == "bittorrent":
            if args.get("catalog") == peer.catalog_url:
                args["token"] = peer.api_key
        elif adapter in ("browsertrix", *bookmarks.TITLES):
            url = urlsplit(args["url"].strip())
            original = urlsplit(peer.addresses[0])
            if (url.scheme, url.netloc) == (
                original.scheme,
                original.netloc,
            ) and not url.path.startswith(("/public/", "/explore/")):
                args["token"] = peer.api_key
    if adapter in bookmarks.TITLES:
        return bookmarks.connection(adapter, args, data)
    if not provider:
        raise ValueError("Invalid peer type.")
    return provider.connection(args, data)


def save_connection(peer, request, data, trackers, defaults):
    args = request.POST
    replacement = None
    if "url" in args:
        if peer.adapter in trackers:
            # Tracker plugins own their allowed secure WebSocket endpoints.
            replacement = next(
                (
                    p
                    for p in defaults.values()
                    if p.adapter == peer.adapter and p.addresses == [args["url"]]
                ),
                None,
            )
            if not replacement:
                raise ValueError("Choose a listed tracker.")
            replacement.status = "connected"
        else:
            replacement = validate_connection(peer.adapter, args, data, peer)
            if isinstance(replacement, dict):
                raise ValueError("Choose a collection.")
    # A pasted collection URL may resolve to the current destination.
    # Retain its remote IDs so a cosmetic edit never creates duplicates.
    if replacement and (
        replacement.pk == peer.pk
        and replacement.catalog_url == peer.catalog_url
        and replacement.api_key == peer.api_key
    ):
        replacement = None
    choice = offer(args["share"], args.get("query", ""), "", 0)
    query = archivebox.QUERIES.get(choice["share"], choice["query"])
    files = args.get("include_files") == "true"
    importing = args.get("import_bookmarks") == "true"
    import_wacz = args.get("import_wacz") == "true"
    sync_tags = args.get("sync_tags") == "true"
    target = replacement or peer
    if import_wacz or (sync_tags and target.adapter == "browsertrix"):
        if target.adapter != "browsertrix" or not target.api_key:
            raise ValueError("Choose an authenticated Browsertrix connection.")
    if (importing or (sync_tags and target.adapter != "browsertrix")) and (
        target.adapter not in bookmarks.TITLES or not target.api_key
    ):
        raise ValueError("Choose an authenticated bookmark connection.")
    # Start at the current head on opt-in or account/collection changes.
    # Saving an unrelated setting must never skip outstanding bookmarks.
    after = None
    if importing and (replacement or peer.import_after is None):
        after = bookmarks.latest_id(target, data)
    if (
        target.adapter == "instapaper"
        and query
        and query != "permissions:public AND tags:^instapaper$"
    ):
        raise ValueError("Choose public snapshots tagged instapaper.")
    if public_only(peer.adapter) and choice["share"] == "all":
        raise ValueError("Choose public snapshots.")
    if files and not (query and public_only(peer.adapter)):
        raise ValueError("Choose public snapshots to share archived files.")
    if not capability(replacement or peer, trackers) and (query or "url" not in args):
        raise ValueError("Choose a writable connection.")
    approval, prompt = archivebox.review(
        request,
        target,
        query,
        files=files or target.adapter == "browsertrix",
        public=public_only(target.adapter),
    )
    if prompt:
        return prompt
    if (
        not replacement
        and public_only(peer.adapter)
        and peer.folder
        and peer.folder.rules
        == (
            {"query": query, "include_files": True, "approval": approval}
            if files
            else {"query": query, "approval": approval}
        )
    ):
        # Saving an unchanged selection must not interrupt a live seed.
        return False
    # Peer IDs derive from URLs. Replace the row and move the private
    # grant together, so failed validation or duplicates leave it intact.
    with transaction.atomic():
        if (
            not Peer.objects.select_for_update()
            .filter(pk=peer.pk, modified_at=peer.modified_at)
            .exists()
            or args.get("revision", peer.modified_at.isoformat())
            != peer.modified_at.isoformat()
        ):
            raise ValueError("Reopen the connection to see the latest changes.")
        if importing and after is None:
            # The worker can advance the checkpoint without changing the
            # form revision. Read it under the same lock used by imports.
            peer.refresh_from_db(fields=["folder"])
            after = peer.import_after
        if replacement:
            if replacement.pk != peer.pk:
                existing = Peer.objects.filter(pk=replacement.pk).first()
                if existing:
                    if (
                        existing.adapter != peer.adapter
                        or existing.status != "available"
                        or existing.pk.hex not in defaults
                    ):
                        raise ValueError("This peer is already listed.")
                    existing.delete()
            replacement.folder = peer.folder
            peer.delete()
            replacement.save(force_insert=True)
            peer = replacement
        peer.grant(
            query,
            request.user,
            approval=approval,
            include_files=files,
            import_after=after,
            import_wacz=import_wacz,
            sync_tags=sync_tags,
        )
    return True


def change(request, host, data, defaults, trackers):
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
    if action in ("browsertrix", *bookmarks.TITLES, "kiwix", "tracker"):
        candidate = validate_connection(
            "bittorrent" if action == "tracker" else action,
            args,
            data,
        )
        if isinstance(candidate, dict):
            return candidate
        if Peer.objects.filter(pk=candidate.pk).exists():
            raise ValueError("This peer is already listed.")
        candidate.save(force_insert=True)
        return
    if peer and peer.adapter != "archivebox":
        key = peer.pk.hex
        if action in ("collections", "save") and peer.status == "connected":
            if action == "collections":
                if peer.adapter not in ("kiwix", "linkwarden", "browsertrix"):
                    raise ValueError("Choose a server with collections.")
                lookup = args.copy()
                lookup.pop("collection", None)
                lookup.pop("book", None)
                return validate_connection(peer.adapter, lookup, data, peer)
            saved = save_connection(peer, request, data, trackers, defaults)
            if saved is not True:
                return saved
        elif action in ("enable", "disable"):
            peer.status = "connected" if action == "enable" else "available"
            # Re-enabling search must never silently resume publishing.
            peer.folder = None
            peer.save(update_fields=["status", "folder", "modified_at"])
        elif action == "delete" and removable(peer, defaults):
            peer.delete()
        else:
            raise ValueError("Invalid peer action.")
        # Withdraw the previous edition immediately, including when the
        # search narrows or the owner switches back to metadata only.
        if public_only(peer.adapter) and action != "enable":
            unpublish(Path(host.request_config(request)["DATA_DIR"]) / "peers" / key)
        caches["progress"].delete("publish:" + key)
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
            if remote := change(request, host, data, defaults, trackers):
                return JsonResponse({"remote": remote})
            data = state()
        elif "zim" in args:
            if not user.is_superuser or not HEX.fullmatch(args["zim"]):
                raise Http404
            peer = get_object_or_404(
                Peer,
                pk=args["zim"],
                adapter="kiwix",
                status="connected",
            )
            path = Path(config["DATA_DIR"]) / "peers" / peer.pk.hex / "archivebox.zim"
            if not peer.selection()[0] or not path.is_file():
                raise Http404
            return FileResponse(path.open("rb"), as_attachment=True)
        elif "pending" in args or "shared" in args:
            name = "pending" if "pending" in args else "shared"
            if not user.is_superuser or not HEX.fullmatch(args[name]):
                raise Http404
            peer = get_object_or_404(Peer, pk=args[name])
            query, matches = peer.selection()
            if not query:
                raise Http404
            if name == "pending":
                public = peer.adapter != "archivebox" and public_only(peer.adapter)
                matches = archivebox.selection(query, public=public).exclude(
                    pk__in=matches.order_by().values("pk"),
                )
            return redirect(host.share_url(request, matches))
        elif "count" in args:
            query = archivebox.QUERIES.get(args["count"], args.get("q", "")[:4096])
            if not query:
                return JsonResponse({"count": 0})
            matches = archivebox.selection(query, public=args.get("public") == "true")
            return JsonResponse(
                {"count": matches.count(), "url": host.share_url(request, matches)},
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
    result = listing(data, trackers, defaults, editable=user.is_superuser)
    if write or "data" in args or "status" in args:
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
        bookmark_peers={
            key: (title, getattr(bookmarks.providers()[key], "ORIGIN", ""))
            for key, title in bookmarks.TITLES.items()
            if key != "linkwarden"
        },
        peer_types={
            "archivebox": ("ArchiveBox", "nativeFields"),
            "browsertrix": ("Browsertrix", "browsertrixFields"),
            **{key: (title, key + "Fields") for key, title in bookmarks.TITLES.items()},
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

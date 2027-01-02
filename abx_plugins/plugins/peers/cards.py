"""Search actions for the snapshot library."""

from django.urls import reverse


def template_context(slot, context):
    if slot != "snapshot_search_actions":
        return {}
    request, cl = context["request"], context["cl"]
    if not request.user.is_staff or not request.archivebox_config.get(
        "PEERS_ENABLED",
        True,
    ):
        return {}
    from .app import bittorrent, connected, icons

    peers = connected(request.archivebox_config)

    pending = context.get("search_stream_pending")
    if request.GET.get("external") == "peers" and not pending:
        # The same named slot is reused for every streamed fragment. Keep
        # the icon mapping for this request only, never in a result cache.
        if not hasattr(request, "_peer_adapters"):
            logos = icons(bittorrent.tracker_plugins(request.archivebox_config))
            request._peer_adapters = [
                (name, logos[adapter])
                for name, adapter in peers.exclude(adapter="archivebox").values_list(
                    "name",
                    "adapter",
                )
            ]
        return {
            "local_url": cl.get_query_string(
                {"q": cl.external_query},
                remove=["external", "p"],
            ),
            "peer_adapters": request._peer_adapters,
        }
    # Local folders and filters do not exist on other servers. Only forward
    # an explicit, portable query, including an empty library's first search.
    # The loading template is for the next local search, even when the
    # library was opened on another server's results.
    scope = cl.snapshot_scope - {"external"} if pending else cl.snapshot_scope
    if scope - {"q", "search_mode", "viewer"} or cl.snapshot_view_plugin:
        return {}
    url = reverse("peers-index")
    if peers.exists():
        url = cl.get_query_string({"external": "peers"}, remove=["p", "o"])
    return {"peers_url": url}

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
    from .app.models import Peer

    if request.GET.get("external") == "peers":
        # The same named slot is reused for every streamed fragment. Keep
        # the icon mapping for this request only, never in a result cache.
        if not hasattr(request, "_peer_adapters"):
            request._peer_adapters = list(
                Peer.objects.filter(status="connected")
                .exclude(adapter="archivebox")
                .values_list("name", "adapter"),
            )
        return {
            "local_url": cl.get_query_string(
                {"q": cl.external_query},
                remove=["external", "p"],
            ),
            "peer_adapters": request._peer_adapters,
        }
    # Local folders and filters do not exist on other servers. Only forward
    # an explicit, portable query, including an empty library's first search.
    if cl.snapshot_scope - {"q", "search_mode", "viewer"} or cl.snapshot_view_plugin:
        return {}
    url = reverse("peers-index")
    if Peer.objects.filter(status="connected").exists():
        url = cl.get_query_string({"external": "peers"}, remove=["p", "o"])
    return {"peers_url": url}

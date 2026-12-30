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
    if request.GET.get("external") == "peers":
        return {"local_url": cl.get_query_string(remove=["external", "p"])}
    # Local folders and filters do not exist on other servers. Only forward
    # an explicit, portable query, including an empty library's first search.
    if cl.snapshot_scope - {"q", "search_mode", "viewer"} or cl.snapshot_view_plugin:
        return {}
    from .app.models import Peer

    url = reverse("peers-index")
    if Peer.objects.filter(status="connected").exists():
        url = cl.get_query_string({"external": "peers"}, remove=["p", "o"])
    return {"peers_url": url}

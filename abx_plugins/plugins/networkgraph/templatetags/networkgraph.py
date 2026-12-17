from django import template

register = template.Library()


@register.simple_tag(takes_context=True)
def snapshot_relationships(context):
    request = context.get("request")
    if (
        not request
        or not context.get("show_admin_links")
        or not context["CONFIG"].get("NETWORKGRAPH_ENABLED", True)
    ):
        return None
    return context["host"].snapshot_relationships(
        request,
        snapshot_id=context["snapshot"].pk,
        limit=2,
    )

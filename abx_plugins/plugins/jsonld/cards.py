"""Snapshot listings use only the host's already authorized inventory."""

import json

snapshot_preview_metadata = {"jsonld/page.jsonld": lambda data, url: json.loads(data)}


def template_context(slot, context):
    if slot != "snapshot_header" or context.get("STATIC_EXPORT"):
        return {}
    return {
        "graph_count": sum(
            path.lower().endswith(".jsonld") for path in context["output_files"]
        ),
    }

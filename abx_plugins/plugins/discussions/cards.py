"""Use saved structured data for library discussions and embedded replies."""

import json

from abx_plugins.plugins.jsonld.cards import (
    documents,
    sources as producers,
)


def template_context(slot, context):
    if slot == "icons":
        return {"discussion_icons": list(producers)}
    if slot != "snapshot_footer" or context.get("output_path_raw"):
        return {}
    # Only other outputs need a snapshot footer. Article readers, repository
    # previews and saved threads place the discussion in their own document.
    sources = documents(context["output_files"])
    if not sources:
        return {}
    outputs = [
        item["path"]
        for item in context["archiveresults"]
        if item.get("output_group") not in {"metadata", "article_text"}
        and item["name"] not in {"git", "forumdl"}
        and item["path"] not in sources
    ]
    if not outputs:
        return {}
    return {
        "discussion_sources": json.dumps(sources),
        "discussion_outputs": json.dumps(outputs),
    }

"""Use saved structured data for library discussions and embedded replies."""

import json
from pathlib import Path

from abx_plugins.plugins.jsonld.cards import (
    documents,
    static_records,
    sources as producers,
)


def template_context(slot, context):
    if slot == "icons":
        return {"discussion_icons": list(producers)}
    if slot != "snapshot_footer":
        return {}
    # Use the same successful manifests as the output cards. Avoid reading
    # any files or adding a query while opening the snapshot.
    # One footer follows the content, including new plugins. A thread
    # viewer already renders its own replies and must not get a second copy.
    files = context["output_files"]
    sources = documents(files)
    outputs = [
        item["path"]
        for item in context["archiveresults"]
        if item.get("output_group") != "metadata"
        and item["path"] not in sources
        and item["path"] not in context.get("thread_outputs", ())
    ]
    if not outputs:
        return {}
    if not sources:
        return {}
    values: dict[str, object] = {
        "discussion_sources": json.dumps(sources),
        "discussion_outputs": json.dumps(outputs),
    }
    if context.get("STATIC_EXPORT"):
        records = static_records(context["output_dir"], sources)
        if not records:
            return {}
        values["discussion_records"] = records
        values["discussion_script"] = (
            Path(__file__).parent / "static/discussions/discussion.js"
        ).read_text()
    return values

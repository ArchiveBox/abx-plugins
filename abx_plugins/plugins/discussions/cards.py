"""Use saved structured data for library discussions and embedded replies."""

import json
from base64 import b64encode
from functools import cache
from pathlib import Path

from abx_plugins.plugins.jsonld.cards import (
    documents,
    static_records,
    sources as producers,
)


@cache
def static_assets():
    # A file:// page can import self-contained data URLs, but browsers
    # block module requests to neighboring files. Use the installed sources.
    assets = Path(__file__).parent / "static/discussions"
    modules = {
        name: "data:text/javascript;base64,"
        + b64encode((assets / f"{name}.js").read_bytes()).decode()
        for name in ("posts", "discussions")
    }
    reader = Path(__file__).parents[1] / "jsonld/static/jsonld/records.js"
    modules["records"] = (
        "data:text/javascript;base64," + b64encode(reader.read_bytes()).decode()
    )
    return {
        "discussions.css": (assets / "discussions.css").read_text(),
        "discussions.js": "window.archiveboxThreadModules = "
        + json.dumps(modules)
        + ";",
    }


def template_context(slot, context):
    if slot == "icons":
        return {"discussion_icons": list(producers)}
    if slot == "static_threads" and context.get("STATIC_EXPORT"):
        path = context.get("output_path_raw")
        if path:
            records = context.get("thread_records") or static_records(
                context["output_dir"],
                context["output_files"],
            )
        else:
            records = context["discussion_records"]
        # Portable sites already share their UI assets across all snapshots.
        # In-place HTML indexes can also be written without an export root.
        assets = static_assets()
        if root := context.get("STATIC_EXPORT_ROOT"):
            ui = Path(root) / "_archivebox/ui"
            for name, content in assets.items():
                target = ui / name
                if not target.exists():
                    target.write_text(content)
        return {
            "thread_records": records,
            "thread_css": assets["discussions.css"],
            "thread_script": assets["discussions.js"],
        }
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

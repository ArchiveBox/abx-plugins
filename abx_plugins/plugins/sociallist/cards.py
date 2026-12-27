"""Only expose the post metadata and saved media used by the library."""

import json
from collections.abc import Callable
from typing import Any
from base64 import b64encode
from functools import cache
from itertools import islice
from pathlib import Path

from abx_plugins.plugins.base.filesystem import resolve_contained_file


def forum_records(data, url):
    # Interrupted JSONL captures may end halfway through the final record.
    rows = []
    for line in data.splitlines():
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if isinstance(record, dict) and record.get("type") in ("thread", "post"):
            rows.append(record)
    return rows


def saved_json(data, url):
    return json.loads(data)


# The producer declares the path. Only designated thread files participate
# in social views, even if a download contains arbitrary JSON-LD.
threads = {
    f"{path.parent.name}/thread.jsonld": saved_json
    for path in Path(__file__).parents[1].glob("*/config.json")
    if json.loads(path.read_bytes()).get("default_output_path") == "thread.jsonld"
}
snapshot_preview_metadata: dict[str, Callable[[bytes, str], Any]] = {
    "forumdl/forum.jsonl": forum_records,
    **threads,
    "citationgraph/papers.jsonld": saved_json,
    "gallerydl/*.json": saved_json,
}


@cache
def static_assets():
    # A file:// page can import self-contained data URLs, but browsers
    # block module requests to neighboring files. Use the installed sources.
    assets = Path(__file__).parent / "static/sociallist"
    modules = {
        name: "data:text/javascript;base64,"
        + b64encode((assets / f"{name}.js").read_bytes()).decode()
        for name in ("posts", "sociallist")
    }
    return {
        "sociallist.css": (assets / "sociallist.css").read_text(),
        "sociallist.js": "window.archiveboxThreadModules = "
        + json.dumps(modules)
        + ";",
    }


def static_records(directory, paths, url):
    # Read only this export's copies. Match the live metadata size bound
    # and JSONL projection, even when the original archive has more files.
    records = {}
    for path in paths:
        try:
            with resolve_contained_file(Path(directory), path) as (source, stat):
                if stat.st_size > 8 * 1024 * 1024:
                    continue
                reader = snapshot_preview_metadata.get(path, saved_json)
                value = reader(source.read_bytes(), url)
                if path.endswith(".info.json") and isinstance(value, dict):
                    # Media formats and subtitles can dwarf the comments.
                    value = {
                        k: value[k]
                        for k in ("id", "webpage_url", "comments", "comment_count")
                        if k in value
                    }
                records[path] = value
        except (OSError, ValueError, RecursionError):
            continue
    return records


def template_context(slot, context):
    if slot == "post_sources":
        sources = [
            path.split("/")[0]
            for path in snapshot_preview_metadata
            if path.endswith(".jsonld")
        ]
        return {"post_sources": ",".join([*sources, "jsonld"])}
    if slot == "static_threads" and context.get("STATIC_EXPORT"):
        path = context.get("output_path_raw")
        if path:
            paths = [path]
            if path != "forumdl/forum.jsonl":
                paths.extend(
                    p
                    for p in ("seo/seo.json", "jsonld/page.jsonld")
                    if p in context["output_files"]
                )
            records = static_records(context["output_dir"], paths, context["url"])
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
            "thread_css": assets["sociallist.css"],
            "thread_script": assets["sociallist.js"],
        }
    if slot != "snapshot_footer":
        return {}
    # Use the same successful manifests as the output cards. Avoid reading
    # any files or adding a query while opening the snapshot.
    # One footer follows the content, including new plugins. A thread
    # viewer already renders its own replies and must not get a second copy.
    files = context["output_files"]
    outputs = [
        item["path"]
        for item in context["archiveresults"]
        if item.get("output_group") != "metadata"
        and item["path"] not in snapshot_preview_metadata
    ]
    if not outputs:
        return {}
    sources = [path for path in snapshot_preview_metadata if path in files]
    # A collection of independent downloads is not one discussion. Only
    # attach a standalone sidecar when its owner is unambiguous.
    for plugin, suffix in (("ytdlp/", ".info.json"), ("gallerydl/", ".json")):
        if not any(path.startswith(plugin) for path in outputs):
            continue
        sidecars = (
            path for path in files if path.startswith(plugin) and path.endswith(suffix)
        )
        candidates = list(islice(sidecars, 2))
        if len(candidates) == 1:
            sources.extend(candidates)
    if "jsonld/page.jsonld" in files:
        sources.append("jsonld/page.jsonld")
    if not sources:
        return {}
    values: dict[str, object] = {
        "discussion_sources": json.dumps(sources),
        "discussion_outputs": json.dumps(outputs),
    }
    if context.get("STATIC_EXPORT"):
        records = static_records(context["output_dir"], sources, context["url"])
        if not records:
            return {}
        values["discussion_records"] = records
        values["discussion_script"] = (
            Path(__file__).parent / "static/sociallist/discussion.js"
        ).read_text()
    return values

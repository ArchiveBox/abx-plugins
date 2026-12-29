"""Snapshot listings use only the host's already authorized inventory."""

import json
from base64 import b64encode
from functools import cache
from pathlib import Path

from abx_plugins.plugins.base.filesystem import resolve_contained_file


def read_document(data, url):
    return json.loads(data)


# Only producers explicitly advertising JSON-LD can expose documents on
# the authenticated library origin. The host also checks the saved manifest.
sources = {}
for manifest in sorted(Path(__file__).parents[1].glob("*/config.json")):
    config = json.loads(manifest.read_bytes())
    if "application/ld+json" in config.get("output_mimetypes", []):
        sources[manifest.parent.name] = config

snapshot_preview_metadata = {f"{name}/*.jsonld": read_document for name in sources}


def documents(files):
    return [
        path
        for path in files
        if path.endswith(".jsonld") and path.partition("/")[0] in sources
    ]


def static_records(directory, paths):
    # Portable viewers can only read files actually included in the export.
    records = {}
    for path in documents(paths):
        try:
            with resolve_contained_file(Path(directory), path) as (source, stat):
                if stat.st_size <= 8 * 1024 * 1024:
                    records[path] = json.loads(source.read_bytes())
        except (OSError, ValueError, RecursionError):
            continue
    return records


@cache
def static_assets():
    # A file:// page can import self-contained data URLs, but browsers
    # block module requests to neighboring files. Use the installed sources.
    assets = Path(__file__).parent / "static/jsonld"
    modules = {
        name: "data:text/javascript;base64,"
        + b64encode((assets / f"{name}.js").read_bytes()).decode()
        for name in ("posts", "discussions", "records")
    }
    return {
        "discussions.css": (assets / "discussions.css").read_text(),
        "discussions.js": "window.archiveboxThreadModules = "
        + json.dumps(modules)
        + ";",
    }


def template_context(slot, context):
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
    if slot == "sources":
        return {"jsonld_sources": ",".join(sources)}
    if slot == "images":
        return saved_images(context)
    return {}


def saved_images(context):
    """Resolve only the artwork named by this document, including local @id references."""
    current = context.get("output_path_raw")
    if not current or not current.endswith(".jsonld"):
        return {}
    root = context.get("output_dir") or context["snapshot"].output_dir
    filenames = {current.partition("/")[0], "seo"}
    paths = (
        context.get("output_files", {})
        if context.get("STATIC_EXPORT")
        else (
            f"{result.plugin}/{name}"
            for result in context["image_captures"]
            if result.plugin in filenames
            for name in result.output_files or {}
        )
    )
    local = [
        path
        for path in paths
        if path.partition("/")[0] in filenames
        and path.lower().endswith((".jpg", ".jpeg", ".png", ".webp", ".gif", ".avif"))
        and not {"", ".", ".."}.intersection(path.split("/"))
        and "\\" not in path
    ]
    # Only the selected document and its explicit local source can name
    # artwork. The original web page may contain many unrelated objects.
    data = static_records(root, [current]).get(current)
    if isinstance(data, dict):
        pointer = data.get("isBasedOn")
        if isinstance(pointer, str) and pointer.startswith("../jsonld/graph.jsonld#/"):
            source = static_records(root, ["jsonld/graph.jsonld"]).get(
                "jsonld/graph.jsonld",
            )
            for key in pointer.partition("#/")[2].split("/"):
                if (
                    isinstance(source, list)
                    and key.isdecimal()
                    and len(key) < 10
                    and int(key) < len(source)
                ):
                    source = source[int(key)]
                elif isinstance(source, dict) and key == "@graph":
                    source = source.get("@graph")
                else:
                    source = None
                    break
            if isinstance(source, dict):
                data = {**source, **data}
    urls = set()
    image_fields = {
        "image",
        "thumbnail",
        "thumbnailUrl",
        "logo",
        "primaryImageOfPage",
        "photo",
    }
    pending = [(data, False)]
    while pending:
        node, image = pending.pop()
        if isinstance(node, list):
            pending.extend((child, image) for child in node)
        elif isinstance(node, dict):
            kind = node.get("@type")
            picture = image or "ImageObject" in (
                kind if isinstance(kind, list) else [kind]
            )
            for key, value in node.items():
                artwork = key in image_fields or (
                    picture and key in ("url", "contentUrl", "@id")
                )
                if artwork or isinstance(value, (dict, list)):
                    pending.append((value, artwork))
        elif (
            image
            and isinstance(node, str)
            and node.startswith(("https://", "http://", "//"))
        ):
            urls.add(node)
    return {"image_urls": urls, "saved_images": local}

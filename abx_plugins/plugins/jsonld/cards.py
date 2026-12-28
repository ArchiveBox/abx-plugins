"""Snapshot listings use only the host's already authorized inventory."""

import json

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


def template_context(slot, context):
    if slot == "sources":
        return {"jsonld_sources": ",".join(sources)}
    if slot != "snapshot_header" or context.get("STATIC_EXPORT"):
        return {}
    return {
        "graph_count": sum(
            path.lower().endswith(".jsonld") for path in context["output_files"]
        ),
    }

def static_preview_files(*, files, **kwargs):
    """Only the response index and LiteParse documents affect tile ordering."""
    yield "responses/index.jsonl"
    for name in files:
        if name.startswith("liteparse/") and name.lower().endswith(
            (".json", ".txt", ".md"),
        ):
            yield name


def template_context(slot, context):
    if slot != "saved_images" or not context.get("image_urls"):
        return {}

    from pathlib import Path
    from abx_plugins.plugins.base.filesystem import resolve_contained_file
    from .documents import (
        _encoded_responses_image_url,
        _index_responses_paths_for_html_images,
        _saved_response_records,
    )

    # Match the same redirects as HTML replay. Only return image bodies
    # present in the authorized inventory, never the complete network log.
    root = Path(context.get("output_dir") or context["snapshot"].output_dir)
    paths = (
        context.get("output_files", {})
        if context.get("STATIC_EXPORT")
        else {
            "responses/" + name
            for capture in context["image_captures"]
            if capture.plugin == "responses"
            for name in capture.output_files or {}
        }
    )
    if "responses/index.jsonl" not in paths:
        return {}
    try:
        with resolve_contained_file(root, "responses/index.jsonl") as (source, stat):
            if stat.st_size > 32 * 1024 * 1024:
                return {}
            records = _saved_response_records(source)
        if not records:
            return {}
        urls = {
            url: _encoded_responses_image_url(url, context["snapshot"].url)
            for url in context["image_urls"]
        }
        allowed = {
            path
            for path in paths
            if path.startswith("responses/all/")
            and len(path.split("/")) == 3
            and "\\" not in path
            and path.lower().endswith(
                (".jpg", ".jpeg", ".png", ".webp", ".gif", ".avif"),
            )
        }
        matches = _index_responses_paths_for_html_images(
            root,
            "",
            {key for key in urls.values() if key is not None},
            records=records,
            recorded_files=allowed.intersection,
        )
        return {
            "response_images": {
                url: matches[key] for url, key in urls.items() if key in matches
            },
        }
    except (OSError, ValueError, RecursionError):
        return {}

def template_context(slot, context):
    if slot not in ("grid_byline", "grid_cover"):
        return {}
    files = context["card"]["related_files"] or {}
    if slot == "grid_cover":
        return {
            "image": next(
                (
                    url
                    for path, url in files.items()
                    if path.startswith("seo/featured-image.")
                ),
                None,
            ),
        }
    return {
        "metadata": files.get("seo/seo.json"),
        "graph": files.get("jsonld/page.jsonld"),
    }

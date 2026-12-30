MEDIA_FOLDER = {
    "name": "📖 Articles",
    "position": 5,
    "rules": {"viewer": "articlegrid"},
}


def article_results(results, role_names):
    import sys

    providers = role_names("article")

    # Article providers save the reader document and its plain text. A styled
    # HTML shell, embedded images or metadata can be large even for a login
    # prompt. Require 500 bytes of extracted text on the same successful row.
    return results.filter(
        plugin__in=providers,
        status="succeeded",
        # JSON strings and SQLite's JSON null sort above numbers. Limit both
        # bounds to file sizes so unknown sizes cannot count as article text.
        **{
            "output_files__content.html__size__gt": 0,
            "output_files__content.html__size__lte": sys.maxsize,
            "output_files__content.txt__size__gte": 500,
            "output_files__content.txt__size__lte": sys.maxsize,
        },
    )


def snapshot_articles(results, output_plugin_order):
    """Choose one reader card per snapshot in detail stack order."""
    # Skip unrelated web manifests and break equal ranks by the saved result ID.
    results = results.only(
        "snapshot_id",
        "plugin",
        "output_size",
        "output_files",
        "output_str",
    )
    selected = {}
    for result in results.order_by():
        key = (
            output_plugin_order(result.plugin).sort_key(result.output_size),
            result.pk,
        )
        if result.snapshot_id not in selected or key < selected[result.snapshot_id][0]:
            selected[result.snapshot_id] = (key, result)
    return {pk: result for pk, (_, result) in selected.items()}


FILETYPES = {"article": {"filter": article_results, "select": snapshot_articles}}

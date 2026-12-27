from abx_plugins.plugins.networkgraph.views import is_boilerplate_url


def test_graph_ignores_shared_assets_and_widget_links():
    for url in (
        "http://www.w3.org/2000/svg",
        "http://www.w3.org/1999/xlink",
        "https://www.w3.org/",
        "https://www.w3.org/assets/logos/w3c/w3c-no-bars.svg",
        "https://schema.org/",
        "https://getbootstrap.com/",
        "https://disqus.com/?ref_noscript",
        "https://disqus.com/privacy-policy",
        "https://disqus.com/embed/comments/?f=acm-prod",
        "https://acm-prod.disqus.com/embed.js",
        "https://docs.disqus.com/help/83/",
        "https://fonts.gstatic.com",
        "https://cdn.jsdelivr.net/npm/bootstrap@5.3.3/dist/js/bootstrap.bundle.min.js",
        "https://creativecommons.org/licenses/by/4.0/legalcode.en",
        "https://www.reddit.com/submit?url=https://news.ycombinator.com/",
    ):
        assert is_boilerplate_url(url), url

    for url in (
        "https://getbootstrap.com/docs/5.3/components/buttons/",
        "https://blog.disqus.com/",
        "https://creativecommons.org/who-we-are/",
        "https://dl.acm.org/doi/10.1145/3607844",
        "https://www.reddit.com/r/MistralAI/",
        "https://www.w3.org.example.com/2000/svg",
    ):
        assert not is_boilerplate_url(url), url


def test_thumbnail_includes_saved_links_without_crawl_children():
    from abx_plugins.plugins.networkgraph.cards import graph_thumbnail

    neighbors = {
        "root": {"url": "https://archivebox.io/"},
        "parent": None,
        "children": [],
    }
    svg = str(
        graph_thumbnail(
            neighbors,
            [
                "https://archivebox.io/#docs",
                "https://schema.org/Article",
                "https://docs.archivebox.io/",
                "https://archive.org/about?x=<script>",
                "https://archive.org/about?x=<script>#more",
            ],
        ),
    )
    assert svg.count("<path ") == 2
    assert "docs.archivebox.io" in svg and "archive.org" in svg
    assert "schema.org" not in svg and "<script>" not in svg
    assert "&lt;script&gt;" in svg
    empty = str(graph_thumbnail(neighbors, []))
    assert "archivebox.io" in empty and "<path " not in empty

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
    import json
    import subprocess
    from pathlib import Path

    from abx_plugins.plugins.networkgraph.cards import link_filters

    script = Path(__file__).parents[1] / "static/card.js"
    # Run the same URL and label selection as both browser sizes.
    urls = [
        "https://archivebox.io/#docs",
        "https://schema.org/Article",
        "https://docs.archivebox.io/",
        "https://archive.org/about?x=<script>",
        "https://archive.org/about?x=<script>#more",
    ]
    result = subprocess.run(
        [
            "node",
            "-e",
            script.read_text()
            + """
const root = new URL("https://archivebox.io/");
const filters = JSON.parse(process.argv[1]);
const text = require("fs").readFileSync(0, "utf8");
console.log(JSON.stringify([pageLinks(root, text, filters, 6), pageLinks(root, "", filters, 6)]));
""",
            link_filters(),
        ],
        input="\n".join(json.dumps({"url": url}) for url in urls),
        capture_output=True,
        check=True,
        text=True,
    )
    nodes, empty = json.loads(result.stdout)
    assert [node["caption"] for node in nodes] == [
        "archivebox.io",
        "docs.archivebox.io",
        "archive.org",
    ]
    assert "schema.org" not in result.stdout and "<script>" not in result.stdout
    assert nodes[-1]["title"] == "https://archive.org/about?x=%3Cscript%3E"
    assert empty == [nodes[0]]

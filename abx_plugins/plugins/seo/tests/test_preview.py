from abx_plugins.plugins.seo.cards import template_context


def test_thumbnail_uses_saved_metadata(tmp_path):
    page = tmp_path / "page.html"
    for metadata in (
        '<meta property="og:image" content="/cover.png">',
        '<meta name="twitter:image" content="/cover.png">',
        '<script type="application/ld+json">{"image":{"url":"/cover.png"}}</script>',
        '<script type="application/ld+json">{"@type":"Article","image":"/other.png"}</script>'
        '<script type="application/ld+json">{"@graph":[{"@type":"Article","mainEntityOfPage":{"url":"/?page=2"},"image":"/other.png"},'
        '{"@type":"WebPage","mainEntityOfPage":{"url":"/#page"},"image":"/cover.png"}]}</script>',
        '<script type="application/ld+json">{"@type":"Article","@id":"#article","thumbnailUrl":"/cover.png"}</script>',
        '<script type="application/ld+json">[{"@type":"Article","mainEntityOfPage":"/?page=2","image":"/other.png"},{"@type":"WebPage","url":"/#page","image":"/cover.png"}]</script>',
        '<meta property="og:image:secure_url" content="/cover.png">',
        '<script type="application/ld+json">{"@type":"WebPage","image":{"url":"/cover.png"}}</script>',
        '<script type="application/ld+json">{"@graph":['
        '{"@type":"ImageObject","@id":"#logo","url":"/other.png"},'
        '{"@type":"WebPage","primaryImageOfPage":{"@id":"#primaryimage"}},'
        '{"@type":"ImageObject","@id":"#primaryimage","url":"/cover.png"}]}</script>',
        '<script type="application/ld+json">{"@type":"Article","image":[{"@id":"#primaryimage"}]}</script>'
        '<script type="application/ld+json">{"@type":"ImageObject","@id":"https://archivebox.io/#primaryimage","contentUrl":"/cover.png"}</script>',
    ):
        page.write_text("<title>ArchiveBox</title>" + metadata)
        context = {
            "url": "https://archivebox.io/",
            "output_dir": tmp_path,
            "output_str": "page.html",
            "output_files": {"page.html": {}},
        }
        social = template_context("snapshot_thumbnail", context)["social"]
        assert social["title"] == "ArchiveBox"
        assert social["image"] == "https://archivebox.io/cover.png"
    page.write_text(
        '<script type="application/ld+json">{"@graph":['
        '{"@type":"Article","image":{"@id":"#primaryimage"}},'
        '{"@type":"ImageObject","@id":"#logo","url":"/other.png"}]}</script>',
    )
    assert not template_context("snapshot_thumbnail", context)["social"]["image"]


def test_article_preview_only_uses_saved_seo_fields(tmp_path):
    import json

    folder = tmp_path / "seo"
    folder.mkdir()
    metadata = folder / "seo.json"
    context = {
        "url": "https://archivebox.io/",
        "output_dir": tmp_path,
        "output_files": {
            "seo/seo.json": {},
            "wget/archivebox.io/assets/social-card.png": {},
        },
        "article_outputs": ["content.html"],
        "output_path_raw": "content.html",
        "STATIC_EXPORT": True,
    }

    def preview():
        return template_context("snapshot_header", context).get("article")

    assert not preview()
    metadata.write_text("broken")
    assert not preview()
    metadata.write_text('{"description":"No article fields"}')
    assert not preview()
    metadata.write_text('{"title":"5.4M Solar Panels"}')
    assert preview() == {"title": "5.4M Solar Panels"}
    metadata.write_text('{"title":"ArchiveBox.io","og:title":"ArchiveBox"}')
    assert preview() == {"title": "ArchiveBox"}
    metadata.write_text('{"@graph":[{"@type":"Article","datePublished":"2021/12/01"}]}')
    assert preview() == {"published": "2021-12-01"}
    metadata.write_text('{"citation_publication_date":"2021/12/01"}')
    assert preview() == {"published": "2021-12-01"}
    metadata.write_text('{"citation_publication_date":"2021/02/29"}')
    assert not preview()
    metadata.write_text('{"article:published_time":"2021/02/29"}')
    assert not preview()
    metadata.write_text(
        json.dumps(
            {
                "og:title": ["ArchiveBox", "Other"],
                "article:author": "Nick Sweeting",
                "article:published_time": "2024-02-26T23:00:00-08:00",
                "og:image": "/assets/social-card.png",
            },
        ),
    )
    assert preview() == {
        "title": "ArchiveBox",
        "author": "Nick Sweeting",
        "published": "2024-02-26",
        "image": "wget/archivebox.io/assets/social-card.png",
    }
    context["output_files"]["seo/featured-image.webp"] = {}
    featured = preview()
    assert featured and featured["image"] == "seo/featured-image.webp"
    context["article_outputs"] = []
    assert not preview()
    # A metadata sidecar can be the only surviving reader output. It has
    # no article to display above the JSON viewer.
    context["output_files"]["article.json"] = {}
    assert not preview()


def test_live_reader_requests_seo_only_after_selection(tmp_path):
    from abx_plugins.plugins.seo.cards import snapshot_preview_metadata

    context = {
        "url": "https://dotat.at/@/2026-12-02-approx-count.html",
        "output_dir": tmp_path,
        "output_files": {"seo/seo.json": {}, "readability/content.html": {}},
        "article_outputs": ["readability/content.html"],
        "STATIC_EXPORT": False,
        "output_path_raw": "readability/article.json",
    }
    # Metadata and source files must never request the header.
    assert template_context("snapshot_header", context) == {}
    read = snapshot_preview_metadata["seo/seo.json"]
    assert read(
        b'{"title":"dotat.at","@graph":[{"@type":"Article","headline":"<em>Counting</em>","author":{"name":"Tony Finch"},"datePublished":"2026/12/02"}],"unused":42}',
        context["url"],
    ) == {
        "title": "Counting",
        "author": "Tony Finch",
        "published": "2026-12-02",
    }
    assert read(
        b'{"title":"Counting","description":"text","author":"Tony Finch","pubdate":"2026/12/02"}',
        context["url"],
    ) == {"title": "Counting", "author": "Tony Finch", "published": "2026-12-02"}
    assert read(
        b'{"article:author":"https://mossyskull.com/author/mjd/","author":"Michael J. DeLuca"}',
        context["url"],
    ) == {"author": "Michael J. DeLuca"}
    assert not read(b'{"author":"https://mossyskull.com/author/mjd/"}', context["url"])
    assert not read(
        b'{"@graph":[{"@type":"Organization","name":"ArchiveBox"}]}',
        context["url"],
    )
    assert not read(b"[]", context["url"])
    context["output_files"].pop("seo/seo.json")
    assert template_context("snapshot_header", context) == {}

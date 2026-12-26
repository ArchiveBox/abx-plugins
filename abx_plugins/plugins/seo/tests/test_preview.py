from abx_plugins.plugins.seo.presentation import template_context


def test_thumbnail_uses_saved_metadata(tmp_path):
    page = tmp_path / "page.html"
    for metadata in (
        '<meta property="og:image" content="/cover.png">',
        '<meta name="twitter:image" content="/cover.png">',
        '<script type="application/ld+json">{"image":{"url":"/cover.png"}}</script>',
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
        "archiveresults": [
            {"path": "defuddle/content.html"},
            {"path": "readability/content.html"},
        ],
    }

    def preview():
        return template_context("snapshot_header", context).get("article")

    assert not preview()
    metadata.write_text("broken")
    assert not preview()
    metadata.write_text('{"description":"No article fields"}')
    assert not preview()
    metadata.write_text('{"og:title":"ArchiveBox"}')
    assert preview() == {"title": "ArchiveBox"}
    metadata.write_text('{"citation_publication_date":"2021/12/01"}')
    assert preview() == {"published": "2021-12-01"}
    metadata.write_text('{"citation_publication_date":"2021/02/29"}')
    assert not preview()
    metadata.write_text(
        json.dumps(
            {
                "og:title": ["ArchiveBox", "Other"],
                "author": "Nick Sweeting",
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
    context["archiveresults"] = [{"path": "screenshot/screenshot.png"}]
    assert not preview()
    # A metadata sidecar can be the only surviving reader output. It has
    # no article to display above the JSON viewer.
    context["archiveresults"] = [{"path": "readability/article.json"}]
    assert not preview()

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

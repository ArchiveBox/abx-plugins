"""Check Kiwix URLs against paths served by kiwix-serve."""

import pytest

from abx_plugins.plugins.peers.app import kiwix


def test_collection_link():
    base = "https://browse.library.kiwix.org"
    book = "wikipedia_en_climate-change_mini_2026-10"
    path = f"/content/{book}/K%C3%B6ppen_climate_classification"
    assert kiwix.content_url(base, path, book) == base + path
    assert kiwix.content_url(base, path, "gutenberg_en_lcc-p_2026-03") == ""
    assert not kiwix.content_url(base, "https://kiwix.org" + path)
    assert not kiwix.content_url(base, "//kiwix.org" + path)
    assert not kiwix.content_url(base, "/content/" + book + "/%2e%2e/../search")


def test_kiwix_server():
    assert (
        kiwix.server("https://browse.library.kiwix.org/")
        == "https://browse.library.kiwix.org"
    )
    for url in (
        "file:///etc",
        "https://kiwix.org/?q=stack",
        "https://user@kiwix.org",
        "http://kiwix.org",
    ):
        with pytest.raises(ValueError):
            kiwix.server(url)


def test_internet_in_a_box():
    base = "https://iiab.live/kiwix"
    book = "wikipedia_en_all_maxi_2024-01"
    path = f"/kiwix/content/{book}/A/Water_security"
    assert kiwix.IIAB == base + "/content/" + book
    assert kiwix.content_url(base, path, book) == kiwix.IIAB + "/A/Water_security"
    assert not kiwix.content_url(base, path, "wikipedia_es_all_maxi_2024-05")
    assert kiwix.collection_icon(base, kiwix.IIAB + "/A/Kiwix") == (
        kiwix.IIAB + "/-/favicon"
    )


def test_gutenberg_collection_icon():
    base = "https://iiab.live/kiwix"
    book = base + "/content/gutenberg_en_all_2022-12"
    page = book + "/A/Adventures%20of%20Sherlock%20Holmes.48320.html"
    assert kiwix.collection_icon(base, page) == book + "/-/favicon"


def test_zimit_collection_icon():
    base = "https://kiwix.archivebox.io"
    book = "getbootstrap.com_en_all_2026-06"
    page = f"{base}/content/{book}/getbootstrap.com/docs/5.3/components/buttons/"
    assert kiwix.collection_icon(base, page) == (
        base + "/raw/" + book + "/meta/Illustration_48x48@1"
    )

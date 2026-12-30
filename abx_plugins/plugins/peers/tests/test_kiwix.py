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

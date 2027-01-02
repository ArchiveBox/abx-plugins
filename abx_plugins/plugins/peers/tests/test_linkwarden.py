"""Linkwarden public shares and authenticated collection URLs."""

import pytest

from abx_plugins.plugins.peers.app import bookmarks, linkwarden, publish


def test_linkwarden_collection(linkwarden_server):
    base = linkwarden_server
    assert linkwarden.collection(base + "/public/collections/105/") == (base, 105, True)
    assert linkwarden.collection(base + "/collections/105") == (base, 105, False)
    assert linkwarden.collection("https://cloud.linkwarden.app/") == (
        "https://cloud.linkwarden.app",
        None,
        False,
    )


@pytest.mark.parametrize(
    "url",
    [
        "https://bookmarks.gadgeteerza.co.za/public/collections/105/rss",
        "https://bookmarks.gadgeteerza.co.za/public/links/2275",
        "https://bookmarks.gadgeteerza.co.za/public/collections/105?search=linux",
        "https://cloud.linkwarden.app/collections/0",
        "https://cloud.linkwarden.app/collections/-1",
        "https://cloud.linkwarden.app/collections/../links",
        "https://cloud.linkwarden.app@bookmarks.gadgeteerza.co.za/public/collections/105",
    ],
)
def test_linkwarden_rejects_invalid_collection(url):
    with pytest.raises(ValueError):
        linkwarden.collection(url)


def test_linkwarden_collection_selection(linkwarden_server):
    # Choosing a collection in Manage must produce the same endpoint as
    # connecting directly, without letting a collection key supply a host.
    assert linkwarden.collection(linkwarden_server, "105") == linkwarden.collection(
        linkwarden_server + "/collections/105",
    )
    with pytest.raises(ValueError):
        linkwarden.collection(linkwarden_server, "https://cloud.linkwarden.app/")
    with pytest.raises(ValueError):
        linkwarden.collection(linkwarden_server, "../public/collections/105")


def test_linkwarden_tag_changes():
    # A bookmark and its snapshot may both change between worker runs.
    assert publish.merge_tags(
        local={"hacker-news", "wi-fi"},
        previous={"hacker-news"},
        remote={"linux"},
    ) == {"linux", "wi-fi"}
    # Removing a local tag must not immediately pull it back from the peer.
    assert publish.merge_tags(
        local={"linux"},
        previous={"linux", "wi-fi"},
        remote={"linux", "wi-fi"},
    ) == {"linux"}


def test_linkwarden_import_urls():
    assert bookmarks.import_url("https://archivebox.io/")
    for url in (
        "javascript:alert(1)",
        "file:///etc/hosts",
        "http://127.0.0.1/",
        "http://[::1]/",
        "http://localhost/",
        "https://user@github.com/",
        "https://github.com/\nhttps://archivebox.io/",
    ):
        assert not bookmarks.import_url(url)

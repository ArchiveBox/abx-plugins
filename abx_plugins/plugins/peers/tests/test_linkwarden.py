"""Linkwarden public shares and authenticated collection URLs."""

import pytest

from abx_plugins.plugins.peers.app import linkwarden


def test_linkwarden_collection():
    base = "https://bookmarks.gadgeteerza.co.za"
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

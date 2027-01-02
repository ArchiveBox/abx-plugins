"""Raindrop.io links and access to private bookmarks."""

import pytest

from abx_plugins.plugins.peers.app import raindrop


def test_raindrop_bookmark_url():
    assert raindrop.bookmark_url(57673442, 1586676440) == (
        "https://app.raindrop.io/my/57673442/item/1586676440"
    )
    # Unsorted is a real collection. Trash and the account-wide search
    # sentinel never identify a writable bookmark.
    assert raindrop.bookmark_url(-1, 1586676440).endswith("/my/-1/item/1586676440")
    for collection in (-99, 0, True, "57673442"):
        with pytest.raises(ValueError):
            raindrop.bookmark_url(collection, 1586676440)
    for bookmark in (-1, 0, True, "1586676440"):
        with pytest.raises(ValueError):
            raindrop.bookmark_url(57673442, bookmark)


def test_raindrop_access_token_required():
    with pytest.raises(ValueError, match="access token"):
        raindrop.request("", "raindrops/0")

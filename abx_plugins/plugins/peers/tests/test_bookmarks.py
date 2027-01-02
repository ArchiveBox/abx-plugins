"""Authenticated bookmark peers."""

import pytest


def test_bookmark_peer_addresses():
    from abx_plugins.plugins.peers.app import bookmarks

    for adapter in ("raindrop", "instapaper"):
        # A URL entered for one service must never receive another's saved token.
        with pytest.raises(ValueError):
            bookmarks.address(adapter, "https://archivebox.io")
    assert (
        bookmarks.address("karakeep", "http://127.0.0.1:18247/")
        == "http://127.0.0.1:18247"
    )

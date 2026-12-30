"""Browsertrix collection URLs and replay links from Webrecorder's public archive."""

import pytest

from abx_plugins.plugins.peers.app import browsertrix


def test_webrecorder_gallery():
    assert browsertrix.gallery(browsertrix.DEFAULT_URL, authenticated=False) == (
        browsertrix.CLOUD_URL,
        "webrecorder",
        "",
    )
    assert browsertrix.gallery(
        browsertrix.DEFAULT_URL + "/collections/webrecorder-websites/replay",
        authenticated=False,
    ) == (browsertrix.CLOUD_URL, "webrecorder", "webrecorder-websites")
    for url in (
        "http://app.browsertrix.com/explore/webrecorder",
        "https://webrecorder@app.browsertrix.com/explore/webrecorder",
        "https://app.browsertrix.com/orgs/webrecorder",
        "https://app.browsertrix.com/explore/../orgs",
        "https://app.browsertrix.com/explore/webrecorder?auth_bearer=",
    ):
        with pytest.raises(ValueError):
            browsertrix.gallery(url, authenticated=False)


def test_browsertrix_organization():
    assert browsertrix.gallery(browsertrix.CLOUD_URL, authenticated=True) == (
        browsertrix.CLOUD_URL,
        "",
        "",
    )
    assert browsertrix.gallery(
        browsertrix.CLOUD_URL + "/orgs/webrecorder/collections",
        authenticated=True,
    ) == (browsertrix.CLOUD_URL, "webrecorder", "")
    with pytest.raises(ValueError):
        browsertrix.gallery(browsertrix.DEFAULT_URL, authenticated=True)


def test_webrecorder_replay():
    address = browsertrix.DEFAULT_URL + "/collections/webrecorder-websites"
    assert browsertrix.replay(
        address,
        "https://docs.browsertrix.com/deploy/",
        "2024-05-11T04:12:01.285000Z",
    ) == (
        "https://app.browsertrix.com/explore/webrecorder/collections/webrecorder-websites"
        "/replay#url=https%3A%2F%2Fdocs.browsertrix.com%2Fdeploy%2F&ts=20240511041201"
    )

"""Browsertrix collection URLs and replay links from Webrecorder's public archive."""

import hashlib
from pathlib import Path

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


def test_local_browsertrix_organization():
    server = "http://127.0.0.1:18239"
    assert browsertrix.gallery(server, authenticated=True, local=True) == (
        server,
        "",
        "",
    )
    for authenticated, local in ((False, True), (True, False)):
        with pytest.raises(ValueError):
            browsertrix.gallery(server, authenticated=authenticated, local=local)
    with pytest.raises(ValueError):
        browsertrix.gallery(
            "http://app.browsertrix.com",
            authenticated=True,
            local=True,
        )


def test_browsertrix_tag_changes():
    # Both sides changed since the last successful upload.
    from abx_plugins.plugins.peers.app.publish import merge_tags

    assert merge_tags(
        local={"research", "audio"},
        previous={"research", "arxiv"},
        remote={"arxiv", "speech"},
    ) == {"audio", "speech"}


def test_browsertrix_wacz_download():
    # Exercise the same file and digest checks as a single-item download
    # with two independent, replayable WACZ recordings from the test suite.
    fixtures = Path(__file__).resolve().parents[4] / "tests/fixtures/replay"
    first = fixtures / "iframetest.wacz"
    other = fixtures / "caption.wacz"
    with first.open("rb") as recording:
        resource = dict(
            size=first.stat().st_size,
            hash=hashlib.file_digest(recording, "sha256").hexdigest(),
        )
        browsertrix.verify_wacz(recording, [resource])
        with other.open("rb") as replacement:
            resource["hash"] = hashlib.file_digest(replacement, "sha256").hexdigest()
        with pytest.raises(ValueError, match="checksum"):
            browsertrix.verify_wacz(recording, [resource])
        resource["size"] = other.stat().st_size
        with pytest.raises(ValueError, match="Incomplete"):
            browsertrix.verify_wacz(recording, [resource])

from urllib.parse import parse_qs, urlsplit

import pytest

from abx_plugins.plugins.peers.app import bittorrent
from abx_plugins.plugins.webtorrent import tracker


def test_webtorrent_trackers(info_hash):
    assert tracker.urls == (
        "wss://tracker.openwebtorrent.com",
        "wss://tracker.webtorrent.dev",
    )
    # A paste may include unrelated trackers. Only the chosen peer goes
    # back into the magnet opened by the user.
    digest = bittorrent.info_hash(
        f"magnet:?xt=urn:btih:{info_hash}&tr=wss://tracker.btorrent.xyz",
    )
    assert digest == info_hash
    assert bittorrent.info_hash(f'"magnet:?xt=urn:btih:{info_hash}"') == digest
    for url in tracker.urls:
        link = bittorrent.magnet(url, digest)
        assert parse_qs(urlsplit(link).query) == {
            "xt": ["urn:btih:" + info_hash],
            "tr": [url],
        }


def test_webtorrent_scrape(info_hash):
    # WebTorrent encodes bytes as a binary string, including control characters.
    assert tracker.scrape_request(info_hash) == {
        "action": "scrape",
        "info_hash": "\xdd\x82U\xec\xdc|\xa5_\xb0\xbb\xf8\x13#\xd8pb\xdb\x1fm\x1c",
    }
    with pytest.raises(ValueError):
        tracker.scrape("wss://tracker.btorrent.xyz", info_hash)


def test_webtorrent_enabled():
    import subprocess
    import textwrap

    # Use a separate process because Django installs the app registry once.
    # Toggling the collection setting must not require restarting the server.
    result = subprocess.run(
        [
            "uv",
            "run",
            "--no-sync",
            "python",
            "-c",
            textwrap.dedent("""
                from pathlib import Path
                import django
                from django.conf import settings
                from abx_plugins.plugins.peers.app.bittorrent import tracker_plugins
                from abx_plugins.plugins.webtorrent import tracker
                from abx_plugins.plugins.webtorrent.apps import AppConfig

                settings.configure(INSTALLED_APPS=["abx_plugins.plugins.webtorrent.apps.AppConfig"])
                django.setup()
                assert Path(AppConfig.path) == Path(tracker.__file__).parent
                assert tracker_plugins({"WEBTORRENT_ENABLED": False}) == {}
                assert tracker_plugins({"WEBTORRENT_ENABLED": True}) == {"webtorrent": tracker}
            """),
        ],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stdout + result.stderr

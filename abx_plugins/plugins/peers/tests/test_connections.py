"""Transport, discovery and share policy for the Peers plugin."""

from uuid import uuid4

import pytest

from abx_plugins.plugins.peers.app.archivebox import credential_url, identify, origin
from abx_plugins.plugins.peers.app.state import hostname, offer


def test_credentials_require_verified_transport():
    secure = "https://archivebox.io"
    assert credential_url(secure, {}) == secure
    for address in (
        "http://archivebox.io",
        "http://127.0.0.1:5797",
        "http://100.64.0.2:5797",
    ):
        with pytest.raises(ValueError):
            credential_url(address, {})
    assert (
        credential_url("http://127.0.0.1:5797", {"local": True})
        == "http://127.0.0.1:5797"
    )
    with pytest.raises(ValueError):
        credential_url("http://archivebox.io", {"local": True})


def test_server_identity_survives_a_rename():
    from importlib.metadata import version

    key = uuid4().hex
    data = dict(id="archivebox.io", key=key, version=version("abx-plugins"))
    assert identify(data) == data
    assert identify(dict(data, id="web.archivebox.io"))["key"] == key
    with pytest.raises(ValueError):
        identify(dict(data, key=data["id"]))


@pytest.mark.parametrize(
    "invalid",
    [
        "a b",
        "-archive",
        "archive-",
        "two..labels",
        "a" * 64,
        "a." * 127 + "a",
        "<b>",
        "https://archivebox.io",
    ],
)
def test_hostname_validation(invalid):
    with pytest.raises(ValueError):
        hostname(invalid)
    assert hostname("ArchiveBox.IO") == "archivebox.io"


def test_empty_filter_cannot_expand_access():
    with pytest.raises(ValueError):
        offer("specific", " ", "", 0)
    with pytest.raises(ValueError):
        offer("everything", "", "", 0)
    assert offer("none", "domain:fastapi.tiangolo.com", "", 1) == dict(
        share="none",
        query="",
        shownAs="",
        count=0,
    )


@pytest.mark.parametrize(
    "url",
    [
        "file:///etc",
        "http://user@localhost",
        "https://archivebox.io/admin/",
        "https://archivebox.io?arg=1",
    ],
)
def test_connections_require_server_origins(url):
    with pytest.raises(ValueError):
        origin(url)


def test_advertising_addresses():
    from abx_plugins.plugins.peers.app.discovery import interfaces

    bind = "127.0.0.1:15873"
    canonical = "http://localhost:15873"
    local = "http://" + bind
    addresses, lan, public = interfaces(bind, f"{canonical}/, {local}")
    assert addresses[0] == ["Server URL", canonical]
    assert [url for _, url in addresses] == [canonical, local]
    assert lan == []  # Loopback belongs only in the localhost row.
    assert public == ""

    assert not interfaces(bind, "https://127.0.0.1")[2]
    assert (
        interfaces(bind, "https://web.archivebox.io," + local)[2]
        == "https://web.archivebox.io"
    )


def test_tracker_lookup():
    from abx_plugins.plugins.peers.app.bittorrent import info_hash

    # Internet Archive's Big Buck Bunny torrent.
    digest = "68ab7e0045144c33878900df2c5cac0a2ec2dc5b"
    assert (
        info_hash(
            "magnet:?xt=urn:btih:"
            + digest
            + "&tr=http://bt1.archive.org:6969/announce",
        )
        == digest
    )
    assert info_hash("urn:btmh:1220" + digest) == ""
    assert not info_hash("magnet:?xt=urn:btih:")
    # https://blog.libtorrent.org/2020/09/bittorrent-v2/
    v2 = "caf1e1c30e81cb361b9ee167c4aa64228a7fa4fa9f6105232b28ad099f3a302e"
    assert info_hash("magnet:?xt=urn:btmh:1220" + v2 + "&dn=bittorrent-v2-test") == v2
    assert info_hash(v2) == v2


def test_openzim_scrape():
    from abx_plugins.plugins.peers.app.bittorrent import scrape_activity

    # Recorded tracker.openzim.org responses for the English Stack Overflow
    # ZIM and an Internet Archive WACZ hash absent from OpenZIM.
    stack = bytes.fromhex("7de573327cf037c4bfb161e8851b03c1f3596843")
    wacz = bytes.fromhex("db13677eb3dbec5524417fd6dbc040af29506db3")
    active = (
        b"d5:filesd20:"
        + stack
        + b"d8:completei63e10:downloadedi720e10:incompletei2eeee"
    )
    empty = (
        b"d5:filesd20:" + wacz + b"d8:completei0e10:downloadedi0e10:incompletei0eeee"
    )
    assert scrape_activity(active, stack) == "63 seeders · 2 leechers"
    assert not scrape_activity(empty, wacz)
    assert not scrape_activity(active, wacz)


def test_archive_today_history():
    from abx_plugins.plugins.peers.app.archives import capture_history

    # Actual capture times from the ArchiveBox repository TimeMap.
    dates = ["20251116124044", "20260222145851", "20260913084556"]
    rows = list(capture_history(dates))
    assert rows[0]["stats"] == "3 of 3"
    assert rows[0]["tags"] == ["Latest", "202 days later"]
    assert isinstance(rows[0]["preview"], dict) and isinstance(
        rows[-1]["preview"],
        dict,
    )
    assert rows[0]["preview"]["position"] == 94
    assert rows[-1]["preview"]["position"] == 6
    assert rows[-1]["tags"] == ["First capture"]
    assert list(capture_history([])) == []
    assert list(capture_history(dates[:1]))[0]["stats"] == "1 capture"


def test_archive_subjects():
    from abx_plugins.plugins.peers.app.archives import public_result

    url = "https://archive.org/details/open-weather-map-wather-conky-master_20220918"
    row = public_result(
        url,
        "Open Weather Map",
        url,
        tags=["software", "Linux", "linux", None, "conky"],
        size=2861603,
    )
    assert isinstance(row["metadata"], dict)
    assert row["metadata"]["tags"] == ["software", "Linux", "conky"]
    assert row["metadata"]["output_size"] == 2861603
    missing = public_result(url, "", url, size=-1)["metadata"]
    assert isinstance(missing, dict) and not missing["output_size"]


def test_kiwix_word_count():
    from abx_plugins.plugins.peers.app.archives import count_label

    assert count_label("1,508", "word") == "1,508 words"
    assert count_label("1,50", "word") == ""


def test_torznab_feed():
    from abx_plugins.plugins.peers.app.bittorrent import torznab_url

    url = "http://127.0.0.1:19719/api/v2.0/indexers/internetarchive/results/torznab/"
    assert torznab_url(url, local=True) == url
    with pytest.raises(ValueError):
        torznab_url(url, local=False)
    for invalid in (
        "http://archive.org/",
        "http://192.168.1.43:30118/",
        url + "?t=search",
        url + "#api",
        url.replace("127.0.0.1", "127.0.0.1@archive.org"),
    ):
        with pytest.raises(ValueError):
            torznab_url(invalid, local=True)


def test_external_sharing_requires_a_writable_destination():
    from abx_plugins.plugins.peers.app.publish import destination

    assert not destination("linkwarden", authenticated=False)
    assert not destination("browsertrix", authenticated=False)
    assert not destination("archiveorg", authenticated=True)
    assert "tags" in destination("linkwarden", authenticated=True)
    assert "WACZ" in destination("browsertrix", authenticated=True)
    assert "ZIM" in destination("kiwix", authenticated=False)
    assert "JSONL" in destination("bittorrent", authenticated=False)


def test_public_sharing_needs_an_enabled_tracker():
    from abx_plugins.plugins.peers.app.publish import destination, public_only

    assert public_only("kiwix")
    assert public_only("bittorrent")
    assert public_only("webtorrent")
    assert not destination("webtorrent", authenticated=False)
    assert "JSONL" in destination(
        "webtorrent",
        authenticated=False,
        trackers=("webtorrent",),
    )
    assert not public_only("linkwarden")
    assert not public_only("browsertrix")


def test_archived_files_stay_inside_the_snapshot(tmp_path):
    from pathlib import Path

    from abx_plugins.plugins.peers.app.publish import archived_file

    root = Path(__file__).resolve().parents[1]
    page = root / "templates/index.html"
    assert archived_file(root, "templates/index.html") == page
    assert archived_file(root, str(page)) is None
    assert archived_file(root, "templates/../templates/index.html") is None
    assert archived_file(root, "config.json") is None
    assert archived_file(root, "templates/missing.html") is None
    (tmp_path / "templates").symlink_to(page.parent)
    assert archived_file(tmp_path, "templates/index.html") is None


@pytest.mark.parametrize(
    "adapter,payload",
    [
        ("archiveorg", ""),
        ("archivetoday", ""),
        ("arquivo", ""),
        ("ghostarchive", ""),
        ("linkwarden", "tags"),
        ("karakeep", "tags"),
        ("raindrop", "tags"),
        ("instapaper", "tags"),
        ("browsertrix", "WACZ"),
        ("kiwix", "ZIM"),
        ("bittorrent", "JSONL"),
        ("webtorrent", "JSONL"),
    ],
)
def test_publishing_requires_authorization(adapter, payload):
    from abx_plugins.plugins.peers.app.publish import destination, public_only

    trackers = ("webtorrent",)
    authenticated = destination(adapter, authenticated=True, trackers=trackers)
    anonymous = destination(adapter, authenticated=False, trackers=trackers)
    assert bool(authenticated) == bool(payload)
    assert payload in authenticated
    assert anonymous == (authenticated if public_only(adapter) else "")

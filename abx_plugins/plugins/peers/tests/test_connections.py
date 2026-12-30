"""Transport, discovery and share policy for the Peers plugin."""

from uuid import uuid4

import pytest

from abx_plugins.plugins.peers.app.protocol import credential_url, identify, origin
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
    assert lan == [local]
    assert public == ""

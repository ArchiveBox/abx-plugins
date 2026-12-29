"""Round-trip the same encrypted messages used by the worker against real state files."""

import secrets
import stat
import time

import pytest
from nacl.exceptions import CryptoError

from abx_plugins.plugins.peers.protocol import (
    box,
    message,
    origin,
    receive,
    seal,
    unpack,
)
from abx_plugins.plugins.peers.state import hostname, listing, offer, profile, state


def test_independent_offers_and_private_identity(tmp_path):
    for server in ("sender", "recipient", "unrelated"):
        (tmp_path / server).mkdir()
    with state(tmp_path / "sender") as sender:
        sender["name"] = "research-library"
    with state(tmp_path / "recipient") as recipient:
        recipient["name"] = "reading-room"
    assert sender["key"] != recipient["key"]
    assert stat.S_IMODE((tmp_path / "sender/.peers/state.json").stat().st_mode) == 0o600
    assert set(profile(sender)) == {"id", "key", "version"}
    # LAN and Tailscale start on. Internet publication always requires opt-in.
    assert sender["advertise"] == [True, False, True]
    assert not listing(sender)["advertiseUrls"][2]
    peer = dict(
        **profile(recipient),
        session=secrets.token_hex(32),
        state="sent",
        **offer("specific", "domain:fastapi.tiangolo.com", "", 1),
    )
    cipher = box(sender, peer["key"])
    request: dict = dict(
        message(sender, peer),
        action="invite",
        nonce=secrets.token_hex(32),
        time=time.time(),
    )
    envelope = {"key": sender["key"], "payload": seal(cipher, request)}
    reply = unpack(cipher, receive(tmp_path / "recipient", envelope)["payload"])
    assert reply["state"] == "incoming" and reply["reply"] == request["nonce"]
    assert "addresses" not in reply and "offer" not in reply and "name" not in reply
    assert "addresses" not in request and request["offer"]["shownAs"] == ""
    with pytest.raises(ValueError, match="Expired"):
        receive(tmp_path / "recipient", envelope)
    with state(tmp_path / "recipient") as saved:
        row = listing(saved)["peers"][0]
        assert "session" not in row and "secret" not in listing(saved)
        assert row["received"] == 1 and row["offered"] == "specific"
        assert row["offeredQuery"] == "domain:fastapi.tiangolo.com"
        assert "share" not in row
        assert saved["key"] == recipient["key"]
    with state(tmp_path / "unrelated") as other:
        assert other["peers"] == {}
    with pytest.raises(CryptoError):
        receive(tmp_path / "unrelated", envelope)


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


def test_advertising_addresses(tmp_path):
    from abx_plugins.plugins.peers.discovery import interfaces

    bind = "127.0.0.1:15873"
    canonical = "http://localhost:15873"
    local = "http://" + bind
    with state(tmp_path) as data:
        assert listing(data)["advertiseUrls"] == ["", "", ""]
    addresses, lan, public = interfaces(bind, f"{canonical}/, {local}")
    assert addresses[0] == ["Server URL", canonical]
    assert [url for _, url in addresses] == [canonical, local]
    assert lan == [local]
    assert public == ""

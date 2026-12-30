"""Verify the actual DNS UPDATE wire data sent by the plugin."""

import dns.message
import dns.opcode
import dns.rdataclass
import pytest

from abx_plugins.plugins.peers.app.dnssd import registration, SERVICE, ZONE


def test_wide_area_bonjour():
    details = dict(
        id="misty-river",
        key="01a2c066008171a5be5c64b3ee927cc5",
        version="v1.0.0rc12",
    )

    def packet(url, remove=False):
        request = registration(details, url, remove=remove)
        message = dns.message.from_wire(request.to_wire())
        assert message.opcode() == dns.opcode.UPDATE
        assert message.question[0].name == ZONE
        return message.authority

    original = packet("https://web.archivebox.io")
    moved = packet("https://archivebox.io:5797")
    ptr, _, srv, _, txt = moved
    assert ptr.name == SERVICE
    assert ptr == original[0] and txt == original[4]
    assert next(iter(ptr)).target == srv.name == txt.name == original[2].name
    assert next(iter(srv)).target.to_text() == "archivebox.io."
    assert next(iter(srv)).port == 5797 and next(iter(original[2])).port == 443
    assert set(next(iter(txt)).strings) == {
        f"{k}={v}".encode() for k, v in details.items()
    }

    withdrawal = packet("https://archivebox.io:5797", remove=True)
    assert withdrawal[0].deleting == dns.rdataclass.NONE
    assert next(iter(withdrawal[0])).target == srv.name
    assert [r.name for r in withdrawal[1:]] == [srv.name, txt.name]
    assert all(r.deleting == dns.rdataclass.ANY for r in withdrawal[1:])


def test_advertise_requires_https():
    with pytest.raises(ValueError):
        registration({}, "http://archivebox.io")

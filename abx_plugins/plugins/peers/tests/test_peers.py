"""Real lease files and the DNS changes produced from them."""

import hashlib
import secrets
import time

import pytest

from abx_plugins.plugins.peers.hub.peers import (
    LEASE,
    active,
    endpoint,
    hostname,
    proof,
    update,
)
from abx_plugins.plugins.peers.hub.publish import changes, records

DOMAIN = "peers.archivebox.io"
ADDRESS = "web.archivebox.io:443"


def test_lease_lifecycle(tmp_path):
    path = tmp_path / "leases.json"
    start = time.time()
    status, receipt = update(path, DOMAIN, ADDRESS, remove=False)
    expires = receipt["expires"]
    assert isinstance(expires, int)
    assert status == "202 Accepted"
    assert int(start) + LEASE <= expires <= int(time.time()) + LEASE
    assert active(path, DOMAIN, expires - 1) == {ADDRESS: expires}
    assert active(path, DOMAIN, expires) == {}
    with pytest.raises(ValueError, match="domain mismatch"):
        active(path, "archivebox.io", start)
    status, renewed = update(path, DOMAIN, ADDRESS, remove=False)
    assert isinstance(renewed["expires"], int)
    assert status == "202 Accepted" and renewed["expires"] >= expires
    assert active(path, DOMAIN, start) == {ADDRESS: renewed["expires"]}
    assert update(path, DOMAIN, ADDRESS, remove=True)[1]["expires"] is None
    assert active(path, DOMAIN, start) == {}


def test_dns_sd_records_and_change_scope():
    wanted = list(records(DOMAIN, [ADDRESS]))
    assert changes(DOMAIN, [ADDRESS], []) == {"posts": wanted, "deletes": []}
    ptr, srv, txt = wanted
    assert [r["type"] for r in wanted] == ["PTR", "SRV", "TXT"]
    assert ptr["name"] == "_archivebox._tcp.peers.archivebox.io"
    assert ptr["content"] == srv["name"] == txt["name"]
    assert srv["data"] == dict(
        target="web.archivebox.io",
        port=443,
        priority=0,
        weight=0,
    )
    assert txt["content"] == '"txtvers=1"'
    assert all(r["ttl"] == 60 for r in wanted)
    assert changes(DOMAIN, [ADDRESS], wanted) == {"posts": [], "deletes": []}
    assert changes(DOMAIN, [], list(records("archivebox.io", [ADDRESS]))) == {
        "posts": [],
        "deletes": [],
    }
    assert changes(DOMAIN, [], [dict(ptr, comment="")]) == {"posts": [], "deletes": []}


def test_registration_proof_binds_domain_and_port():
    key = secrets.token_hex(32)
    digest = hashlib.sha256(key.encode()).hexdigest()
    assert proof(DOMAIN, ADDRESS, key) == f"archivebox={DOMAIN} {ADDRESS} {digest}"
    assert endpoint("WEB.archivebox.io.", 443) == ADDRESS


@pytest.mark.parametrize(
    "host",
    ["localhost", "127.0.0.1", "::1", "web..archivebox.io", "web.archivebox.io/"],
)
def test_invalid_targets(host):
    with pytest.raises(ValueError):
        hostname(host)


@pytest.mark.parametrize("port", [-1, 0, 65536, True])
def test_invalid_ports(port):
    with pytest.raises(ValueError):
        endpoint("web.archivebox.io", port)

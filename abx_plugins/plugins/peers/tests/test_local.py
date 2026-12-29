"""The private authority must follow the same lease lifecycle as the public zone."""

import json
import os
from pathlib import Path
import subprocess

from abx_plugins.plugins.peers.hub.local import zone_data
from abx_plugins.plugins.peers.hub.peers import active, update
from abx_plugins.plugins.peers.hub.publish import records

DOMAIN = "peers.archivebox.io"


def test_local_dns_sd_lease(tmp_path):
    path = tmp_path / "leases.json"
    address = "squash.peers.archivebox.io:5797"
    hosts = "squash IN A 127.0.0.1\n"
    _, receipt = update(path, DOMAIN, address, remove=False)
    assert isinstance(receipt["expires"], int)
    leases = active(path, DOMAIN, receipt["expires"] - 1)
    zone = zone_data(DOMAIN, leases, hosts)
    ptr, _, _ = records(DOMAIN, leases)
    instance = ptr["content"]
    assert hosts in zone
    assert "_services._dns-sd._udp IN PTR _archivebox._tcp\n" in zone
    assert f"_archivebox._tcp.{DOMAIN}. 60 IN PTR {instance}.\n" in zone
    assert f"{instance}. 60 IN SRV 0 0 5797 squash.{DOMAIN}.\n" in zone
    assert f'{instance}. 60 IN TXT "txtvers=1"\n' in zone
    expired = zone_data(DOMAIN, active(path, DOMAIN, receipt["expires"]), hosts)
    assert hosts in expired
    assert "_archivebox._tcp" not in expired


def test_local_compose_isolates_private_leases(tmp_path):
    result = subprocess.run(
        [
            "docker",
            "compose",
            "-f",
            "docker-compose.yml",
            "-f",
            "docker-compose.local.yml",
            "config",
            "--format",
            "json",
        ],
        cwd=Path(__file__).resolve().parents[1] / "hub",
        env={**os.environ, "PEERS_DOMAIN": DOMAIN, "HUB_DATA_DIR": str(tmp_path)},
        text=True,
        capture_output=True,
        check=True,
    )
    services = json.loads(result.stdout)["services"]
    assert services["peers"]["environment"]["PEERS_LOCAL_DNS"] == "coredns"
    ports = [port for service in services.values() for port in service.get("ports", [])]
    assert {(p["published"], p["protocol"]) for p in ports} == {
        ("5790", "tcp"),
        ("5788", "udp"),
        ("5788", "tcp"),
    }
    assert all(p["host_ip"] == "127.0.0.1" for p in ports)
    for service in services.values():
        for mount in service["volumes"]:
            assert mount["target"] != "/run/cloudflare"
            assert not Path(mount["source"]).is_relative_to(tmp_path / "peers")

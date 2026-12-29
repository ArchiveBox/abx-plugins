"""Identify addresses served on the local Tailscale interface."""

import json
import shutil
import subprocess
from ipaddress import ip_address, ip_network
from pathlib import Path
from urllib.parse import urlsplit

RANGES = (ip_network("100.64.0.0/10"), ip_network("fd7a:115c:a1e0::/48"))


def tailscale_ip(value):
    ip = ip_address(value)
    return any(ip in network for network in RANGES)


def status(addresses):
    # A carrier NAT address by itself isn't evidence of a tailnet. Require
    # a running local client AND an address the web server actually serves.
    candidates = {}
    for name, url in addresses:
        address = urlsplit(url).hostname
        if name != "Server URL" and address and tailscale_ip(address):
            candidates[address] = url
    if not candidates:
        return "", set()
    cli = (
        shutil.which("tailscale")
        or "/Applications/Tailscale.app/Contents/MacOS/Tailscale"
    )
    if not Path(cli).is_file():
        return "", set()
    try:
        result = subprocess.run(
            [cli, "status", "--json"],
            capture_output=True,
            timeout=3,
            check=True,
        )
        info = json.loads(result.stdout)
        if info["BackendState"] != "Running" or not info["Self"]["Online"]:
            return "", set()
        local = next((ip for ip in info["TailscaleIPs"] if ip in candidates), None)
        if not local:
            return "", set()
        # Externally shared devices may appear in status. Only send to
        # members of this network, never to subnet routes or public addresses.
        tailnet = info["CurrentTailnet"]
        suffix = (
            tailnet["MagicDNSSuffix"].rstrip(".")
            if tailnet.get("MagicDNSEnabled")
            else ""
        )
        members = set()
        for peer in (info.get("Peer") or {}).values():
            if not peer.get("Online") or peer.get("ShareeNode"):
                continue
            if suffix and not peer["DNSName"].rstrip(".").endswith("." + suffix):
                continue
            for ip in peer.get("TailscaleIPs") or []:
                if (
                    tailscale_ip(ip)
                    and ip_address(ip).version == ip_address(local).version
                ):
                    members.add(ip)
        return candidates[local], members
    except (OSError, subprocess.SubprocessError, ValueError, TypeError, KeyError):
        return "", set()

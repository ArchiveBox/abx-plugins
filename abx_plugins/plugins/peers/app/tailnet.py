"""Exchange private DNS-SD announcements between ArchiveBox servers on Tailscale."""

import json
import shutil
import socket
import subprocess
import time
from ipaddress import ip_address, ip_network
from pathlib import Path
from urllib.parse import urlsplit

from dns.flags import AA, QR
import dns.exception
import dns.message
import dns.rdatatype
import dns.rrset
from dns.rdtypes.IN.SRV import SRV
from dns.rdtypes.ANY.TXT import TXT

from .protocol import identify
from .state import profile, state

# Multicast doesn't cross Tailscale. Send unsolicited DNS-SD answers on
# ArchiveBox's UDP port, leaving the OS mDNS responder on 5353 alone.
PORT = 5797
SERVICE = "_archivebox._tcp.local."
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


def announcement(data, url, ttl):
    parts = urlsplit(url)
    name = data["id"] + "-" + data["key"][:8]
    instance = name + "." + SERVICE
    packet = dns.message.Message(id=0)
    packet.flags = int(QR | AA)
    packet.answer = [
        dns.rrset.from_text(SERVICE, ttl, "IN", "PTR", instance),
        dns.rrset.from_text(
            instance,
            ttl,
            "IN",
            "SRV",
            f"0 0 {parts.port or 80} {name}.local.",
        ),
        dns.rrset.from_text(
            instance,
            ttl,
            "IN",
            "TXT",
            " ".join(f'"{k}={v}"' for k, v in profile(data).items()),
        ),
    ]
    return packet.to_wire()


def read_announcement(packet, ip):
    answers = dns.message.from_wire(packet).answer
    srv = next(
        rr
        for rr in answers
        if rr.rdtype == dns.rdatatype.SRV and rr.name.to_text().endswith("." + SERVICE)
    )
    txt = next(
        rr for rr in answers if rr.name == srv.name and rr.rdtype == dns.rdatatype.TXT
    )
    service = next(value for value in srv if isinstance(value, SRV))
    props = next(value for value in txt if isinstance(value, TXT))
    identity = identify(dict(pair.decode().split("=", 1) for pair in props.strings))
    if not service.port:
        raise ValueError("Invalid port")
    # The tailnet authenticates the datagram's source. Never trust a URL or
    # DNS target in its payload to direct a request to another host.
    host = f"[{ip}]" if ":" in ip else ip
    return dict(
        **identity,
        url=f"http://{host}:{service.port}",
        source=3,
        state="available",
        expires=time.time() + min(srv.ttl, 30),
    )


class Tailnet:
    def __init__(self):
        self.sock = None
        self.url = ""
        self.members = set()
        self.next_update = 0
        self.advertising = False

    def close(self):
        if self.sock:
            self.sock.close()
            self.sock = None
        self.url = ""
        self.advertising = False

    def update(self, directory, addresses, enabled, *, browse):
        now = time.time()
        if now >= self.next_update or enabled != self.advertising and self.sock:
            self.next_update = now + 12
            url, self.members = status(addresses)
            if url != self.url:
                self.close()
                if url:
                    ip = ip_address(urlsplit(url).hostname or "")
                    sock = socket.socket(
                        socket.AF_INET6 if ip.version == 6 else socket.AF_INET,
                        socket.SOCK_DGRAM,
                    )
                    try:
                        sock.bind((str(ip), PORT))
                        sock.setblocking(False)
                        self.sock = sock
                        self.url = url
                    except OSError:
                        sock.close()
            with state(directory) as data:
                data["tailnetUrl"] = self.url
            if self.sock and (enabled or self.advertising):
                packet = announcement(data, url, 30 if enabled else 0)
                for address in self.members:
                    try:
                        self.sock.sendto(packet, (address, PORT))
                    except OSError:
                        continue
                self.advertising = enabled
        if not browse or not self.sock:
            return
        # Limit each batch so a busy tailnet cannot starve connection updates.
        for _ in range(128):
            try:
                packet, source = self.sock.recvfrom(1500)
            except OSError:
                break
            if source[0] not in self.members:
                continue
            try:
                remote = read_announcement(packet, source[0])
            except (
                dns.exception.DNSException,
                StopIteration,
                ValueError,
                TypeError,
                KeyError,
            ):
                continue
            key = remote["key"]
            with state(directory) as data:
                if (
                    key != data["key"]
                    and data["discovered"].get(key, {}).get("source") != 0
                ):
                    data["discovered"][key] = remote

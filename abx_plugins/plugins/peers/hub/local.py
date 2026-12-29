"""Serve the same DNS-SD leases locally without giving the registry DNS credentials."""

import os
import socket
import time
from pathlib import Path

from .peers import HEARTBEAT, REGISTRY, active, hostname
from .publish import records

ZONE = Path("/status/zone")
HOSTS = Path("/hosts/zone")


def zone_data(domain, leases, hosts):
    # Operators own the address and proof records. Only the lease publisher
    # writes the service records, so expiry also withdraws PTR, SRV and TXT.
    lines = [
        f"$ORIGIN {domain}.",
        "$TTL 60",
        "@ IN NS ns",
        "ns IN A 127.0.0.1",
        "b._dns-sd._udp IN PTR @",
        "db._dns-sd._udp IN PTR @",
    ]
    if hosts:
        lines.append(hosts)
    if leases:
        lines.append("_services._dns-sd._udp IN PTR _archivebox._tcp")
    for record in records(domain, leases):
        kind = record["type"]
        if kind == "SRV":
            data = record["data"]
            value = (
                f"{data['priority']} {data['weight']} {data['port']} {data['target']}."
            )
        else:
            value = record["content"] + ("." if kind == "PTR" else "")
        lines.append(f"{record['name']}. {record['ttl']} IN {kind} {value}")
    return "\n".join(lines) + "\n"


def main():
    import dns.exception
    import dns.message
    import dns.query
    import dns.zone
    from dns.rdtypes.ANY.SOA import SOA

    domain = hostname(os.environ["PEERS_DOMAIN"])
    previous = None
    serial = int(time.time())
    if ZONE.exists():
        zone = dns.zone.from_file(str(ZONE), origin=domain + ".", allow_include=False)
        soa = zone.find_rdataset("@", "SOA")
        serial = next(record.serial for record in soa if isinstance(record, SOA))
    HEARTBEAT.unlink(missing_ok=True)
    query = dns.message.make_query(domain + ".", "SOA")
    while True:
        leases = active(REGISTRY, domain, time.time()) if REGISTRY.exists() else {}
        data = zone_data(domain, leases, HOSTS.read_text() if HOSTS.exists() else "")
        if data != previous:
            # CoreDNS reloads only on SOA serial changes. Validate a complete
            # zone first and replace atomically, including after a restart.
            serial = max(serial + 1, int(time.time()))
            content = f"@ 60 IN SOA ns hostmaster {serial} 60 30 3600 60\n" + data
            dns.zone.from_text(content, origin=domain + ".", allow_include=False)
            temporary = ZONE.with_suffix(".tmp")
            temporary.write_text(content)
            temporary.replace(ZONE)
            previous = data
        # The publisher may start before CoreDNS, or CoreDNS may reject a
        # reload. Only advertise health once the live zone matches disk.
        try:
            reply = dns.query.udp(
                query,
                socket.gethostbyname("coredns"),
                port=1053,
                timeout=1,
            )
            if reply.answer and any(
                isinstance(record, SOA) and record.serial == serial
                for record in reply.answer[0]
            ):
                HEARTBEAT.touch()
        except (dns.exception.DNSException, OSError):
            HEARTBEAT.unlink(missing_ok=True)
        time.sleep(1)


if __name__ == "__main__":
    main()

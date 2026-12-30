"""Wide-Area Bonjour for ArchiveBox using DNS UPDATE and DNS-SD."""

from urllib.parse import urlsplit

import dns.exception
import dns.name
import dns.query
import dns.rcode
import dns.resolver
import dns.update

from .archivebox import identify, origin

ZONE = dns.name.from_text("peers.archivebox.io.")
SERVICE = dns.name.from_text("_archivebox._tcp", origin=ZONE)


def service_name(name, key):
    # The same instance must be resolvable after a move. Use a single DNS
    # label and disambiguate identical word pairs using the existing peer ID.
    return name.replace(".", "-")[:46] + "-" + key[-16:]


def registration(details, url, *, remove=False):
    target = urlsplit(url)
    if target.scheme != "https" or not target.hostname:
        raise ValueError("Use an HTTPS server URL for internet advertising.")
    instance = dns.name.from_text(
        service_name(details["id"], details["key"]),
        origin=SERVICE,
    )
    update = dns.update.Update(ZONE)
    if remove:
        # Delete just our PTR value. All service instances share the owner.
        update.delete(SERVICE, "PTR", instance.to_text())
        update.delete(instance, "SRV")
        update.delete(instance, "TXT")
    else:
        update.add(SERVICE, 60, "PTR", instance.to_text())
        update.replace(
            instance,
            60,
            "SRV",
            f"0 0 {target.port or 443} {target.hostname}.",
        )
        update.replace(
            instance,
            60,
            "TXT",
            " ".join(f'"{k}={v}"' for k, v in details.items()),
        )
    return update


def primary_address():
    # The SOA names the server that accepts dynamic updates for the zone.
    primary = next(iter(dns.resolver.resolve(ZONE, "SOA", lifetime=4))).mname
    return next(iter(dns.resolver.resolve(primary, "A", lifetime=4))).address


def publish(details, url, *, remove=False):
    reply = dns.query.tcp(
        registration(details, url, remove=remove),
        primary_address(),
        timeout=5,
    )
    if reply.rcode() != dns.rcode.NOERROR:
        raise ValueError(dns.rcode.to_text(reply.rcode()))


def resolve(name, resolver):
    for srv in resolver.resolve(name, "SRV", lifetime=4):
        if srv.port and srv.target != dns.name.root:
            yield origin(
                f"https://{srv.target.to_text(omit_final_dot=True)}:{srv.port}",
            )


def authority():
    # Some split DNS resolvers treat every PTR as an address reverse lookup.
    # Ask the zone primary for the service PTRs so they reach DNS-SD intact.
    resolver = dns.resolver.Resolver(configure=False)
    resolver.nameservers = [primary_address()]
    return resolver


def browse():
    # Discovery reads only DNS records. Contact a server over HTTP when
    # the administrator actually requests a connection.
    resolver = authority()
    # Removing the last instance also removes the PTR owner. An empty
    # authoritative zone is reachable even when that owner does not exist.
    try:
        records = resolver.resolve(SERVICE, "PTR", lifetime=4, raise_on_no_answer=False)
    except dns.resolver.NXDOMAIN:
        return
    for ptr in records:
        if ptr.target.parent() != SERVICE:
            continue
        try:
            txt = next(iter(resolver.resolve(ptr.target, "TXT", lifetime=4)))
            details = identify(dict(v.decode().split("=", 1) for v in txt.strings))
            if ptr.target[0].decode() != service_name(details["id"], details["key"]):
                continue
            url = next(resolve(ptr.target, resolver))
        except (dns.exception.DNSException, ValueError, KeyError, StopIteration):
            continue
        yield dict(**details, url=url, source=1, state="available")

"""Browse on demand and publish DNS-SD when the local configuration changes."""

import logging
import signal
import socket
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from ipaddress import ip_address
from threading import Event, Thread
from urllib.parse import urlsplit

import django
import dns.exception
import psutil
from django.conf import settings
from django.core.cache import caches
from zeroconf import ServiceBrowser, ServiceInfo, ServiceStateChange, Zeroconf

from . import dnssd, tailnet
from .archivebox import ERRORS, PATH, credential_url, fetch, identify, origin
from .state import identity, profile

SERVICE = "_archivebox._tcp.local."
stop = Event()


def interfaces(bind, base):
    host, port = bind.rsplit(":", 1)
    host = host.strip("[]")
    # The first origin is canonical. Extra origins are useful for an approved
    # peer reconnecting on a different network, never for public registration.
    configured = [item.strip() for item in base.split(",") if item.strip()]
    origins = [origin(u if "://" in u else "http://" + u) for u in configured]
    canonical = origins[0] if origins else ""
    # A configured URL may also be a local interface. Keep its order and network name.
    seen = dict.fromkeys(origins, "Server URL")
    for name, entries in psutil.net_if_addrs().items():
        for entry in entries:
            if entry.family not in (socket.AF_INET, socket.AF_INET6):
                continue
            ip = ip_address(entry.address.split("%")[0])
            if ip.is_link_local or ip.is_unspecified or ip.is_multicast:
                continue
            if host in ("0.0.0.0", "::"):
                if ip.is_loopback or (host == "0.0.0.0" and ip.version == 6):
                    continue
            elif str(ip) != host and not (host == "localhost" and ip.is_loopback):
                continue
            url = origin(f"http://{f'[{ip}]' if ip.version == 6 else ip}:{port}")
            seen[url] = name
    addresses = [[name, url] for url, name in seen.items()][:16]
    # Keep Tailscale addresses out of multicast records even when the client
    # is restarting. The copy button must use the same URL as the LAN record.
    lan = [
        url
        for name, url in addresses
        if name != "Server URL"
        and not ip_address(str(urlsplit(url).hostname)).is_loopback
        and not tailnet.tailscale_ip(urlsplit(url).hostname)
    ]
    # HTTPS alone doesn't turn loopback or a private network into a WAN address.
    host = urlsplit(canonical).hostname or ""
    try:
        public = ip_address(host).is_global
    except ValueError:
        public = "." in host and not host.endswith((".localhost", ".local", ".ts.net"))
    return (
        addresses,
        lan,
        canonical if public and canonical.startswith("https://") else "",
    )


def reachable(data, url):
    # A configured IP alone does not show that Django accepts this Host header.
    # Check our own identity only when presenting the copyable addresses.
    if url:
        try:
            if fetch(url + PATH, loopback=True)["key"] == data["key"]:
                return url
        except ERRORS:
            pass
    return ""


def measure(data, peer):
    # Opening Manage is the only reason to time alternate addresses. A
    # read-only request must never modify the connection or its grants.
    def latency(url):
        start = time.monotonic()
        try:
            reply = fetch(
                credential_url(url, data) + PATH,
                loopback=data.get("local", False),
            )
            if identify(reply)["key"] == peer.pk.hex:
                return url, max(1, round(1000 * (time.monotonic() - start)))
        except ERRORS:
            pass

    with ThreadPoolExecutor(max_workers=8) as pool:
        times = dict(result for result in pool.map(latency, peer.addresses) if result)
    caches["progress"].set("latency:" + peer.pk.hex, times, 300)


def multicast(data):
    return Zeroconf(interfaces=["127.0.0.1"]) if data.get("local") else Zeroconf()


def browse(data):
    # LAN replies arrive asynchronously. Give the initial multicast query
    # time to finish even when the WAN resolver answers immediately.
    data["discovered"] = {}

    def found(zeroconf, service_type, name, state_change):
        if state_change == ServiceStateChange.Removed:
            return
        info = zeroconf.get_service_info(service_type, name, timeout=1000)
        if not info:
            return
        try:
            remote = identify(info.decoded_properties)
            url = origin(info.decoded_properties["url"])
            ip = urlsplit(url).hostname
            if ip in info.parsed_addresses() and remote["key"] != data["key"]:
                source = 3 if ip in data.get("members", ()) else 0
                data["discovered"][remote["key"]] = dict(
                    remote,
                    url=url,
                    source=source,
                    state="available",
                )
        except ERRORS:
            return

    with multicast(data) as zc:
        browser = ServiceBrowser(zc, SERVICE, handlers=[found])
        started = time.monotonic()
        try:
            for item in dnssd.browse():
                if item["key"] != data["key"]:
                    data["discovered"].setdefault(item["key"], item)
            data["directoryAvailable"] = True
        except (OSError, dns.exception.DNSException):
            data["directoryAvailable"] = False
        finally:
            stop.wait(max(0, 1 - (time.monotonic() - started)))
            browser.cancel()
    caches["progress"].set(
        "peers:browse",
        (data["discovered"], data["directoryAvailable"]),
        60,
    )


def resolve(data, peer):
    # Only called after the known routes failed. An unauthenticated service
    # record must never redirect a bearer token to an unrelated TLS host.
    name = dnssd.service_name(peer.name, peer.pk.hex)
    hosts = {
        urlsplit(url).hostname for url in peer.addresses if url.startswith("https://")
    }
    if hosts:
        try:
            for url in dnssd.resolve(
                name + "." + dnssd.SERVICE.to_text(),
                dnssd.authority(),
            ):
                if urlsplit(url).hostname in hosts:
                    yield url
        except (OSError, dns.exception.DNSException):
            pass
    if data.get("local") or data.get("members"):
        with multicast(data) as zc:
            info = zc.get_service_info(SERVICE, name + "." + SERVICE, timeout=1500)
            if info and info.decoded_properties.get("key") == peer.pk.hex:
                for ip in info.parsed_addresses():
                    if ip in data.get("members", ()) or (
                        data.get("local") and ip == "127.0.0.1"
                    ):
                        yield f"http://{'[' + ip + ']' if ':' in ip else ip}:{info.port}"


def main(bind, base):
    django.setup()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    address, port = bind.rsplit(":", 1)
    local = address.strip("[]") in ("127.0.0.1", "localhost", "::1")
    host = address.strip("[]")
    localhost = ""
    if local or host in ("0.0.0.0", "::"):
        loopback = "[::1]" if host in ("::", "::1") else "127.0.0.1"
        localhost = origin(f"http://{loopback}:{port}")
    cache = caches["progress"]
    published = previous = previous_members = None
    error = ""
    from .publish import run

    # Uploads must not block the DNS-SD heartbeat or the request that
    # changes a grant. The supervisor owns this worker and its seeders.
    publisher = Thread(target=run, args=(stop,), daemon=True)
    with ExitStack() as announced:
        try:
            while not stop.is_set():
                if publisher.ident is not None and not publisher.is_alive():
                    raise RuntimeError("Peer publishing stopped.")
                enabled = settings.ARCHIVEBOX_HOST.request_config()["PEERS_ENABLED"]
                addresses, lan, public = interfaces(bind, base)
                data = identity()
                # Membership can change without a local address change. Only
                # the serving address affects multicast registration.
                tail, members = tailnet.status(addresses) if enabled else ("", set())
                current = enabled, data, addresses, tail
                if current == previous and members == previous_members and not error:
                    stop.wait(4)
                    continue
                advertise_lan, internet, advertise_tail = data["advertise"]
                details = profile(data)
                if current != previous:
                    announced.close()
                    name = dnssd.service_name(data["id"], data["key"])
                    # Separate records keep tailnet addresses off the LAN.
                    for urls in (
                        lan if advertise_lan else [],
                        [tail] if tail and advertise_tail else [],
                    ):
                        if not enabled or not urls:
                            continue
                        ips = [str(urlsplit(u).hostname) for u in urls]
                        zc = announced.enter_context(Zeroconf(interfaces=ips))
                        info = ServiceInfo(
                            SERVICE,
                            name + "." + SERVICE,
                            server=name + ".local.",
                            port=int(port),
                            parsed_addresses=ips,
                            properties=dict(details, url=urls[0]),
                        )
                        zc.register_service(info)
                    previous = current
                previous_members = members
                # Only successful updates change published. A failed change
                # remains pending on the next poll without restarting multicast.
                wanted = (details, public) if enabled and internet and public else None
                error = ""
                try:
                    if published and published != wanted:
                        dnssd.publish(*published, remove=True)
                        published = None
                    if wanted and wanted != published:
                        dnssd.publish(*wanted)
                        published = wanted
                except (OSError, ValueError, dns.exception.DNSException):
                    logging.exception("DNS UPDATE failed")
                    error = "Could not update internet advertising."
                if enabled:
                    status = dict(
                        addresses=addresses,
                        members=list(members),
                        local=local,
                        localhostUrl=localhost,
                        lanUrls=lan,
                        public=public,
                        lanUrl=lan[0] if lan else "",
                        tailnetUrl=tail,
                        error=error,
                    )
                    cache.set("peers:discovery", status, None)
                else:
                    cache.delete_many(["peers:discovery", "peers:browse"])
                # Local credentials require the loopback bind decision above.
                # Starting earlier reports a failed sync on every cold start.
                if publisher.ident is None:
                    publisher.start()
                stop.wait(4)
        finally:
            stop.set()
            if publisher.ident is not None:
                publisher.join()
            cache.delete_many(["peers:discovery", "peers:browse"])
            if published:
                dnssd.publish(*published, remove=True)


if __name__ == "__main__":
    main(*sys.argv[1:])

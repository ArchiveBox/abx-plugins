"""Browse on demand and publish DNS-SD when the local configuration changes."""

import logging
import signal
import socket
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from ipaddress import ip_address
from threading import Event
from urllib.parse import urlsplit

import django
import dns.exception
import psutil
from django.conf import settings
from django.core.cache import caches
from zeroconf import ServiceBrowser, ServiceInfo, ServiceListener, Zeroconf

from . import dnssd, tailnet
from .protocol import ERRORS, fetch, identify, origin, credential_url, PATH
from .state import profile, identity
from .tailnet import tailscale_ip

SERVICE = "_archivebox._tcp.local."
stop = Event()


def interfaces(bind, base):
    host, port = bind.rsplit(":", 1)
    host = host.strip("[]")
    # The first origin is canonical. Extra origins are useful for an approved
    # peer reconnecting on a different network, never for public registration.
    items = []
    for entry in base.split(","):
        url = entry.strip()
        if url:
            items.append(
                ["Server URL", origin(url if "://" in url else "http://" + url)],
            )
    canonical = items[0][1] if items else ""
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
            items.append([name, url])
    # A configured BASE_URL often points directly at a listening interface.
    seen = {}
    for name, url in items:
        seen[url] = name
    addresses = [[name, url] for url, name in seen.items()][:16]
    # Keep Tailscale addresses out of multicast records even when the client
    # is restarting. The copy button must use the same URL as the LAN record.
    lan = [
        url
        for name, url in addresses
        if name != "Server URL" and not tailscale_ip(urlsplit(url).hostname)
    ]
    return addresses, lan, canonical if canonical.startswith("https://") else ""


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


class Listener(ServiceListener):
    def __init__(self, data):
        self.data = data

    def add_service(self, zc, type_, name):
        info = zc.get_service_info(type_, name, timeout=1000)
        if not info:
            return
        try:
            remote = identify(info.decoded_properties)
            url = origin(info.decoded_properties["url"])
            ip = urlsplit(url).hostname
            if ip not in info.parsed_addresses():
                return
            source = 3 if ip in self.data.get("members", ()) else 0
            if remote["key"] != self.data["key"]:
                self.data["discovered"][remote["key"]] = dict(
                    **remote,
                    url=url,
                    source=source,
                    state="available",
                )
        except ERRORS:
            return

    update_service = add_service

    def remove_service(self, zc, type_, name):
        pass


def browse(data):
    # LAN replies arrive asynchronously. Give the initial multicast query
    # time to finish even when the WAN resolver answers immediately.
    data["discovered"] = {}
    local = data.get("local", False)
    with Zeroconf(interfaces=["127.0.0.1"]) if local else Zeroconf() as zc:
        browser = ServiceBrowser(zc, SERVICE, Listener(data))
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
        "peers:browse", (data["discovered"], data["directoryAvailable"]), 60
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
                name + "." + dnssd.SERVICE.to_text(), dnssd.authority()
            ):
                if urlsplit(url).hostname in hosts:
                    yield url
        except (OSError, dns.exception.DNSException):
            pass
    if data.get("local") or data.get("members"):
        with (
            Zeroconf(interfaces=["127.0.0.1"]) if data.get("local") else Zeroconf()
        ) as zc:
            info = zc.get_service_info(SERVICE, name + "." + SERVICE, timeout=1500)
            if info and info.decoded_properties.get("key") == peer.pk.hex:
                for ip in info.parsed_addresses():
                    if ip in data.get("members", ()) or (
                        data.get("local") and ip == "127.0.0.1"
                    ):
                        yield f"http://{'[' + ip + ']' if ':' in ip else ip}:{info.port}"


def main(directory, bind, base):
    django.setup()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    local = bind.rsplit(":", 1)[0].strip("[]") in ("127.0.0.1", "localhost", "::1")
    announced = []
    published = previous = None
    try:
        while not stop.is_set():
            enabled = settings.ARCHIVEBOX_HOST.request_config()["PEERS_ENABLED"]
            addresses, lan, public = interfaces(bind, base)
            data = identity()
            # This compares only local settings and interfaces. An unchanged
            # server never sends an UPDATE or queries other ArchiveBox hosts.
            current = enabled, data, addresses
            if current != previous:
                previous = current
                for zc in announced:
                    zc.close()
                announced.clear()
                tail, members = tailnet.status(addresses) if enabled else ("", set())
                advertise_lan, internet, advertise_tail = data["advertise"]
                details = profile(data)
                name = dnssd.service_name(data["id"], data["key"])
                if enabled:
                    for urls in (
                        lan if advertise_lan else [],
                        [tail] if tail and advertise_tail else [],
                    ):
                        if not urls:
                            continue
                        ips = [str(urlsplit(u).hostname) for u in urls]
                        zc = Zeroconf(interfaces=ips)
                        announced.append(zc)
                        zc.register_service(
                            ServiceInfo(
                                SERVICE,
                                name + "." + SERVICE,
                                server=name + ".local.",
                                port=int(bind.rsplit(":", 1)[1]),
                                parsed_addresses=ips,
                                properties=dict(details, url=urls[0]),
                            )
                        )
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
                    caches["progress"].set(
                        "peers:discovery",
                        dict(
                            addresses=addresses,
                            members=list(members),
                            local=local,
                            public=public,
                            lanUrl=lan[0] if lan else "",
                            tailnetUrl=tail,
                            error=error,
                        ),
                        None,
                    )
                else:
                    caches["progress"].delete_many(["peers:discovery", "peers:browse"])
            stop.wait(4)
    finally:
        for zc in announced:
            zc.close()
        caches["progress"].delete_many(["peers:discovery", "peers:browse"])
        if published:
            dnssd.publish(*published, remove=True)


if __name__ == "__main__":
    main(*sys.argv[1:])

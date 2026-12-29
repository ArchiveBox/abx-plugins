"""Browse DNS-SD, renew opt-in advertisements and refresh approved peers."""

import django
from django.db import transaction
from django.utils import timezone
import logging
import signal
import socket
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from ipaddress import ip_address
from threading import Event
from urllib.parse import urlsplit

import dns.exception
import dns.resolver
import dns.name
import psutil
from zeroconf import ServiceBrowser, ServiceInfo, ServiceListener, Zeroconf

from .protocol import ERRORS, exchange, fetch, identify, lookup, origin, remember
from django.core.cache import caches
from .state import profile, state, live, identity

from .tailnet import SERVICE, Tailnet, tailscale_ip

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


class Listener(ServiceListener):
    def __init__(self, directory):
        self.directory = directory
        self.keys = {}

    def add_service(self, zc, type_, name):
        info = zc.get_service_info(type_, name, timeout=1500)
        if not info:
            return
        try:
            props = info.decoded_properties
            remote = identify(props)
            url = origin(props["url"])
            if urlsplit(url).hostname not in info.parsed_addresses():
                return
            key = remote["key"]
            with state(self.directory) as data:
                if key != data["key"]:
                    self.keys[name] = key
                    data["discovered"][key] = dict(
                        **remote,
                        url=url,
                        source=0,
                        state="available",
                        expires=time.time() + info.other_ttl,
                    )
        except ERRORS:
            return

    def update_service(self, zc, type_, name):
        self.add_service(zc, type_, name)

    def remove_service(self, zc, type_, name):
        key = self.keys.pop(name, None)
        with state(self.directory) as data:
            if data["discovered"].get(key, {}).get("source") == 0:
                del data["discovered"][key]


def sync(directory, data, peer, measure):
    from .models import Peer

    timings = {}
    for url in peer.addresses:
        try:
            remote, ms = exchange(data, peer, url)
            if not timings and remote["state"] == "gone":
                peer.revoke()
                return
            timings[url] = ms
            if remote["state"] == "connected" and len(timings) == 1:
                remember(remote)
                urls = [origin(u) for u in remote["addresses"][:16]]
                urls = list(dict.fromkeys([url, *urls]))
                # Heartbeats must not rewrite a connection on every poll.
                seen = peer.last_seen.timestamp() if peer.last_seen else 0
                same = urls == peer.addresses and remote["id"] == peer.name
                if same and not measure and time.time() - seen < 20:
                    return
                with transaction.atomic():
                    current = Peer.objects.get(pk=peer.pk, user_id=peer.user_id)
                    if current.name != remote["id"]:
                        current.rename(remote["id"])
                    current.status = "connected"
                    current.last_seen = timezone.now()
                    current.version = remote["version"]
                    current.addresses = urls
                    current.save()
            if not measure:
                return
        except ERRORS:
            continue
    if measure:
        caches["progress"].set("latency:" + peer.pk.hex, timings, 40)


def browse_dns(registry):
    # A published lease can still be found via DNS-SD during a registry
    # outage. Only follow instance names in this service's namespace.
    service = dns.name.from_text(
        "_archivebox._tcp." + urlsplit(registry).hostname + ".",
    )
    targets = set()
    for record in list(dns.resolver.resolve(service, "PTR", lifetime=3))[:32]:
        if not record.target.is_subdomain(service):
            continue
        try:
            for server in dns.resolver.resolve(record.target, "SRV", lifetime=3):
                targets.add(
                    f"{server.target.to_text(omit_final_dot=True)}:{server.port}",
                )
        except dns.exception.DNSException:
            continue
    return targets


def internet(directory, registry):
    reachable = False
    targets = set()
    try:
        directory_info = fetch(registry, public=True)
        leases = directory_info["leases"]
        if isinstance(leases, dict) and directory_info.get("publisher_healthy"):
            targets = {
                address
                for address, expiry in list(leases.items())[:32]
                if expiry > time.time()
            }
            reachable = True
    except ERRORS:
        logging.debug("Peer directory unavailable", exc_info=True)
    if not reachable:
        try:
            targets = browse_dns(registry)
            reachable = bool(targets)
        except dns.exception.DNSException:
            logging.debug("Peer DNS-SD unavailable", exc_info=True)
    with state(directory) as data:
        data["directoryAvailable"] = reachable
    for address in sorted(targets):
        try:
            remote = lookup("https://" + address, 1)
            with state(directory) as data:
                key = remote["key"]
                if key != data["key"] and data["discovered"].get(key, {}).get(
                    "source",
                ) not in (0, 3):
                    data["discovered"][key] = remote
        except ERRORS:
            continue


def advertise(directory, registry, data):
    enabled = data["advertise"][1]
    url = urlsplit(data.get("published") or data.get("public", ""))
    if not url.hostname:
        return
    try:
        result = fetch(
            f"{registry}/{url.hostname}/{url.port or 443}",
            method="PUT" if enabled else "DELETE",
            token=data["registration"],
            public=True,
        )
        with state(directory) as current:
            current.update(
                published=url.geturl() if enabled else "",
                renew=result["expires"] - 600 if enabled else 0,
                error="",
            )
    except ERRORS:
        with state(directory) as current:
            current.update(
                error="Could not update internet advertising.",
                renew=time.time() + 60,
            )


def main(directory, bind, base, registry):
    django.setup()
    from .models import Peer

    live.update(discovered={}, addresses=[])
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    listener = Listener(directory)
    tailnet = Tailnet()
    host = bind.rsplit(":", 1)[0].strip("[]")
    local = host in ("127.0.0.1", "localhost", "::1")
    zc = Zeroconf(interfaces=["127.0.0.1"]) if local else Zeroconf()
    with state(directory) as data:
        data.update(identity())
        data.pop("directoryAvailable", None)
        data["tailnetUrl"] = ""
        data["discovered"] = {}
    browser = ServiceBrowser(zc, SERVICE, listener)
    jobs = {}
    announced = None
    last = None
    scan = measure = 0
    try:
        with ThreadPoolExecutor(max_workers=8) as pool:
            while not stop.is_set():
                now = time.time()
                addresses, lan, public = interfaces(bind, base)
                config = identity()
                with state(directory) as data:
                    if data["advertise"] != config["advertise"]:
                        data["renew"] = 0
                    data.update(
                        config,
                        members=list(tailnet.members),
                        addresses=addresses,
                        local=local,
                        public=public,
                        lanUrl=lan[0] if lan else "",
                    )
                    # Zeroconf refreshes unchanged records silently. Its removal
                    # callback, not the initial record TTL, ends a LAN listing.
                    data["discovered"] = {
                        k: p
                        for k, p in data["discovered"].items()
                        if p["source"] == 0 or p["expires"] > now
                    }
                    # Registration secrets are derived locally, never cached.
                    public_data = {k: v for k, v in data.items() if k != "registration"}
                    caches["progress"].set("peers:discovery", public_data, 15)
                tailnet.update(directory, addresses, data["advertise"][2])
                if not data["advertise"][0]:
                    lan = []
                if (lan, data["id"]) != last:
                    if announced:
                        zc.unregister_service(announced)
                        announced = None
                    if lan:
                        name = data["id"][:52] + "-" + data["key"][:8]
                        announced = ServiceInfo(
                            SERVICE,
                            name + "." + SERVICE,
                            port=int(bind.rsplit(":", 1)[1]),
                            server=name + ".local.",
                            parsed_addresses=[urlsplit(url).hostname for url in lan],
                            properties=dict(profile(data), url=lan[0]),
                            host_ttl=30,
                            other_ttl=30,
                        )
                        zc.register_service(announced)
                    last = lan, data["id"]
                for key, job in list(jobs.items()):
                    if job.done():
                        job.result()
                        del jobs[key]
                if now >= scan and "browse" not in jobs:
                    jobs["browse"] = pool.submit(internet, directory, registry)
                    scan = now + 10
                if (
                    "advertise" not in jobs
                    and (data["advertise"][1] or data.get("published"))
                    and now >= data.get("renew", 0)
                ):
                    jobs["advertise"] = pool.submit(
                        advertise,
                        directory,
                        registry,
                        data,
                    )
                viewing = caches["progress"].get("peers:measure")
                for peer in Peer.objects.exclude(status="incoming"):
                    key = peer.pk.hex
                    if key not in jobs and peer.addresses:
                        jobs[key] = pool.submit(
                            sync,
                            directory,
                            data,
                            peer,
                            now >= measure and viewing,
                        )
                if now >= measure and viewing:
                    measure = now + 25
                stop.wait(4)
    finally:
        tailnet.close()
        browser.cancel()
        zc.close()


if __name__ == "__main__":
    main(*sys.argv[1:])

"""Read-only tracker lookups. Never announce this server as a downloader."""

import base64
import re
import secrets
import socket
import struct
from email.utils import parsedate_to_datetime
from ipaddress import ip_address
from urllib.parse import parse_qs, quote, urlencode, urlsplit
from uuid import NAMESPACE_URL, uuid5
from xml.etree import ElementTree

from django.urls import reverse

from .archives import internet_archive, public_result
from .transport import read

TRACKER = "http://bt1.archive.org:6969/announce"


def custom(peer):
    return peer.adapter == "bittorrent" and peer.pk != uuid5(NAMESPACE_URL, TRACKER)


def add(args):
    from .models import Peer
    from .state import hostname

    tracker = args["url"].strip()
    catalog = args.get("catalog", "").strip()
    key = args.get("token", "").strip()
    # The announce URL is visible in magnets. Keep catalog credentials in
    # the encrypted field, never in a URL returned to the admin or a search.
    parts = urlsplit(tracker)
    if (
        parts.scheme not in ("udp", "http", "https")
        or not parts.hostname
        or parts.username is not None
        or parts.query
        or parts.fragment
        or not tracker.isascii()
        or re.search(r"\s", tracker)
        or (parts.scheme == "udp" and not parts.port)
    ):
        raise ValueError("Enter an HTTP, HTTPS or UDP tracker URL.")
    if len(tracker) > 2048 or parts.port == 0:
        raise ValueError("Enter a valid tracker URL.")
    if ":" not in parts.hostname:
        hostname(parts.hostname)
    if catalog or key:
        api = urlsplit(catalog)
        if (
            api.scheme != "https"
            or not api.hostname
            or api.username is not None
            or api.query
            or api.fragment
            or len(catalog) > 2048
            or len(key) > 128
        ):
            raise ValueError(
                "Enter a Torznab HTTPS URL without credentials or query parameters.",
            )
    _, created = Peer.objects.get_or_create(
        pk=uuid5(NAMESPACE_URL, tracker),
        defaults=dict(
            adapter="bittorrent",
            name=parts.hostname,
            addresses=[tracker],
            catalog_url=catalog,
            api_key=key,
            version="",
            status="connected",
        ),
    )
    if not created:
        raise ValueError("This tracker is already listed.")


def info_hash(query):
    value = query.strip().lower()
    if value.startswith("magnet:?"):
        topics = parse_qs(urlsplit(query.strip()).query).get("xt", [])
        return next(
            (
                digest
                for topic in topics
                if topic.lower().startswith(("urn:btih:", "urn:btmh:1220"))
                and (digest := info_hash(topic))
            ),
            "",
        )
    if re.fullmatch("urn:btih:[a-z2-7]{32}", value):
        return base64.b32decode(value[9:].upper()).hex()
    if re.fullmatch(r"(urn:btih:)?[a-f0-9]{40}|(urn:btmh:1220)?[a-f0-9]{64}", value):
        return value.removeprefix("urn:btih:").removeprefix("urn:btmh:1220")
    return ""


def magnet(peer, digest):
    prefix = "urn:btih:" if len(digest) == 40 else "urn:btmh:1220"
    return "magnet:?xt=" + prefix + digest + "&tr=" + quote(peer.addresses[0], safe="")


def scrape(url, digest):
    # BEP 52 uses the first 20 bytes for tracker lookups. Retain the full
    # SHA-256 digest in the magnet for verification by the torrent client.
    key = bytes.fromhex(digest)[:20]
    parts = urlsplit(url)
    if parts.scheme != "udp":
        if not parts.path.rsplit("/", 1)[-1].startswith("announce"):
            return False
        path = (
            parts.path.rsplit("/", 1)[0]
            + "/"
            + parts.path.rsplit("/", 1)[-1].replace("announce", "scrape", 1)
        )
        data = read(
            parts._replace(path=path, query=urlencode({"info_hash": key})).geturl(),
            public=True,
            tracker=True,
        )
        return b"5:filesd20:" + key + b"d" in data
    # BEP 15 requires the tracker's connection ID and an echoed transaction
    # ID for each datagram. A scrape sends no listening port or peer ID.
    family, kind, _, _, addr = socket.getaddrinfo(
        parts.hostname,
        parts.port,
        type=socket.SOCK_DGRAM,
    )[0]
    ip = ip_address(addr[0])
    if not ip.is_global or ip.is_multicast:
        return False
    with socket.socket(family, kind) as sock:
        sock.settimeout(3)
        sock.connect(addr)

        def request(connection, action, payload=b""):
            header = struct.pack("!II", action, secrets.randbits(32))
            sock.send(connection + header + payload)
            packet = sock.recv(1024)
            if packet[:8] != header:
                raise ValueError("Invalid tracker response")
            return packet[8:]

        connection = request(struct.pack("!Q", 0x41727101980), 0)
        return len(connection) == 8 and any(request(connection, 2, key)[:12])


def search(peer, query, **options):
    digest = info_hash(query)
    if not custom(peer):
        if not digest or len(digest) == 40:
            yield from internet_archive(
                peer,
                "btih:" + digest if digest else query,
                torrents=True,
                **options,
            )
            return
    if digest:
        if scrape(peer.addresses[0], digest):
            url = reverse("peers-torrent", args=(peer.pk, digest))
            yield public_result(
                options["origin"] + url,
                "BitTorrent · " + digest,
                options["origin"] + url,
            )
        return
    if not query.strip() or not peer.catalog_url:
        return
    params = {"t": "search", "q": query, "limit": 20}
    if peer.api_key:
        params["apikey"] = peer.api_key
    xml = read(peer.catalog_url + "?" + urlencode(params), public=True)
    for item in ElementTree.fromstring(xml).iterfind("channel/item"):
        # Download links often contain a private passkey. Prefer a public
        # details page or the validated info hash, never the enclosure URL.
        page = item.findtext("comments", "").strip()
        parts = urlsplit(page)
        if (
            parts.scheme != "https"
            or parts.netloc != urlsplit(peer.catalog_url).netloc
            or parts.query
        ):
            # Torznab catalogs without item pages can still supply an info
            # hash. Rebuild magnets locally to avoid leaking tracker passkeys.
            attrs = {a.get("name"): a.get("value", "") for a in item.findall("{*}attr")}
            digest = info_hash(
                attrs.get("infohash")
                or attrs.get("magneturl")
                or item.findtext("link", ""),
            )
            if not digest:
                continue
            page = options["origin"] + reverse("peers-torrent", args=(peer.pk, digest))
        date = item.findtext("pubDate")
        yield public_result(
            page,
            item.findtext("title"),
            page,
            date=parsedate_to_datetime(date).isoformat() if date else "",
        )

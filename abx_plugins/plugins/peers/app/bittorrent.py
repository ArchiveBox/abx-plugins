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

from django.apps import apps
from django.urls import reverse

from .archives import count_label, public_result
from .transport import read

TRACKER = "http://bt1.archive.org:6969/announce"
KIWIX = "https://opds.library.kiwix.org/catalog/v2/entries"
ZIM = "https://lb.download.kiwix.org/zim/"
BROWSE = "https://browse.library.kiwix.org/content/"


def tracker_plugins(config):
    # Apps are installed process-wide, but enabling a plugin is a
    # collection setting and must take effect on the next request.
    return {
        name: tracker
        for app in apps.get_app_configs()
        if (tracker := getattr(app, "peer_tracker", None))
        and (name := app.label.removeprefix("abx_"))
        and config.get(f"{name.upper()}_ENABLED", True)
    }


def tracker_peers(plugins):
    from .models import Peer

    # Listing public defaults must not write to the collection. Use the same
    # URL-derived IDs as saved trackers, persisting only an explicit opt-in.
    peers = {}
    for name, tracker in plugins.items():
        for url in tracker.urls:
            key = uuid5(NAMESPACE_URL, url)
            peers[key.hex] = Peer(
                id=key,
                adapter=name,
                name=urlsplit(url).hostname,
                addresses=[url],
                status="available",
            )
    return peers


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
                "Enter an HTTPS catalog URL without credentials or query parameters.",
            )
    if catalog == KIWIX and (key or tracker != "https://tracker.openzim.org/announce"):
        raise ValueError(
            "Use https://tracker.openzim.org/announce with Kiwix and leave the API key blank.",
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
    # The library quotes literal URLs to distinguish them from operators.
    value = query.strip().lower()
    if value.startswith('"') and value.endswith('"'):
        value = value[1:-1]
    if value.startswith("magnet:?"):
        topics = parse_qs(urlsplit(value).query).get("xt", [])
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


def magnet(url, digest):
    prefix = "urn:btih:" if len(digest) == 40 else "urn:btmh:1220"
    return "magnet:?xt=" + prefix + digest + "&tr=" + quote(url, safe="")


def scrape(url, digest):
    # BEP 52 uses the first 20 bytes for tracker lookups. Retain the full
    # SHA-256 digest in the magnet for verification by the torrent client.
    key = bytes.fromhex(digest)[:20]
    parts = urlsplit(url)
    if parts.scheme != "udp":
        if not parts.path.rsplit("/", 1)[-1].startswith("announce"):
            return ""
        path = (
            parts.path.rsplit("/", 1)[0]
            + "/"
            + parts.path.rsplit("/", 1)[-1].replace("announce", "scrape", 1)
        )
        data = read(
            parts._replace(
                path=path,
                query=urlencode({"info_hash": key}, quote_via=quote),
            ).geturl(),
            public=True,
            tracker=True,
        )
        return scrape_activity(data, key)
    # BEP 15 requires the tracker's connection ID and an echoed transaction
    # ID for each datagram. A scrape sends no listening port or peer ID.
    family, kind, _, _, addr = socket.getaddrinfo(
        parts.hostname,
        parts.port,
        type=socket.SOCK_DGRAM,
    )[0]
    ip = ip_address(addr[0])
    if not ip.is_global or ip.is_multicast:
        return ""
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
        if len(connection) != 8:
            raise ValueError("Invalid tracker connection")
        counts = request(connection, 2, key)
        if len(counts) != 12:
            raise ValueError("Invalid tracker response")
        seeds, _, leeches = struct.unpack("!III", counts)
        return activity(seeds, leeches)


def scrape_activity(data, key):
    # Some trackers echo unknown hashes with all counters set to zero.
    # Read only the requested hash's integer fields in the files dictionary.
    prefix = b"d5:filesd20:" + key + b"d"
    if not data.startswith(prefix):
        return ""
    fields = re.match(
        rb"8:completei(\d{1,20})e(?:10:downloadedi\d+e)?10:incompletei(\d{1,20})e",
        data[len(prefix) :],
    )
    return activity(int(fields[1]), int(fields[2])) if fields else ""


def activity(seeds, leeches):
    if not seeds and not leeches:
        return ""
    return f"{seeds} seeder{'s' if seeds != 1 else ''} · {leeches} leecher{'s' if leeches != 1 else ''}"


def zim_magnet(path, tracker):
    # Only follow publisher links for a single ZIM edition. A catalog hit
    # alone says nothing about which tracker carries the torrent.
    if not re.fullmatch(
        r"[\w.-]+/[\w.+-]+\.zim",
        path,
        flags=re.ASCII,
    ) or path.startswith("."):
        return ""
    link = read(ZIM + path + ".magnet", public=True).decode().strip()
    if link.startswith("magnet:?") and tracker in parse_qs(urlsplit(link).query).get(
        "tr",
        [],
    ):
        return link
    return ""


def openzim(peer, query, *, stop_event, **options):
    params = urlencode({"q": query, "count": 10})
    catalog = read(KIWIX + "?" + params, public=True)
    tracker = peer.addresses[0]
    for entry in ElementTree.fromstring(catalog).iterfind("{*}entry"):
        if stop_event.is_set():
            return
        archive = entry.find('{*}link[@type="application/x-zim"]')
        if archive is None or not archive.get("href", "").startswith(ZIM):
            continue
        path = archive.attrib["href"][len(ZIM) :]
        try:
            link = zim_magnet(path, tracker)
            digest = info_hash(link)
            if (
                not digest
                or stop_event.is_set()
                or not (stats := scrape(tracker, digest))
            ):
                continue
        except (OSError, ValueError):
            # A missing magnet for one edition mustn't discard later matches.
            continue
        book = path.split("/")[-1].removesuffix(".zim")
        icon = entry.find('{*}link[@rel="http://opds-spec.org/image/thumbnail"]')
        result = public_result(
            BROWSE + book,
            entry.findtext("{*}title"),
            BROWSE + book,
            "https://opds.library.kiwix.org" + icon.attrib["href"]
            if icon is not None
            else "",
            entry.findtext("{*}updated", ""),
            tags=["ZIM", entry.findtext("{*}language"), entry.findtext("{*}flavour")],
            size=archive.get("length"),
            stats=stats.replace(" · ", "\n"),
            description=" · ".join(
                filter(
                    None,
                    [
                        count_label(entry.findtext("{*}articleCount"), "article"),
                        count_label(entry.findtext("{*}mediaCount"), "media file"),
                        entry.findtext("{*}summary"),
                    ],
                ),
            ),
        )
        result["plugin_data"] = {"magnet": link}
        yield result


def search(peer, query, *, tracker=None, **options):
    digest = info_hash(query)
    if digest:
        lookup = tracker.scrape if tracker else scrape
        if stats := lookup(peer.addresses[0], digest):
            title = tracker.title if tracker else "BitTorrent"
            url = options["origin"] + reverse("peers-torrent", args=(peer.pk, digest))
            yield public_result(
                url,
                title + " · " + digest,
                url,
                tags=["SHA-256" if len(digest) == 64 else "SHA-1"],
                stats=stats.replace(" · ", "\n"),
            )
        return
    if not query.strip() or not peer.catalog_url:
        return
    if peer.catalog_url == KIWIX:
        yield from openzim(peer, query, **options)
        return
    params = {"t": "search", "q": query, "limit": 20}
    if peer.api_key:
        params["apikey"] = peer.api_key
    xml = read(peer.catalog_url + "?" + urlencode(params), public=True)
    for item in ElementTree.fromstring(xml).iterfind("channel/item"):
        # Download links often contain a private passkey. Prefer a public
        # details page or the validated info hash, never the enclosure URL.
        attrs = {a.get("name"): a.get("value", "") for a in item.findall("{*}attr")}
        page = item.findtext("comments", "").strip()
        parts = urlsplit(page)
        if (
            parts.scheme != "https"
            or parts.netloc != urlsplit(peer.catalog_url).netloc
            or parts.query
        ):
            # Torznab catalogs without item pages can still supply an info
            # hash. Rebuild magnets locally to avoid leaking tracker passkeys.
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
            tags=[
                item.findtext("category"),
                count_label(attrs.get("seeders"), "seeder"),
            ],
            size=item.findtext("size") or attrs.get("size"),
            stats=count_label(attrs.get("files"), "file"),
        )

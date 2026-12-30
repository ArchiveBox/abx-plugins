"""Read-only WebTorrent tracker lookups over secure WebSockets."""

import json

title = "WebTorrent"
icon = "webtorrent/webtorrent.png"
# WebTorrent's create-torrent defaults that also appear in trackers_all_ws.
urls = (
    "wss://tracker.openwebtorrent.com",
    "wss://tracker.webtorrent.dev",
)


def scrape_request(digest):
    # WebTorrent uses one character per byte, not the hex or UTF-8 string.
    # BEP 52 tracker lookups use the first 20 bytes of a v2 info hash.
    key = bytes.fromhex(digest)[:20].decode("latin-1")
    return {"action": "scrape", "info_hash": key}


def scrape(url, digest):
    from websockets.sync.client import connect

    if url not in urls:
        raise ValueError("Unknown WebTorrent tracker.")
    # A scrape asks for swarm counts without a peer ID, WebRTC offer or
    # announce. Never use tracker addresses supplied by a magnet.
    request = scrape_request(digest)
    with connect(
        url,
        proxy=None,
        open_timeout=5,
        close_timeout=1,
        max_size=65536,
    ) as ws:
        ws.send(json.dumps(request))
        reply = json.loads(ws.recv(timeout=5))
    if (
        not isinstance(reply, dict)
        or reply.get("action") != "scrape"
        or "failure reason" in reply
    ):
        return ""
    files = reply.get("files")
    if not isinstance(files, dict):
        return ""
    # Some trackers include an all-zero entry even for unknown hashes.
    stats = files.get(request["info_hash"])
    if not isinstance(stats, dict):
        return ""
    # Some servers publish only downloads. Do not display missing counts
    # as zero live peers or infer a complete download from a seed count.
    counts = {
        label: stats[field]
        for field, label in (
            ("complete", "seeder"),
            ("incomplete", "leecher"),
            ("downloaded", "download"),
        )
        if type(stats.get(field)) is int and 0 <= stats[field] < 2**63
    }
    if not any(counts.values()):
        return ""
    return " · ".join(
        f"{value:,} {label}{'' if value == 1 else 's'}"
        for label, value in counts.items()
        if value or label != "download"
    )

"""Per-collection identity and independent, per-peer sharing decisions."""

import random
import threading
import re
import time
from contextlib import contextmanager
from typing import Any
from importlib.metadata import PackageNotFoundError, version
from django.core.cache import caches

from django.apps import apps
from django.utils.crypto import salted_hmac

try:
    VERSION = "v" + version("archivebox")
except PackageNotFoundError:
    VERSION = ""
LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
HEX = re.compile("[0-9a-f]{32}")


def hostname(name):
    if not isinstance(name, str) or len(name) > 253:
        raise ValueError("Enter a valid hostname.")
    name = name.lower()
    if name and not all(LABEL.fullmatch(label) for label in name.split(".")):
        raise ValueError("Enter a valid hostname.")
    return name


def identity() -> dict[str, Any]:
    # Keep the pseudonym stable without disclosing the machine's GUID.
    machine = apps.get_model("machine.Machine").current_readonly(
        fields=["id", "config"],
    )
    key = machine.pk.hex
    rng = random.Random(key)
    config = machine.config or {}
    adjective = rng.choice(
        "quiet bright silver amber soft blue coral snowy small calm green sunny swift misty rosy hazel".split(),
    )
    noun = rng.choice(
        "heron willow otter cedar fern wren hazel maple fox hawk river birch dune lark oak finch".split(),
    )
    proof = salted_hmac("peers.registration", key, algorithm="sha256")
    return dict(
        id=config.get("PEERS_NAME") or f"{adjective}-{noun}",
        key=key,
        registration=proof.hexdigest(),
        advertise=[config.get(key, d) for key, d in zip(METHODS, (True, False, True))],
    )


METHODS = ("PEERS_LAN", "PEERS_INTERNET", "PEERS_TAILNET")
live: dict[str, Any] = {}
lock = threading.RLock()


@contextmanager
def state(directory):
    # Only the discovery worker updates the live list. Share a short-lived
    # snapshot with HTTP workers via the collection's existing scratch cache.
    if live:
        with lock:
            yield live
        return
    empty = dict(discovered={}, addresses=[], directoryAvailable=False)
    data: dict[str, Any] = caches["progress"].get("peers:discovery", empty)
    yield data | identity()


def profile(data):
    return dict(id=data["id"], key=data["key"], version=VERSION)


def offer(scope, query, name, count) -> dict[str, Any]:
    if scope not in ("none", "public", "specific", "all"):
        raise ValueError("Choose a sharing option.")
    if scope == "specific" and (
        not isinstance(query, str) or not query.strip() or len(query) > 4096
    ):
        raise ValueError("Enter a snapshot search.")
    if type(count) is not int or not 0 <= count < 2**53:
        raise ValueError("Invalid count.")
    return dict(
        share=scope,
        query=query.strip() if scope == "specific" else "",
        shownAs=hostname(name),
        count=count if scope != "none" else 0,
    )


def listing(data):
    from .models import Peer
    from .protocol import message

    saved = {}
    for entry in Peer.objects.select_related("folder"):
        key = entry.pk.hex
        row: dict[str, Any] = dict(key=key, id=entry.name, state=entry.status)
        row["version"] = entry.version
        row["source"] = data["discovered"].get(key, {}).get("source", 2)
        row["remote"] = caches["progress"].get("offer:" + key)
        if entry.status != "incoming":
            row.update(message(data, entry)["offer"])
        if entry.status == "connected":
            row["urls"] = entry.addresses
            row["timings"] = caches["progress"].get("latency:" + key)
            if entry.last_seen:
                row["lastSeen"] = entry.last_seen.timestamp()
        saved[key] = row
    peers = []
    for key, peer in (data["discovered"] | saved).items():
        if (
            peer["state"] == "available"
            and peer["source"] != 0
            and peer["expires"] < time.time()
        ):
            continue
        row = {k: v for k, v in peer.items() if k not in ("session", "seen", "expires")}
        row["color"] = ("teal", "violet", "ochre", "sky", "rose")[int(key[-2:], 16) % 5]
        if peer["state"] == "connected":
            # Silence between user actions is not evidence of an outage.
            # Only show Offline after an explicit check failed on every route.
            timings = peer.get("timings")
            if timings is not None:
                row["online"] = bool(timings)
            elif (
                key in data["discovered"] or time.time() - peer.get("lastSeen", 0) < 35
            ):
                row["online"] = True
        peers.append(row)
    return {
        **profile(data),
        "peers": peers,
        "name": data["id"],
        "advertise": data["advertise"],
        "advertiseUrls": [
            data.get("lanUrl", ""),
            data.get("public", ""),
            data.get("tailnetUrl", ""),
        ],
        "addresses": data["addresses"],
        "error": data.get("error", ""),
        "directoryAvailable": data.get("directoryAvailable"),
    }

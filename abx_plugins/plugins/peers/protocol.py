"""Authenticated peer messages. Only the admin view can grant a local share."""

import base64
import http.client
import json
import secrets
import time
from typing import Any
from ipaddress import ip_address
from urllib.parse import urlsplit

from nacl.exceptions import CryptoError, RuntimeError as SodiumError
from nacl.public import Box, PrivateKey, PublicKey

from .hub.transport import fetch
from .state import HEX, hostname, offer, profile, state

PATH = "/peers/v1/"
ERRORS = (
    OSError,
    ValueError,
    TypeError,
    KeyError,
    CryptoError,
    SodiumError,
    http.client.HTTPException,
    RecursionError,
    OverflowError,
)


def origin(value):
    if not isinstance(value, str) or len(value) > 350 or not value.isascii():
        raise ValueError("Invalid server URL.")
    parts = urlsplit(value)
    if (
        parts.scheme not in ("http", "https")
        or not parts.hostname
        or parts.username is not None
        or parts.path not in ("", "/")
        or parts.query
        or parts.fragment
        or parts.port == 0
    ):
        raise ValueError("Enter an HTTP or HTTPS server URL.")
    host = parts.hostname
    if ":" in host:
        host = f"[{ip_address(host)}]"
    else:
        hostname(host)
    port = (
        f":{parts.port}"
        if parts.port and parts.port != (443 if parts.scheme == "https" else 80)
        else ""
    )
    return f"{parts.scheme}://{host}{port}"


def identify(details):
    key, name, version = details["key"], hostname(details["id"]), details["version"]
    if (
        not HEX.fullmatch(key)
        or not name
        or not isinstance(version, str)
        or len(version) > 48
    ):
        raise ValueError("Invalid peer.")
    return dict(key=key, id=name, version=version)


def lookup(url, source=2, *, local=False) -> dict[str, Any]:
    url = origin(url)
    remote = identify(fetch(url + PATH, public=source == 1, loopback=local))
    return dict(
        **remote,
        state="available",
        url=url,
        source=source,
        expires=time.time() + 30,
    )


def box(data, key):
    if not HEX.fullmatch(key) or key == data["key"]:
        raise ValueError("Invalid peer key.")
    return Box(PrivateKey(bytes.fromhex(data["secret"])), PublicKey(bytes.fromhex(key)))


def seal(cipher, obj):
    return base64.b64encode(bytes(cipher.encrypt(json.dumps(obj).encode()))).decode()


def unpack(cipher, value):
    return json.loads(cipher.decrypt(base64.b64decode(value, validate=True)))


def message(data, peer) -> dict[str, Any]:
    content: dict[str, Any] = dict(
        **profile(data),
        session=peer["session"],
        state=peer["state"],
    )
    if peer["state"] in ("sent", "connected"):
        content["offer"] = {k: peer[k] for k in ("share", "query", "shownAs", "count")}
    if peer["state"] == "connected":
        content["addresses"] = data["addresses"]
        content["latencies"] = [[url, ms] for _, url, ms in peer.get("addresses", [])]
        content["active"] = peer.get("url", "")
    return content


def apply(peer, remote):
    if remote["key"] != peer["key"] or remote["session"] != peer["session"]:
        raise ValueError("Unknown session.")
    peer.update(identify(remote))
    if remote["state"] in ("sent", "connected"):
        choice = remote["offer"]
        validated = offer(
            choice["share"],
            choice["query"],
            choice["shownAs"],
            choice["count"],
        )
        peer.update(
            offered=validated["share"],
            offeredQuery=validated["query"],
            received=validated["count"],
            alias=validated["shownAs"],
        )
    if remote["state"] == "connected" and peer["state"] in ("sent", "connected"):
        if (
            not isinstance(remote["addresses"], list)
            or not isinstance(remote["latencies"], list)
            or not isinstance(remote["active"], str)
        ):
            raise ValueError("Invalid interfaces.")
        # A change of interface must preserve the last successful address
        # while measurements for the new addresses are still in flight.
        old = {url: ms for _, url, ms in peer.get("addresses", [])}
        addresses = [
            [name, origin(url), old.get(url)]
            for name, url in remote["addresses"][:16]
            if isinstance(name, str) and len(name) <= 64
        ]
        latencies = {
            origin(url): ms
            for url, ms in remote["latencies"][:16]
            if type(ms) is int and 0 <= ms <= 60000
        }
        peer.update(
            state="connected",
            addresses=addresses,
            latencies=latencies,
            active=remote["active"],
            lastSeen=time.time(),
        )


def receive(directory, envelope):
    key = envelope["key"]
    with state(directory) as data:
        cipher = box(data, key)
        remote = unpack(cipher, envelope["payload"])
        now = time.time()
        nonce = remote["nonce"]
        if (
            not HEX.fullmatch(nonce)
            or not HEX.fullmatch(remote["session"])
            or remote["key"] != key
            or not abs(now - remote["time"]) < 90
            or nonce in data["seen"]
        ):
            raise ValueError("Expired message.")
        peers = data["peers"]
        peer = peers.get(key)
        # Never dial an unsolicited request. The requester checks back for
        # a decision and sends its interfaces only after mutual approval.
        if remote["action"] == "invite" and remote["state"] == "sent" and not peer:
            if sum(p["state"] == "incoming" for p in peers.values()) >= 64:
                raise ValueError("Too many pending requests.")
            peer = peers[key] = dict(
                **identify(remote),
                requestedByPeer=True,
                state="incoming",
                session=remote["session"],
                source=data["discovered"].get(key, {}).get("source", 2),
            )
        reply = dict(**profile(data), session=remote["session"], state="gone")
        if peer and peer["session"] == remote["session"]:
            if remote["action"] == "remove":
                del peers[key]
            elif remote["action"] in ("invite", "sync"):
                if remote["state"] not in ("sent", "connected"):
                    raise ValueError("Invalid state.")
                apply(peer, remote)
                reply = message(data, peer)
        elif remote["action"] != "sync":
            raise ValueError("Unknown request.")
        data["seen"] = {k: t for k, t in data["seen"].items() if t > now - 90}
        if len(data["seen"]) >= 4096:
            raise ValueError("Too many messages.")
        data["seen"][nonce] = remote["time"]
        return {"payload": seal(cipher, dict(reply, reply=nonce))}


def exchange(data, peer, url, action="sync"):
    cipher = box(data, peer["key"])
    nonce = secrets.token_hex(32)
    request = dict(message(data, peer), action=action, nonce=nonce, time=time.time())
    if action == "remove":
        request = {
            **profile(data),
            "action": action,
            "state": "gone",
            "session": peer["session"],
            "nonce": nonce,
            "time": time.time(),
        }
    start = time.monotonic()
    reply = fetch(
        origin(url) + PATH,
        {"key": data["key"], "payload": seal(cipher, request)},
        loopback=peer.get("local", False),
    )
    remote = unpack(cipher, reply["payload"])
    if (
        remote["reply"] != nonce
        or remote["session"] != peer["session"]
        or remote["key"] != peer["key"]
    ):
        raise ValueError("Unexpected reply.")
    return remote, max(1, round(1000 * (time.monotonic() - start)))

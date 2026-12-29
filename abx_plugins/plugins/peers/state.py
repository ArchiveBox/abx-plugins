"""Per-collection identity and independent, per-peer sharing decisions."""

import fcntl
import json
import os
import re
import secrets
import tempfile
import time
from contextlib import contextmanager
from collections.abc import Generator
from typing import Any
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path

from nacl.public import PrivateKey

try:
    VERSION = "v" + version("archivebox")
except PackageNotFoundError:
    VERSION = ""
LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
HEX = re.compile("[0-9a-f]{64}")


def hostname(name):
    if not isinstance(name, str) or len(name) > 253:
        raise ValueError("Enter a valid hostname.")
    name = name.lower()
    if name and not all(LABEL.fullmatch(label) for label in name.split(".")):
        raise ValueError("Enter a valid hostname.")
    return name


def identity() -> dict[str, Any]:
    # The friendly ID can collide. Only the public key identifies a connection.
    adjective = secrets.choice(
        "quiet bright silver amber soft blue coral snowy small calm green sunny swift misty rosy hazel".split(),
    )
    noun = secrets.choice(
        "heron willow otter cedar fern wren hazel maple fox hawk river birch dune lark oak finch".split(),
    )
    key = PrivateKey.generate()
    return dict(
        id=f"{adjective}-{noun}",
        key=bytes(key.public_key).hex(),
        secret=bytes(key).hex(),
        registration=secrets.token_hex(32),
        name="",
        advertise=[True, False, True],
        peers={},
        discovered={},
        addresses=[],
        seen={},
    )


@contextmanager
def state(directory) -> Generator[dict[str, Any], None, None]:
    # Supervisor and Django run separately. Lock the stable sibling, never the
    # file we replace. All network and search work happens outside this block.
    folder = Path(directory) / ".peers"
    folder.mkdir(mode=0o700, exist_ok=True)
    path = folder / "state.json"
    with (folder / "lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        original = path.read_text() if path.exists() else ""
        data = json.loads(original) if original else identity()
        # Keep the original LAN and Internet indices, including any explicit
        # opt-out. Inserting Tailscale between them could publish a server.
        if len(data["advertise"]) == 2:
            data["advertise"].append(True)
        yield data
        content = json.dumps(data)
        if content != original:
            with tempfile.NamedTemporaryFile(
                dir=folder,
                mode="w",
                delete=False,
            ) as file:
                file.write(content)
                file.flush()
                os.fsync(file.fileno())
            os.replace(file.name, path)


def profile(data):
    # Local display names never leave the server. A separate alias can be
    # disclosed deliberately in each connection's encrypted offer.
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
    peers = []
    for key, peer in (data["discovered"] | data["peers"]).items():
        if (
            peer["state"] == "available"
            and peer["source"] != 0
            and peer["expires"] < time.time()
        ):
            continue
        row = {k: v for k, v in peer.items() if k not in ("session", "seen", "expires")}
        row["color"] = ("teal", "violet", "ochre", "sky", "rose")[int(key[:2], 16) % 5]
        if peer["state"] == "connected":
            row["online"] = time.time() - peer.get("lastSeen", 0) < 35
            row.setdefault("addresses", [])
            row.setdefault("lastAddress", ["", peer.get("url", ""), None])
        peers.append(row)
    return {
        **profile(data),
        "peers": peers,
        "name": data["name"],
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

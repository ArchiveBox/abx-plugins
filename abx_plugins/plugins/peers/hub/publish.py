"""Reconcile only this registry's DNS-SD records in a Cloudflare zone."""

import hashlib
from typing import Any
from collections.abc import Iterator
import json
import os
from pathlib import Path
import re
import time
import traceback
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from .peers import HEARTBEAT, REGISTRY, active, hostname

MARKER = "ArchiveBox peers v1"


def records(domain, leases) -> Iterator[dict[str, Any]]:
    service = f"_archivebox._tcp.{domain}"
    for address in sorted(leases):
        host, port = address.rsplit(":", 1)
        instance = hashlib.sha256(address.encode()).hexdigest()[:16] + "." + service
        common = {"ttl": 60, "comment": MARKER}
        yield dict(common, type="PTR", name=service, content=instance)
        yield dict(
            common,
            type="SRV",
            name=instance,
            data={
                "target": host,
                "port": int(port),
                "priority": 0,
                "weight": 0,
            },
        )
        yield dict(common, type="TXT", name=instance, content='"txtvers=1"')


def identity(record):
    kind = record["type"]
    if kind == "SRV":
        data = record["data"]
        value = (
            data["target"].rstrip("."),
            data["port"],
            data["priority"],
            data["weight"],
        )
    elif kind == "PTR":
        value = record["content"].rstrip(".")
    else:
        value = record["content"].strip('"')
    return kind, record["name"], record["ttl"], value


def changes(domain, leases, existing):
    service = f"_archivebox._tcp.{domain}"
    instance = re.compile(r"[0-9a-f]{16}\." + re.escape(service))
    wanted = {identity(r): r for r in records(domain, leases)}
    deletes = []
    for record in existing:
        if record.get("comment") != MARKER:
            continue
        if record["type"] == "PTR" and record["name"] == service:
            if not instance.fullmatch(record["content"].rstrip(".")):
                continue
        elif record["type"] not in ("TXT", "SRV") or not instance.fullmatch(
            record["name"],
        ):
            continue
        if not wanted.pop(identity(record), None):
            deletes.append({"id": record["id"]})
    return {"deletes": deletes, "posts": list(wanted.values())}


def cloudflare(path, body=None):
    directory = Path("/run/cloudflare")
    zone = (directory / "zone_id").read_text().strip()
    if not re.fullmatch("[a-f0-9]{32}", zone):
        raise ValueError("Invalid Cloudflare zone ID")
    token = (directory / "token").read_text().strip()
    request = Request(
        f"https://api.cloudflare.com/client/v4/zones/{zone}/dns_records{path}",
        data=json.dumps(body).encode() if body else None,
        headers={
            "Authorization": "Bearer " + token,
            "Content-Type": "application/json",
        },
    )
    with urlopen(request, timeout=10) as response:
        result = json.load(response)
    if not result["success"]:
        raise RuntimeError("Cloudflare DNS request failed")
    return result


def sync(domain):
    query = urlencode(
        {
            "comment.exact": MARKER,
            "name.endswith": "_archivebox._tcp." + domain,
            "per_page": 200,
        },
    )
    result = cloudflare("?" + query)
    existing = result["result"]
    if result["result_info"]["total_count"] != len(existing):
        raise RuntimeError("Incomplete Cloudflare record list")
    # A missing bind mount must never be interpreted as a request to delete DNS.
    if existing or REGISTRY.exists():
        leases = active(REGISTRY, domain, time.time())
        batch = changes(domain, leases, existing)
        if any(batch.values()):
            cloudflare("/batch", batch)
            print(f"Published {len(leases)} peers for {domain}")
    HEARTBEAT.touch()


if __name__ == "__main__":
    domain = hostname(os.environ["PEERS_DOMAIN"])
    while True:
        try:
            sync(domain)
        except Exception:
            traceback.print_exc()
        time.sleep(30)

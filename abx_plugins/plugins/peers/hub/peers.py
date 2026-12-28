"""Public DNS-SD registration. This container has no DNS write credentials."""

import hashlib
import http.client
import hmac
import ipaddress
import json
import os
import re
import socket
import threading
import time
from pathlib import Path

from transport import fetch


LEASE = 3600
LIMIT = 32
REGISTRY = Path("/data/leases.json")
HEARTBEAT = Path("/status/published")
LOCK = threading.Lock()  # one threaded Gunicorn worker
LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
STARTS = []


def hostname(value):
    if not isinstance(value, str) or len(value) > 220:
        raise ValueError("Expected a fully qualified DNS name")
    labels = value.lower().rstrip(".").split(".")
    if len(labels) < 2 or labels[-1].isdigit() or not all(map(LABEL.fullmatch, labels)):
        raise ValueError("Expected a fully qualified DNS name")
    return ".".join(labels)


def endpoint(host, port):
    if type(port) is not int or not 1 <= port <= 65535:
        raise ValueError("Invalid TCP port")
    return f"{hostname(host)}:{port}"


def proof(domain, address, key):
    digest = hashlib.sha256(key.encode()).hexdigest()
    return f"archivebox={domain} {address} {digest}"


def verify(domain, host, port, key):
    import dns.resolver

    # A public server demonstrates control by serving its own registration
    # digest over HTTPS. Only connect to public IPs on the fixed peer path.
    # The bearer key stays between the initiating worker and this registry.
    if not os.environ.get("PEERS_LOCAL_DNS"):
        try:
            identity = fetch(f"https://{host}:{port}/peers/v1/", public=True)
            digest = identity.get("registration")
            return (
                isinstance(digest, str)
                and digest.isascii()
                and hmac.compare_digest(
                    digest, hashlib.sha256(key.encode()).hexdigest()
                )
            )
        except (ValueError, OSError, http.client.HTTPException, RecursionError):
            return False

    # The isolated Compose authority uses its own offline DNS zone.
    resolver = dns.resolver.Resolver(configure=False)
    local = os.environ.get("PEERS_LOCAL_DNS")
    if not host.endswith("." + domain):
        return False
    resolver.nameservers = [socket.gethostbyname(local)]
    resolver.port = 1053
    resolver.lifetime = 3
    expected = proof(domain, endpoint(host, port), key).encode()
    try:
        answer = resolver.resolve(f"_archivebox.{host}.", "TXT")
        if not any(b"".join(record.strings) == expected for record in answer):
            return False
        addresses = []
        for family in ("A", "AAAA"):
            answer = resolver.resolve(host + ".", family, raise_on_no_answer=False)
            if answer.canonical_name != answer.qname:
                return False  # SRV targets must be canonical names
            addresses.extend(ipaddress.ip_address(r.address) for r in answer)
        return bool(addresses) and all(
            (ip.is_global or (local and ip.is_private))
            and not ip.is_unspecified
            and not ip.is_multicast
            and not ip.is_reserved
            for ip in addresses
        )
    except (dns.resolver.NXDOMAIN, dns.resolver.NoAnswer):
        return False


def active(path, domain, now):
    state = json.loads(path.read_bytes())
    if state["domain"] != domain:
        raise ValueError("Registry domain mismatch")
    leases = {}
    for address, expires in state["leases"].items():
        host, port = address.rsplit(":", 1)
        if address != endpoint(host, int(port)) or type(expires) is not int:
            raise ValueError("Invalid lease")
        if now < expires:
            leases[address] = expires
    if len(leases) > LIMIT:
        raise ValueError("Too many leases")
    return leases


def save(path, domain, leases):
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps({"domain": domain, "leases": leases}))
    temporary.replace(path)


def update(path, domain, address, remove):
    with LOCK:
        now = int(time.time())
        leases = active(path, domain, now) if path.exists() else {}
        if remove:
            leases.pop(address, None)
        elif address not in leases and len(leases) >= LIMIT:
            return "409 Conflict", {"error": "Registry full"}
        else:
            leases[address] = now + LEASE
        save(path, domain, leases)
        return "202 Accepted", {"address": address, "expires": leases.get(address)}


def request(env):
    import dns.exception

    domain = hostname(os.environ["PEERS_DOMAIN"])
    method, path = env["REQUEST_METHOD"], env["PATH_INFO"]
    # A local publisher removes the marker if its authority goes away.
    # Stat once so a concurrent removal cannot turn a 503 into a 500.
    try:
        published = HEARTBEAT.stat().st_mtime
    except FileNotFoundError:
        published = 0
    now = time.time()
    ready = 0 <= now - published < (5 if os.environ.get("PEERS_LOCAL_DNS") else 90)
    if method in ("GET", "HEAD") and path in ("/", "/v1/peers"):
        leases = active(REGISTRY, domain, now) if REGISTRY.exists() else {}
        return ("200 OK" if ready else "503 Service Unavailable"), {
            "service": f"_archivebox._tcp.{domain}.",
            "publisher_healthy": ready,
            "leases": leases,
        }
    match = re.fullmatch(r"/v1/peers/([^/]+)/([0-9]{1,5})", path)
    if not match or method not in ("PUT", "DELETE"):
        return "404 Not Found", {"error": "Use PUT or DELETE /v1/peers/HOST/PORT"}
    auth = re.fullmatch(r"Bearer ([a-f0-9]{64})", env.get("HTTP_AUTHORIZATION", ""))
    if not auth:
        return "401 Unauthorized", {"error": "Expected a 32-byte hex bearer key"}
    try:
        host, port = hostname(match[1]), int(match[2])
        address = endpoint(host, port)
    except ValueError as error:
        return "400 Bad Request", {"error": str(error)}
    if not ready:
        return "503 Service Unavailable", {"error": "DNS publisher unavailable"}
    with LOCK:
        STARTS[:] = [t for t in STARTS if t > now - 60]
        if len(STARTS) >= 120:
            return "429 Too Many Requests", {"error": "Registration limit reached"}
        STARTS.append(now)
    try:
        verified = verify(domain, host, port, auth[1])
    except (dns.exception.DNSException, socket.gaierror):
        return "503 Service Unavailable", {"error": "DNS verification unavailable"}
    if not verified and not os.environ.get("PEERS_LOCAL_DNS"):
        return "403 Forbidden", {
            "error": "Server is not advertising this registration."
        }
    if not verified:
        return "403 Forbidden", {
            "error": "Check the A/AAAA and required TXT records",
            "name": f"_archivebox.{host}.",
            "txt": proof(domain, address, auth[1]),
        }
    return update(REGISTRY, domain, address, method == "DELETE")


def application(environ, start_response):
    status, data = request(environ)
    body = json.dumps(data, indent=2).encode() + b"\n"
    start_response(
        status,
        [
            ("Content-Type", "application/json"),
            ("Cache-Control", "no-store"),
            ("Content-Length", str(len(body))),
        ],
    )
    return [] if environ["REQUEST_METHOD"] == "HEAD" else [body]

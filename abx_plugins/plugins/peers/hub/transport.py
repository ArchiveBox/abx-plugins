"""Bounded HTTP transport shared by the discovery worker and registry."""

import http.client
import json
import socket
import ssl
import time
from ipaddress import ip_address
from urllib.parse import urlsplit


def fetch(
    url,
    body=None,
    *,
    public=False,
    loopback=False,
    method=None,
    token=None,
    on_row=None,
):
    # Resolve once and connect to that exact address. No redirects, proxy
    # credentials or cookies can cross the boundary to a discovered server.
    parts = urlsplit(url)
    tls = parts.scheme == "https"
    if public and not tls:
        raise ValueError("Internet peers require HTTPS.")
    port = parts.port or (443 if tls else 80)
    conn = http.client.HTTPConnection(parts.hostname, port, timeout=3)
    for family, kind, proto, _, addr in socket.getaddrinfo(
        parts.hostname,
        port,
        type=socket.SOCK_STREAM,
    ):
        ip = ip_address(addr[0])
        ip = getattr(ip, "ipv4_mapped", None) or ip
        if (
            ip.is_link_local
            or ip.is_multicast
            or ip.is_unspecified
            or ip.is_reserved
            or (public and not ip.is_global)
            or (ip.is_loopback and not loopback)
        ):
            continue
        sock = socket.socket(family, kind, proto)
        sock.settimeout(3)
        try:
            sock.connect(addr)
            conn.sock = (
                ssl.create_default_context().wrap_socket(
                    sock,
                    server_hostname=parts.hostname,
                )
                if tls
                else sock
            )
            break
        except OSError:
            sock.close()
    else:
        raise ValueError("Server unavailable.")
    try:
        headers = {"Content-Type": "application/json", "Host": parts.netloc}
        if token:
            headers["Authorization"] = "Bearer " + token
        conn.request(
            method or ("POST" if body else "GET"),
            parts.path,
            json.dumps(body) if body else None,
            headers,
        )
        reply = conn.getresponse()
        if reply.status not in (200, 202):
            raise ValueError("Server unavailable.")
        if on_row is not None:
            if reply.headers.get_content_type() != "application/x-ndjson":
                raise ValueError("Invalid search response.")
            # Bound the stream even when a remote server keeps sending heartbeats.
            deadline = time.monotonic() + 30
            count = 0
            while count < 50 and time.monotonic() < deadline:
                line = reply.readline(65537)
                if not line:
                    break
                if len(line) > 65536:
                    raise ValueError("Invalid search result.")
                if line.strip():
                    count += 1
                    if on_row(json.loads(line)) is False:
                        break
            return {}
        value = json.loads(reply.read(65537))
        if not isinstance(value, dict):
            raise ValueError("Invalid response.")
        return value
    finally:
        conn.close()

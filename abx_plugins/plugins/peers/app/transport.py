"""Bounded HTTP transport for direct peer requests."""

import http.client
import json
import socket
import ssl
from ipaddress import ip_address
from urllib.parse import urlsplit


def private_host(host):
    # Only literal LAN addresses can opt out of the public DNS/IP checks.
    try:
        ip = ip_address(host)
    except ValueError:
        return False
    return ip.is_private and not (
        ip.is_link_local or ip.is_reserved or ip.is_unspecified
    )


def read(
    url,
    body=None,
    *,
    public=False,
    loopback=False,
    token=None,
    method=None,
    stream=None,
    output=None,
    expected=(200, 201, 202),
    tracker=False,
    response_timeout=None,
    limit=2 * 1024 * 1024,
):
    # Resolve once and connect to that exact address. No redirects, proxy
    # credentials or cookies can cross the boundary to a discovered server.
    parts = urlsplit(url)
    tls = parts.scheme == "https"
    if public and not tls and not tracker:
        raise ValueError("Internet peers require HTTPS.")
    port = parts.port or (443 if tls else 80)
    timeout = 8 if public else 3
    conn = http.client.HTTPConnection(parts.hostname, port, timeout=timeout)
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
        sock.settimeout(timeout)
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
        headers = {
            "Host": parts.netloc,
            "User-Agent": "ArchiveBox (+https://archivebox.io/)",
        }
        if stream is not None:
            headers["Content-Type"] = "application/octet-stream"
            headers["Content-Length"] = str(stream.seek(0, 2))
            stream.seek(0)
        elif body is not None:
            headers["Content-Type"] = "application/json"
        if token:
            headers["Authorization"] = "Bearer " + token
        # Keep the short connection timeout. Uploads need the response
        # timeout while the stream is being written as well.
        if response_timeout is not None:
            conn.sock.settimeout(response_timeout)
        conn.request(
            method or ("POST" if body is not None else "GET"),
            parts.path + ("?" + parts.query if parts.query else ""),
            stream if stream is not None else json.dumps(body) if body else None,
            headers,
        )
        reply = conn.getresponse()
        if reply.status not in expected:
            raise ValueError("Server unavailable.")
        if output is not None:
            # Browsertrix streams combined archives without a Content-Length.
            # Cap the actual bytes written, even for chunked responses.
            while chunk := reply.read(min(limit + 1, 1024 * 1024)):
                limit -= len(chunk)
                if limit < 0:
                    raise ValueError("Archive exceeds the advertised size.")
                output.write(chunk)
            return b""
        # Bound a page of snapshot metadata before decoding JSON.
        return reply.read(limit)
    finally:
        conn.close()


def fetch(url, body=None, **options):
    value = json.loads(read(url, body, **options))
    if not isinstance(value, dict):
        raise ValueError("Invalid response.")
    return value

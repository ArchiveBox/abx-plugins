"""Reconcile one page of snapshot IDs against the local Sonic index."""

import socket
import time

from .daemon import is_sonic_backend_enabled, load_sonic_config


def scan(env, ids):
    config = load_sonic_config(env)
    if not is_sonic_backend_enabled(config):
        return []
    address = (config.SEARCH_BACKEND_SONIC_HOST_NAME, config.SEARCH_BACKEND_SONIC_PORT)
    bucket = (
        f"{config.SEARCH_BACKEND_SONIC_COLLECTION} {config.SEARCH_BACKEND_SONIC_BUCKET}"
    )
    # LISTO would require retaining the entire index to answer a page of
    # membership checks. Reuse one ingest channel and bound the whole page,
    # including the case where a busy server replies very slowly.
    deadline = time.monotonic() + 5
    with (
        socket.create_connection(address, timeout=5) as sock,
        sock.makefile("rb") as reader,
    ):

        def request(command=None):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("Sonic membership check timed out")
            sock.settimeout(remaining)
            if command:
                sock.sendall((command + "\r\n").encode())
            line = reader.readline(4096)
            if not line.endswith(b"\n"):
                raise ConnectionError("Incomplete Sonic reply")
            return line.decode().strip()

        if not request().startswith("CONNECTED") or not request(
            f"START ingest {config.SEARCH_BACKEND_SONIC_PASSWORD}",
        ).startswith("STARTED ingest"):
            raise ConnectionError("Sonic ingest unavailable")
        absent = []
        for pk in ids:
            result = request(f"COUNT {bucket} {pk}")
            # An outage or a protocol error must never trigger a rebuild.
            prefix, _, count = result.partition(" ")
            if prefix != "RESULT" or not count.isdecimal():
                raise RuntimeError(result)
            if int(count) == 0:
                absent.append(pk)
        return absent

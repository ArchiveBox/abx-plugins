"""Reconcile the local Sonic index against selected snapshot IDs."""

import logging
import socket
import time
from datetime import UTC, datetime, timedelta

from .daemon import load_sonic_config


def missing_ids(config, ids, known):
    if known is None:
        address = (
            config.SEARCH_BACKEND_SONIC_HOST_NAME,
            config.SEARCH_BACKEND_SONIC_PORT,
        )
        bucket = f"{config.SEARCH_BACKEND_SONIC_COLLECTION} {config.SEARCH_BACKEND_SONIC_BUCKET}"
        # The Python client hardcodes allowed commands and interprets every
        # RESULT as a single integer. Read LISTO pages on one ingest channel.
        with (
            socket.create_connection(address, timeout=5) as sock,
            sock.makefile("rb") as reader,
        ):

            def read():
                line = reader.readline()
                if not line:
                    raise ConnectionError("Sonic disconnected")
                return line.decode().strip()

            def request(command):
                sock.sendall((command + "\r\n").encode())
                return read()

            if not read().startswith("CONNECTED") or not request(
                f"START ingest {config.SEARCH_BACKEND_SONIC_PASSWORD}",
            ).startswith("STARTED ingest"):
                raise ConnectionError("Sonic ingest unavailable")
            command = f"LISTO {bucket} LIMIT(500)"
            reply = request(command)
            if reply == "ERR unknown_command":
                # Older releases support only individual membership queries.
                # Never interpret a failed query as evidence of a missing ID.
                absent = []
                for pk in ids:
                    result = request(f"COUNT {bucket} {pk}")
                    if not result.startswith("RESULT "):
                        raise RuntimeError(result)
                    if int(result.split()[1]) == 0:
                        absent.append(pk)
                return absent, None

            known = set()
            while True:
                if not reply.startswith("RESULT "):
                    raise RuntimeError(reply)
                _, cursor, *objects = reply.split()
                known.update(objects)
                if cursor == "END":
                    break
                reply = request(f"{command} CURSOR({int(cursor)})")
    return [pk for pk in ids if pk not in known], known


def run(env, batches, execute):
    config = load_sonic_config(env)
    known = None
    for ids in batches:
        absent, known = missing_ids(config, ids, known)
        for pk in absent:
            execute(pk)


def follow(env, snapshots, execute):
    config = load_sonic_config(env)
    since = datetime.now(UTC) - timedelta(minutes=1)
    before = known = None
    seen = set()
    while True:
        try:
            now = datetime.now(UTC)
            # Publication can finish after downloaded_at was committed. Overlap
            # the read window, remembering only this window's completed IDs.
            recent = set(snapshots(since=since))
            seen.intersection_update(recent)
            new = recent - seen
            if new:
                # A writer may have pushed locally since the last scan.
                known = None
            page = snapshots(before=before, limit=100)
            ids = list(dict.fromkeys([*new, *page]))
            if ids:
                absent, known = missing_ids(config, ids, known)
                seen.update(new.difference(absent))
                for pk in absent:
                    if execute(pk):
                        if pk in recent:
                            seen.add(pk)
                        if known is not None:
                            known.add(pk)
                    # Give new captures priority over a long rebuild. Resume
                    # after the last examined key on the next pass.
                    if pk not in new and datetime.now(UTC) - now >= timedelta(
                        seconds=2,
                    ):
                        page = [pk]
                        break
            before = page[-1] if page else None
            if not before:
                known = None
            since = now - timedelta(minutes=1)
        except Exception:
            logging.exception("Unable to reconcile local Sonic index")
            known = None
        time.sleep(2)

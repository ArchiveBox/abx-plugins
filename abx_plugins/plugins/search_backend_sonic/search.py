#!/usr/bin/env -S abxpkg run --script --deps-from=./config.json:x-python-dependencies python3
# /// script
# requires-python = ">=3.12"
# ///
#
# Sonic search backend - search and flush operations.
#
# This module provides the search interface for the Sonic backend.

from __future__ import annotations

import socket
from collections.abc import Callable, Iterable, Mapping
from importlib import import_module
from pathlib import Path
from typing import TYPE_CHECKING, Any

from abx_plugins.plugins.base.search_command import run_search_command
from abx_plugins.plugins.base.utils import load_config

if TYPE_CHECKING:
    from abx_plugins.plugins.base.search_candidates import (
        Candidate,
        SearchBudget,
        SearchTerm,
    )


CONFIG_PATH = Path(__file__).with_name("config.json")
PAGE_SIZE = 100


def search(
    query: str,
    search_mode: str = "contents",
    *,
    environ: Mapping[str, str] | None = None,
    timeout: float | None = None,
    offset: int = 0,
    observe: Callable[[bool], None] | None = None,
) -> list[str]:
    """Search for snapshots in Sonic."""
    del search_mode
    sonic = import_module("sonic")
    search_client_cls: Any = sonic.SearchClient

    # Network clients need connection settings, not local Sonic server discovery.
    config = load_config(CONFIG_PATH, environ=environ, hydrate_binaries=False)

    client = search_client_cls(
        config.SEARCH_BACKEND_SONIC_HOST_NAME,
        config.SEARCH_BACKEND_SONIC_PORT,
        config.SEARCH_BACKEND_SONIC_PASSWORD,
    )
    protocol = import_module("sonic.client")
    pool_type = protocol.ConnectionPool
    if observe is not None:

        class ObservedConnectionPool(protocol.ConnectionPool):
            def _make_connection(self):
                try:
                    connection = super()._make_connection()
                except ConnectionRefusedError:
                    observe(False)
                    raise
                except socket.gaierror as err:
                    if err.errno == socket.EAI_NONAME:
                        observe(False)
                    raise
                observe(True)
                return connection

        pool_type = ObservedConnectionPool
    if timeout is not None or observe is not None:
        # sonic-client opens sockets through its pool. Assigning a timeout to
        # SearchClient itself leaves new connections at the 60-second default.
        client.pool = pool_type(
            host=client.host,
            port=client.port,
            password=config.SEARCH_BACKEND_SONIC_PASSWORD,
            channel=client.channel,
            timeout=60 if timeout is None else timeout,
        )
    try:
        with client:
            return client.query(
                config.SEARCH_BACKEND_SONIC_COLLECTION,
                config.SEARCH_BACKEND_SONIC_BUCKET,
                query,
                limit=PAGE_SIZE,
                offset=offset,
            )
    except (protocol.SonicServerError, protocol.ChannelError) as err:
        raise ConnectionError("Sonic could not complete the search") from err


def search_candidates(
    candidates: list[Candidate],
    terms: list[SearchTerm],
    budget: SearchBudget,
):
    from abx_plugins.plugins.base.search_candidates import Evidence, id_spellings

    # A capped Sonic QUERY provides ranked positive evidence. Its omission of
    # an ID says nothing about coverage or absence. Sonic also discards case
    # and token positions, so it cannot verify exact substrings.
    rows = {candidate.id: Evidence(candidate.id) for candidate in candidates}
    aliases = {
        alias: candidate.id
        for candidate in candidates
        for alias in id_spellings(candidate.id)
    }
    for term in terms:
        if not budget.remaining():
            break
        if term.mode != "word" or term.case_sensitive:
            continue
        try:
            offset = 0
            while True:
                results = search(
                    term.value,
                    timeout=max(0.001, budget.remaining()),
                    offset=offset,
                )
                for rank, found in enumerate(results, start=offset):
                    candidate_id = aliases.get(found)
                    if candidate_id is not None:
                        rows[candidate_id].matches[term.key] = True
                        rows[candidate_id].scores[term.key] = 1 / (1 + rank)
                if (
                    not budget.streaming
                    or len(results) < PAGE_SIZE
                    or all(term.key in row.matches for row in rows.values())
                ):
                    break
                offset += len(results)
        except (OSError, ValueError):
            break
    yield from rows.values()


def flush(
    snapshot_ids: Iterable[str],
    *,
    environ: Mapping[str, str] | None = None,
) -> None:
    """Remove snapshots from Sonic index."""
    sonic = import_module("sonic")
    ingest_client_cls: Any = sonic.IngestClient

    # The server may be remote; resolving its local executable adds work per call.
    config = load_config(CONFIG_PATH, environ=environ, hydrate_binaries=False)

    with ingest_client_cls(
        config.SEARCH_BACKEND_SONIC_HOST_NAME,
        config.SEARCH_BACKEND_SONIC_PORT,
        config.SEARCH_BACKEND_SONIC_PASSWORD,
    ) as ingest:
        for snapshot_id in snapshot_ids:
            try:
                ingest.flush_object(
                    config.SEARCH_BACKEND_SONIC_COLLECTION,
                    config.SEARCH_BACKEND_SONIC_BUCKET,
                    snapshot_id,
                )
            except Exception:
                pass


if __name__ == "__main__":
    raise SystemExit(
        run_search_command(search, flush, search_candidates=search_candidates),
    )

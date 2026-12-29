"""Sonic search and indexing hooks."""

import logging
import time


def search_word_pages_with_availability(word, *, environ, timeout, observe):
    """Observe the first real connection while preserving every indexed page."""
    yield from search_word_pages(
        word,
        environ=environ,
        timeout=timeout,
        observe=observe,
    )


def search_word_pages(word, *, environ, timeout, observe=None):
    """Enumerate positive postings in native order. Each socket call is bounded."""
    from .search import search

    offset = 0
    options = {"observe": observe} if observe is not None else {}
    while page := search(
        word,
        environ=environ,
        timeout=timeout,
        offset=offset,
        **options,
    ):
        yield page
        options.clear()
        # Some servers return fewer rows than the requested limit. Advance by
        # the actual page and request the next offset until the server says EOF.
        offset += len(page)


def search_word_hits_with_availability(word, *, environ, timeout, observe):
    """Observe the first real connection without making a second Sonic request."""
    yield from search_word_hits(word, environ=environ, timeout=timeout, observe=observe)


def search_word_hits(word, *, environ, timeout, observe=None):
    """Stream a bounded prefix of ranked positives without reading archive files."""
    from .search import PAGE_SIZE, search

    # The host applies permission and Boolean filters. Its first visible
    # match may be on Sonic's second page. Fetch it only if still consumed.
    deadline = time.monotonic() + timeout
    for offset in range(0, 500, PAGE_SIZE):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return
        try:
            options = {"observe": observe} if observe is not None else {}
            page = search(
                word,
                environ=environ,
                timeout=remaining,
                offset=offset,
                **options,
            )
        except OSError:
            # Keep earlier positives if the next network request fails. The
            # host treats every omitted posting as unknown and can continue.
            logging.getLogger(__name__).warning(
                "Sonic word lookup stopped at offset %s",
                offset,
                exc_info=True,
            )
            return
        for snapshot_id in page:
            # Socket timeouts bound individual operations. The consumer may
            # also spend time checking each batch against its active scope.
            if time.monotonic() >= deadline:
                return
            yield snapshot_id
        if len(page) < PAGE_SIZE:
            return


def get_update_jobs(host):
    from abx_plugins.plugins.base.search_index import index_job

    from .update import scan

    return (
        index_job(
            "on_Snapshot__99_index_sonic.py",
            label="Updating Sonic index",
            scan=scan,
            scan_batch_size=1,
            service="worker_sonic",
        ),
    )

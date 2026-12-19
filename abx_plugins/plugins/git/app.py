"""Crawl scheduling for the snapshot hook."""

MAX_CONCURRENT_SNAPSHOTS = 2


def can_start_early(url, plugins):
    return True

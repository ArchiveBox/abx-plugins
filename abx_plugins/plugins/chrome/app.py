"""Concurrent browser capture limits."""

MAX_CONCURRENT_SNAPSHOTS = 2


def get_max_concurrent_snapshots(config):
    # The capturing machine owns tab concurrency. Automatic admission also
    # counts non-browser work, so keep the two-tab default in that mode.
    return int(config["CRAWL_MAX_CONCURRENT_SNAPSHOTS"]) or MAX_CONCURRENT_SNAPSHOTS

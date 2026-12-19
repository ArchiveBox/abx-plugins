"""Crawl scheduling for the snapshot hook."""

MAX_CONCURRENT_SNAPSHOTS = 3


def can_start_early(url, plugins):
    # yt-dlp checks for a completed static download before requesting media.
    return "staticfile" not in plugins

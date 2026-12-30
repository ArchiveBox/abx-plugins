"""Crawl scheduling for the snapshot hook."""

from .fixtures import PK

RULE_IDS = {PK}


def can_start_early(url, plugins):
    # yt-dlp checks for a completed static download before requesting media.
    return "staticfile" not in plugins

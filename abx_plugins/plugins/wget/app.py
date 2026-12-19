"""Crawl scheduling for the snapshot hook."""

import mimetypes
from urllib.parse import urlsplit

MAX_CONCURRENT_SNAPSHOTS = 12


def can_start_early(url, plugins):
    # Let staticfile claim direct downloads before wget looks for its output.
    mime, encoding = mimetypes.guess_type(urlsplit(url).path)
    return "staticfile" not in plugins or (
        not encoding and mime in (None, "text/html", "application/xhtml+xml")
    )

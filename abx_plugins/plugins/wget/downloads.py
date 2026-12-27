"""Replay roots for Wget's saved host directory layout."""

import re
from urllib.parse import urlsplit

_REQUEST_LINE = re.compile(r"^--\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}--\s+(https?://\S+)")
_SAVED_LINE = re.compile(
    r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2} .* saved \[(\d+)(?:/\d+)?\]$",
)


# GNU Wget's verbose C-locale log records the actual size of each HTTP download.
# Keep the hostname from the request marker so redirects and page requisites
# are attributed to the server that sent the payload.
def completed_downloads(stderr: str) -> list[tuple[str, int]]:
    downloads = []
    hostname = None
    for line in stderr.splitlines():
        if request := _REQUEST_LINE.match(line):
            try:
                hostname = urlsplit(request[1]).hostname
            except ValueError:
                hostname = None
        elif hostname and (saved := _SAVED_LINE.match(line)):
            downloads.append((hostname, int(saved[1])))
            hostname = None
    return downloads

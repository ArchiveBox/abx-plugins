"""Recognize a saved bibliography without reading its entire graph."""

import re


def matches_file(name, *, path, mimetype, read_prefix):
    # Only the opening object is needed. References can span megabytes.
    return bool(re.search(rb'"@graph"\s*:\s*\[', read_prefix()))

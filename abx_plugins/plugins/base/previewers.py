"""Native renderers for individual saved files."""

import re


def matches_file(name, *, path, mimetype, read_prefix):
    return name != "source" or is_text(read_prefix())


def is_text(data):
    encoding = "utf-16" if data.startswith((b"\xff\xfe", b"\xfe\xff")) else "utf-8"
    text = data.decode(encoding, errors="replace")
    return not re.search(r"[\x00-\x08\x0e-\x1a\x1c-\x1f]", text)

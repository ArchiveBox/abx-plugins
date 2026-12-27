"""Recognize the saved array of papers without parsing the whole bibliography."""


def matches_file(name, *, path, mimetype, read_prefix):
    return read_prefix().removeprefix(b"\xef\xbb\xbf").lstrip().startswith(b"[")

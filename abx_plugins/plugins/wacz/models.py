"""Prefer an indexed capture when the same snapshot also has WARC files."""


def select_files(files):
    return sorted(files, key=lambda file: not file["name"].lower().endswith(".wacz"))

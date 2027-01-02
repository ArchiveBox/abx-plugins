import json


def read_books(data, url):
    return [json.loads(line) for line in data.splitlines() if line]


snapshot_preview_metadata = {"ebooks/books.ldjson": read_books}

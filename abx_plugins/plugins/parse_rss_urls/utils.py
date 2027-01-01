"""Article metadata shared by feed imports and the RSS/Atom snapshot hook."""

import re
from calendar import timegm
from datetime import datetime, timezone
from html import unescape


def looks_like_feed(content: str) -> bool:
    # The root may follow an XML declaration, comments or a DTD. Do not
    # load XML just to decide whether to leave this document to feedparser.
    header = content[:8192].lstrip("\ufeff \t\r\n")
    if not header.startswith("<"):
        return False
    root = re.search(r"<(?:[\w.-]+:)?([\w.-]+)(?=[\s/>])", header)
    return root is not None and root[1].lower() in {"rss", "feed", "rdf"}


def entry_metadata(item, feed):
    wallabag = feed.get("generator", "").lower() == "wallabag" or item.get(
        "id",
        "",
    ).startswith("wallabag:")
    url = item.get("link", "")
    if wallabag:
        # Older Wallabag feeds put the reader after the article, and
        # feedparser's entry.link keeps the last alternate link.
        for link in item.get("links", []):
            if link.get("rel", "alternate") == "alternate" and link.get("href"):
                url = link["href"]
                break

    # Wallabag publishes the save time, then changes updated on every edit.
    date = item.get("published_parsed") or item.get("updated_parsed")
    bookmarked_at = (
        datetime.fromtimestamp(timegm(date), tz=timezone.utc).isoformat()
        if date
        else None
    )
    tags = []
    for category in item.get("tags", []):
        # The term in Wallabag is a slug (e.g. t:ai-tools). Ordinary Atom
        # feeds use the term itself as the category identifier.
        name = (wallabag and category.get("label")) or category.get("term")
        if isinstance(name, str) and (tag := unescape(name).strip()):
            tags.append(tag)
    return url, bookmarked_at, list(dict.fromkeys(tags))

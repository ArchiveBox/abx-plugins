"""Article metadata shared by feed imports and the RSS/Atom snapshot hook."""

import io
import re
from calendar import timegm
from datetime import datetime, timezone
from html import unescape
from xml.etree import ElementTree


def bookmark_input_format(content: str, *, strict: bool = False) -> str | None:
    # A saved article can contain hundreds of links. Only the entry links
    # belong in the import, even when the user leaves the parser on auto.
    header = content[:8192].lstrip("\ufeff \t\r\n")
    if re.match(r"(?:<\?xml[^>]*>\s*)?<feed[\s>]", header) and re.search(
        r"<id>wallabag:|<generator\b[^>]*>wallabag</generator>",
        header,
        re.I,
    ):
        return "atom"
    return None


def article_url(links, default):
    # Wallabag 2.x lists the original article before a second alternate
    # pointing to its reader. Newer feeds put the reader in rel=via instead.
    # feedparser's entry.link keeps the *last* alternate in the older feed.
    return next(
        (
            link["href"]
            for link in links
            if link.get("rel", "alternate") == "alternate" and link.get("href")
        ),
        default,
    )


def iter_bookmarks(content: str):
    # The upload preview runs before the hook installs feedparser. Only
    # inspect direct Atom entry links and release article bodies as we go.
    if "<!DOCTYPE" in content:
        return
    atom = "{http://www.w3.org/2005/Atom}"
    try:
        for _, entry in ElementTree.iterparse(io.StringIO(content)):
            if entry.tag == atom + "entry":
                url = article_url(
                    (link.attrib for link in entry.findall(atom + "link")),
                    "",
                )
                if url:
                    yield {"url": url}
                entry.clear()
    except ElementTree.ParseError:
        # The preview also runs while a document is still being pasted.
        return


def entry_metadata(item, feed):
    wallabag = feed.get("generator", "").lower() == "wallabag" or item.get(
        "id",
        "",
    ).startswith("wallabag:")
    url = item.get("link", "")
    if wallabag:
        url = article_url(item.get("links", []), url)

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

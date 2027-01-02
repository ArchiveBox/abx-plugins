"""Read-only OPDS catalog and full-text search for kiwix-serve."""

from urllib.parse import quote, unquote, urlencode, urljoin, urlsplit
from uuid import NAMESPACE_URL, uuid5
from xml.etree import ElementTree

from .archives import count_label, public_result
from .transport import private_host, read

# Internet-in-a-Box serves multiple languages. Kiwix rejects a search
# across all of them, so scope the preset to the indexed English Wikipedia.
IIAB = "https://iiab.live/kiwix/content/wikipedia_en_all_maxi_2024-01"


def default_peers():
    from .models import Peer

    # Match the URL-derived IDs used by the form so an existing connection
    # keeps its saved state. Listing the presets never contacts either host.
    for url in ("https://kiwix.archivebox.io", IIAB):
        yield Peer(
            pk=uuid5(NAMESPACE_URL, url),
            adapter="kiwix",
            name=urlsplit(url).hostname,
            addresses=[url],
            status="available",
            version="",
        )


def server(url):
    base = url.strip().rstrip("/")
    parts = urlsplit(base)
    if (
        parts.scheme not in ("http", "https")
        or not parts.hostname
        or parts.username is not None
        or parts.port == 0
        or parts.query
        or parts.fragment
        or len(base) > 2048
        or not base.isascii()
        or "\\" in base
        or any(c.isspace() for c in base)
        or "/content/" in parts.path
    ):
        raise ValueError("Enter the Kiwix server URL.")
    if parts.scheme == "http" and not private_host(parts.hostname):
        raise ValueError("Use HTTPS or a local IP address.")
    return base


def xml(base, path, params, data):
    host = urlsplit(base).hostname
    body = read(
        base + path + "?" + urlencode(params),
        public=not private_host(host),
        loopback=data.get("local", False),
        # Large ZIM indexes on Internet-in-a-Box can take 20 seconds to
        # answer a single search even when the server connects immediately.
        response_timeout=30 if path == "/search" else None,
    )
    try:
        # Kiwix returns UTF-8 Atom or RSS. An HTML login page isn't a catalog.
        text = body.decode("utf-8")
        if "<!DOCTYPE" in text:
            raise ValueError("Expected a Kiwix XML response.")
        return ElementTree.fromstring(text)
    except (ElementTree.ParseError, UnicodeError) as exc:
        raise ValueError("Expected a Kiwix XML response.") from exc


def content_url(base, href, book=""):
    # A remote catalog or search result may supply absolute links. Only
    # expose content under the selected server, path prefix and collection.
    url = urljoin(base + "/", href)
    prefix = base + "/content/" + (quote(book, safe="") + "/" if book else "")
    path = unquote(urlsplit(href).path)
    if not url.startswith(prefix) or "\\" in path or ".." in path.split("/"):
        return ""
    return url


def collection_icon(base, url):
    # The search feed omits page images. The validated content link identifies
    # the ZIM even on a multi-book server, so all its hits share one cached icon.
    name, _, article = url.removeprefix(base + "/content/").partition("/")
    book = quote(unquote(name), safe="")
    # Older ZIMs put articles in the A namespace and icons in the - namespace.
    # They can lack the illustration metadata provided by newer editions.
    if article.startswith("A/"):
        return f"{base}/content/{book}/-/favicon"
    return f"{base}/raw/{book}/meta/Illustration_48x48@1"


def collections(base, query, data):
    root = xml(base, "/catalog/v2/entries", {"q": query, "count": 50}, data)
    if root.tag != "{http://www.w3.org/2005/Atom}feed":
        raise ValueError("Enter a kiwix-serve URL with an OPDS catalog.")
    books, counts = {}, {}
    for entry in root.findall("{*}entry"):
        link = entry.find('{*}link[@type="text/html"]')
        if link is None:
            continue
        url = content_url(base, link.get("href", ""))
        if not url:
            continue
        # books.name takes the ZIM filename from the content link. OPDS
        # <name> omits the edition and can select the wrong archive.
        book = unquote(url.removeprefix(base + "/content/").rstrip("/"))
        if (
            book
            and len(book) <= 253
            and "/" not in book
            and "?" not in book
            and "#" not in book
        ):
            books[book] = entry.findtext("{*}title") or book
            count = entry.findtext("{*}articleCount", "")
            if count.isdecimal():
                counts[book] = int(count)
    if not books:
        raise ValueError("No matching collections on this Kiwix server.")
    return books, counts


def connection(args, data):
    from .models import Peer

    base = server(args["url"])
    books, counts = collections(base, args.get("q", "").strip(), data)
    if "book" not in args:
        return {"books": books, "counts": counts}
    book = args["book"]
    if book and book not in books:
        raise ValueError("Choose a collection from this server.")
    url = base + "/content/" + quote(book, safe="") if book else base
    return Peer(
        pk=uuid5(NAMESPACE_URL, url),
        adapter="kiwix",
        name=(book or urlsplit(base).hostname).lower(),
        addresses=[url],
        status="connected",
        version="",
    )


def search(peer, query, *, data, stop_event, **options):
    base, _, name = peer.addresses[0].partition("/content/")
    if not query.strip() or stop_event.is_set():
        return
    book = unquote(name)
    params = {"pattern": query.strip(), "format": "xml", "pageLength": "20"}
    if book:
        params["books.name"] = book
    feed = xml(server(base), "/search", params, data)
    for item in feed.iterfind("channel/item"):
        if stop_event.is_set():
            return
        url = content_url(base, item.findtext("link") or "", book)
        title = item.findtext("title")
        if url and title:
            label = item.findtext("book/title")
            # Kiwix wraps search matches in <b>. Reading just .text often
            # returns only the leading ellipsis. Keep the words as plain text.
            snippet = item.find("description")
            description = "".join(snippet.itertext()) if snippet is not None else ""
            result = public_result(
                url,
                title,
                url,
                tags=[label],
                stats=count_label(item.findtext("wordCount"), "word"),
                description=description.lstrip(".… \t\r\n"),
            )
            yield dict(result, favicon_url=collection_icon(base, url))

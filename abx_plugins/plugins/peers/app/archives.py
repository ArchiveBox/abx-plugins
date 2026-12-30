"""Read-only public catalogs. Never send an ArchiveBox credential to a catalog."""

import re
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from html import unescape
from urllib.parse import quote, unquote, urlencode, urlsplit

from .transport import fetch, read


def public_result(url, title, snapshot, thumbnail="", date=""):
    if not title or title == url:
        parts = urlsplit(url)
        slug = unquote(parts.path.rstrip("/").split("/")[-1])
        title = " · ".join(filter(None, [re.sub("[-_]+", " ", slug), parts.hostname]))
    return dict(
        url=url,
        title=title,
        snapshot_url=snapshot,
        thumbnail_url=thumbnail,
        created_at=date,
        permissions="public",
    )


def target(query):
    value = query.strip().removeprefix("domain:").removeprefix("url:")
    if "://" not in value:
        value = "https://" + value
    url = urlsplit(value)
    if (
        url.scheme in ("http", "https")
        and url.hostname
        and "." in url.hostname
        and url.username is None
        and not re.search(r"\s", value)
    ):
        return url._replace(path=url.path or "/", fragment="").geturl()
    return ""


def timestamp(digits):
    return datetime.strptime(digits, "%Y%m%d%H%M%S").replace(tzinfo=UTC).isoformat()


def internet_archive(peer, query, *, torrents=False, **options):
    # The item catalog has titles and thumbnails. Its format index also
    # identifies items that the Internet Archive distributes via BitTorrent.
    term = query.strip() or "*:*"
    if torrents and not term.startswith("btih:"):
        term = f'({term}) AND format:"Archive BitTorrent" AND licenseurl:*'
    params = urlencode(
        {
            "q": term,
            "fl[]": ["identifier", "title", "publicdate"],
            "rows": 12,
            "output": "json",
        },
        doseq=True,
    )
    page = fetch("https://archive.org/advancedsearch.php?" + params, public=True)
    for item in page["response"]["docs"]:
        key = quote(item["identifier"], safe="")
        url = "https://archive.org/details/" + key
        title = (item.get("title") or key).replace("_", " ")
        if torrents:
            title = "BitTorrent · " + title
        yield public_result(
            url,
            title,
            url,
            "https://archive.org/services/img/" + key,
            item.get("publicdate", ""),
        )


def arquivo(peer, query, **options):
    if not query.strip():
        return
    url = target(query)
    params = {"versionHistory": url} if url else {"q": query}
    page = fetch(
        "https://arquivo.pt/textsearch?maxItems=12&" + urlencode(params),
        public=True,
    )
    for hit in page["response_items"]:
        snapshot = hit["linkToArchive"]
        thumb = hit.get("linkToScreenshot", "")
        if snapshot.startswith("https://arquivo.pt/") and thumb.startswith(
            "https://arquivo.pt/",
        ):
            yield public_result(
                hit["originalURL"],
                hit.get("title"),
                snapshot,
                thumb,
                timestamp(hit["tstamp"]),
            )


def ghostarchive(peer, query, *, stop_event, **options):
    if not query.strip():
        return
    base = "https://ghostarchive.org"
    term = query.strip().removeprefix("domain:").removeprefix("url:")
    page = read(base + "/search?" + urlencode({"term": term}), public=True).decode(
        errors="replace",
    )
    # Only follow archive IDs on Ghostarchive. The original URLs in this
    # table are arbitrary text and must never become server-side requests.
    for row in page.split("<tr>")[1:9]:
        if stop_event.is_set():
            return
        hit = re.search(
            r'href="/archive/([a-zA-Z0-9]+)">([^<]+)</a></td><td>([^<]+)',
            row,
        )
        if not hit:
            continue
        key, original, when = hit.groups()
        snapshot = base + "/archive/" + key
        title = ""
        try:
            html = read(snapshot, public=True).decode(errors="replace")
            if match := re.search(r"<title>([^<]+)</title>", html):
                title = unescape(match[1]).removesuffix(" | Ghostarchive")
            date = parsedate_to_datetime(when.strip()).isoformat()
        except (OSError, ValueError):
            date = ""
        yield public_result(
            unescape(original),
            title,
            snapshot,
            base + "/img2/" + key + ".png",
            date,
        )


def archive_today(peer, query, *, stop_event, **options):
    # TimeMaps are URL lookups. Avoid synthesizing captures for keyword searches.
    url = target(query)
    if not url:
        return
    page = read("https://archive.today/timemap/" + quote(url, safe=":/%"), public=True)
    now = datetime.now(UTC).strftime("%Y%m%d%H%M%S")
    for line in reversed(page.decode(errors="replace").splitlines()):
        if stop_event.is_set():
            return
        hit = re.match(
            r'<https?://archive\.(?:today|is|ph|li|md|fo|vn)/(\d{14})/(https?://[^>]+)>; rel="[^"]*memento',
            line,
        )
        if not hit or hit[1] > now:
            continue
        stamp, original = hit.groups()
        snapshot = "https://archive.today/" + stamp + "/" + original
        date = timestamp(stamp)
        result = public_result(original, "", snapshot, date=date)
        result["title"] += " · " + date[:10]
        yield result

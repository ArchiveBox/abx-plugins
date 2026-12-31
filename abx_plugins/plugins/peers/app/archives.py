"""Read-only public catalogs. Never send an ArchiveBox credential to a catalog."""

import re
from collections.abc import Iterator
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from html import unescape
from typing import Any
from urllib.parse import quote, unquote, urlencode, urlsplit

from .transport import fetch, read


def number(value):
    # Feeds mix JSON numbers with XML text. Ignore invalid optional counts
    # without losing the rest of a search page or accepting negative sizes.
    if type(value) is int and 0 <= value < 2**63:
        return value
    # Kiwix groups thousands in XML word counts, even on English feeds.
    if isinstance(value, str) and re.fullmatch(
        r"[0-9]{1,18}|[0-9]{1,3}(?:,[0-9]{3}){1,5}",
        value,
    ):
        return int(value.replace(",", ""))
    return None


def count_label(value, unit):
    count = number(value)
    if count is None:
        return ""
    return f"{count:,} {unit}{'' if count == 1 else 's'}"


def media_type(mime):
    if not isinstance(mime, str):
        return ""
    return mime.partition(";")[0].partition("/")[2].upper()


def public_result(
    url,
    title,
    snapshot,
    thumbnail="",
    date="",
    *,
    tags=(),
    size=None,
    stats="",
    description="",
) -> dict[str, Any]:
    # Remote labels are display-only. Keep them short, preserve source order
    # and never create local tags or links to local filters.
    labels = {}
    for tag in tags:
        if isinstance(tag, str) and 0 < len(label := " ".join(tag.split())) <= 32:
            labels.setdefault(label.casefold(), label)
            if len(labels) == 3:
                break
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
        metadata=dict(
            tags=list(labels.values()),
            output_size=number(size),
            stats=stats,
            description=" ".join(description.split())[:240]
            if isinstance(description, str)
            else "",
        ),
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


def internet_archive(peer, query, **options):
    for _, result in archive_items(query):
        yield result


def archive_items(query, *, torrents=False):
    term = query.strip() or "*:*"
    params = urlencode(
        {
            "q": f"({term}) AND btih:[* TO *]" if torrents else term,
            **({"sort[]": "downloads desc"} if torrents else {}),
            "fl[]": [
                "identifier",
                "title",
                "publicdate",
                "mediatype",
                "subject",
                "item_size",
                "files_count",
                *(["btih"] if torrents else []),
            ],
            "rows": 12,
            "output": "json",
        },
        doseq=True,
    )
    page = fetch("https://archive.org/advancedsearch.php?" + params, public=True)
    for item in page["response"]["docs"]:
        key = quote(item["identifier"], safe="")
        url = "https://archive.org/details/" + key
        title = unescape(item.get("title") or key).replace("_", " ")
        subjects = item.get("subject") or []
        if isinstance(subjects, str):
            subjects = subjects.split(";")
        yield (
            item.get("btih"),
            public_result(
                url,
                title,
                url,
                # Data dumps often have a blank generated JPEG. Use the
                # collection icon for datasets, keeping real media covers.
                ""
                if item.get("mediatype") == "data"
                else "https://archive.org/services/img/" + key,
                item.get("publicdate", ""),
                tags=[
                    item.get("mediatype"),
                    *(
                        s
                        for s in subjects
                        if isinstance(s, str) and s.casefold() not in title.casefold()
                    ),
                ],
                size=item.get("item_size"),
                stats=count_label(item.get("files_count"), "file"),
            ),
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
        thumb = hit.get("linkToScreenshot") or ""
        if snapshot.startswith("https://arquivo.pt/"):
            yield public_result(
                hit["originalURL"],
                hit.get("title"),
                snapshot,
                thumb if thumb.startswith("https://arquivo.pt/") else "",
                timestamp(hit["tstamp"]),
                tags=[media_type(hit.get("mimeType")), hit.get("collection")],
                size=hit.get("contentLength"),
                stats=f"HTTP {code}" if (code := number(hit.get("statusCode"))) else "",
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
        kind = re.search(r"</td>\s*<td>([^<]+)</td>", row[hit.end() :])
        title = ""
        html = ""
        date = ""
        try:
            date = parsedate_to_datetime(when.strip()).isoformat()
            html = read(snapshot, public=True).decode(errors="replace")
            if match := re.search(r"<title>([^<]+)</title>", html):
                title = unescape(match[1]).removesuffix(" | Ghostarchive")
        except (OSError, ValueError):
            pass
        yield public_result(
            unescape(original),
            title,
            snapshot,
            base + "/img2/" + key + ".png",
            date,
            tags=[
                unescape(kind[1]) if kind else "",
                "WARC" if '.warc"' in html else "",
            ],
        )


def capture_history(stamps) -> Iterator[dict[str, Any]]:
    """Plot the capture times from one TimeMap, without opening every replay."""
    if not stamps:
        return
    dates = [datetime.strptime(stamp, "%Y%m%d%H%M%S") for stamp in stamps]
    span = (dates[-1] - dates[0]).total_seconds()
    positions = [
        6 + round(88 * (date - dates[0]).total_seconds() / span) if span else 50
        for date in dates
    ]
    # Coalesce ticks that occupy the same pixel. The ordinal still distinguishes
    # close captures, including those outside the 50 newest rows we display.
    ticks = sorted(set(positions))
    for index in reversed(range(len(dates))):
        tags = []
        if not index:
            tags.append("First capture")
        else:
            if index == len(dates) - 1:
                tags.append("Latest")
            seconds = int((dates[index] - dates[index - 1]).total_seconds())
            for unit, duration in (
                ("day", 86400),
                ("hour", 3600),
                ("minute", 60),
                ("second", 1),
            ):
                if seconds >= duration:
                    tags.append(count_label(seconds // duration, unit) + " later")
                    break
        yield dict(
            tags=tags,
            stats=f"{index + 1:,} of {len(dates):,}" if len(dates) > 1 else "1 capture",
            preview=dict(
                ticks=ticks,
                position=positions[index],
                start=dates[0].year,
                end=dates[-1].year,
            ),
        )


def archive_today(peer, query, *, stop_event, **options):
    # TimeMaps are URL lookups. Avoid synthesizing captures for keyword searches.
    url = target(query)
    if not url:
        return
    page = read("https://archive.today/timemap/" + quote(url, safe=":/%"), public=True)
    now = datetime.now(UTC).strftime("%Y%m%d%H%M%S")
    captures = {}
    for line in page.decode(errors="replace").splitlines():
        if stop_event.is_set():
            return
        hit = re.match(
            r'<https?://archive\.(?:today|is|ph|li|md|fo|vn)/(\d{14})/(https?://[^>]+)>; rel="[^"]*memento',
            line,
        )
        if not hit or hit[1] > now:
            continue
        try:
            captures[hit[1]] = (hit[2], timestamp(hit[1]))
        except ValueError:
            continue
    stamps = sorted(captures)
    for stamp, history in zip(reversed(stamps), capture_history(stamps), strict=True):
        if stop_event.is_set():
            return
        original, date = captures[stamp]
        snapshot = "https://archive.today/" + stamp + "/" + original
        result = public_result(original, "", snapshot, date=date)
        result["metadata"].update(history)
        yield result

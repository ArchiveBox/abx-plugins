"""Small, optional saved-artifact summaries for server-rendered link previews."""

import json
import os
from datetime import date
from functools import cache
from html.parser import HTMLParser
from pathlib import Path
from stat import S_ISREG
from urllib.parse import unquote, urldefrag, urljoin, urlsplit

from abx_plugins.plugins.base.filesystem import resolve_contained_file
from abx_plugins.plugins.jsonld.metadata import Page as StructuredPage


class _Text(HTMLParser):
    def __init__(self):
        super().__init__()
        self.parts = []

    def handle_data(self, data):
        self.parts.append(data)


class Page(StructuredPage):
    def handle_starttag(self, tag, attrs):
        super().handle_starttag(tag, attrs)
        fields = dict(attrs)
        key = (fields.get("property") or fields.get("name") or "").lower()
        if tag == "meta" and (
            key.endswith(":image")
            or key
            in {
                "og:image",
                "og:image:url",
                "og:image:secure_url",
            }
        ):
            self.cover = self.cover or fields.get("content") or ""


def plain(value, limit):
    # Repeated Open Graph properties are ordered by preference.
    if isinstance(value, list) and value:
        value = value[0]
    if not isinstance(value, str):
        return ""
    parser = _Text()
    parser.feed(value)
    text = " ".join("".join(parser.parts).split())
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def first_plain(*values):
    return next((text for value in values if (text := plain(value, 300))), "")


def page_metadata(nodes, url=""):
    unkeyed = {}
    # A page can embed structured data for many unrelated things. An
    # organization logo or a recommended product is not the article cover.
    for item in nodes if isinstance(nodes, list) else [nodes]:
        if not isinstance(item, dict):
            continue
        if "@graph" in item:
            if page := page_metadata(item["@graph"], url):
                return page
        types = item.get("@type")
        if any(
            isinstance(kind, str)
            and kind.rsplit("/", 1)[-1]
            in {"Article", "NewsArticle", "BlogPosting", "TechArticle", "WebPage"}
            for kind in (types if isinstance(types, list) else [types])
        ):
            main = item.get("mainEntityOfPage")
            target = (
                item.get("url")
                or (main.get("@id") if isinstance(main, dict) else main)
                or item.get("@id")
            )
            if not url:
                return item
            if not target:
                unkeyed = unkeyed or item
                continue
            if isinstance(target, str):
                try:
                    if urldefrag(urljoin(url, target)).url == urldefrag(url).url:
                        return item
                except ValueError:
                    continue
    return unkeyed


def article_fields(seo, url=""):
    # The reader should never present a capture timestamp, snapshot title,
    # or screenshot as the publisher's own article metadata.
    page = page_metadata(seo.get("@graph"), seo.get("url") or url)
    byline = page.get("author")
    # Open Graph can point to a profile. Prefer a name from the page
    # graph or HTML author tag to displaying that URL as a byline.
    author = ""
    for raw in (
        seo.get("article:author"),
        byline.get("name") if isinstance(byline, dict) else byline,
        seo.get("author"),
        seo.get("citation_author"),
    ):
        name = first_plain(raw)
        if name and not name.lower().startswith(("http:", "https:", "//")):
            author = name
            break
    published = ""
    for raw in (
        seo.get("article:published_time"),
        page.get("datePublished"),
        seo.get("datePublished"),
        seo.get("pubdate"),
        seo.get("citation_publication_date"),
    ):
        if not (value := first_plain(raw)):
            continue
        try:
            # Citation metadata also uses YYYY/MM/DD. Keep the publisher's
            # calendar day without applying a timezone conversion.
            published = date.fromisoformat(value[:10].replace("/", "-")).isoformat()
            break
        except ValueError:
            continue
    fields = {
        "title": first_plain(
            seo.get("og:title"),
            page.get("headline"),
            page.get("name"),
            seo.get("title"),
        ),
        "author": author,
        "published": published,
        "alt": first_plain(seo.get("og:image:alt")),
    }
    return {key: value for key, value in fields.items() if value}


def read_article(data, url):
    if len(data) > 262144:
        return {}
    value = json.loads(data)
    return article_fields(value, url) if isinstance(value, dict) else {}


snapshot_preview_metadata = {"seo/seo.json": read_article}


def template_context(slot, context):
    if slot == "snapshot_header":
        if context.get("output_path_raw") not in context.get("article_outputs", ()):
            return {}
        # Only the selected reader requests saved fields. A web node may
        # have no local copy, so use the library's bounded metadata reader.
        if not context.get("STATIC_EXPORT"):
            fields, files = context["snapshot_preview_metadata"]("seo/seo.json")
            image = next(
                (
                    path
                    for path in files
                    if path and path.startswith("seo/featured-image.")
                ),
                "",
            )
            if image:
                fields["image"] = image
            return {"article": fields}
    elif (
        slot == "snapshot_head"
        and context.get("archive_remote")
        and not context.get("STATIC_EXPORT")
    ):
        # A web node's local cache is partial. Never probe it to build
        # the document head or delay every card on object storage.
        return {
            "social": {
                "title": context["title"] or context["url"],
                "description": context["url"],
            },
        }
    elif slot not in {"snapshot_head", "snapshot_thumbnail"}:
        return {}
    root = Path(context["output_dir"])
    files = context["output_files"]

    @cache
    def resolved_root():
        # Linux resolves through pinned descriptors; other platforms reuse the
        # canonical root across the metadata and image reads in this render.
        return None if hasattr(os, "O_PATH") else root.resolve()

    def read(path, limit=262144):
        if path not in files:
            return ""
        try:
            with (
                resolve_contained_file(root, path, resolved_root=resolved_root()) as (
                    source,
                    _info,
                ),
                source.open("rb") as handle,
            ):
                data = handle.read(limit + 1)
            # Never parse truncated JSON or load an unbounded capture into memory.
            if path.endswith((".json", ".jsonld")) and len(data) > limit:
                return ""
            return data[:limit].decode("utf-8", errors="replace")
        except (OSError, ValueError):
            return ""

    if slot == "snapshot_thumbnail":
        page = Page()
        page.feed(read(context["output_str"]))
        try:
            image = urljoin(context["url"], page.cover) if page.cover else ""
        except ValueError:
            image = ""
        return {"social": {"title": page.title[:140], "image": image}}

    def metadata(path):
        try:
            value = json.loads(read(path))
            return value if isinstance(value, dict) else {}
        except (ValueError, RecursionError):
            return {}

    @cache
    def article():
        # Most pages already have both social fields; only read the saved
        # article when SEO did not supply a usable value.
        return metadata("readability/Article.jsonld")

    seo = metadata("seo/seo.json")
    fields = article_fields(seo, context.get("url", ""))
    title = fields.get("title")
    if slot == "snapshot_header":
        if not seo:
            return {}
        image = next(
            (path for path in files if path.startswith("seo/featured-image.")),
            "",
        )
        # Older captures may only have the original Open Graph image in wget.
        # Match the saved manifest, never send the browser to the live page.
        if not image:
            for key in (
                "og:image:secure_url",
                "og:image",
                "og:image:url",
                "image",
            ):
                if not (value := first_plain(seo.get(key))):
                    continue
                try:
                    url = urlsplit(urljoin(context["url"], value))
                except ValueError:
                    continue
                path = f"wget/{url.netloc}{unquote(url.path)}"
                if path in files:
                    image = path
                    break
        if image:
            fields["image"] = image
        return {"article": fields} if fields else {}
    title = title or first_plain(
        article().get("headline"),
        context["title"],
        context["url"],
    )
    description = first_plain(
        seo.get("og:description"),
        seo.get("description"),
    )
    if not description:
        saved_article = article()
        description = first_plain(
            saved_article.get("description"),
            saved_article.get("description"),
        )
    if not description:
        for path in ("readability/content.txt", "htmltotext/htmltotext.txt"):
            if description := plain(read(path, 16384), 300):
                break
    if not description:
        description = plain(f"Archived snapshot of {context['url']}", 300)
    image = ""
    for plugin in context["primary_preview_plugins"]:
        for path, file_metadata in files.items():
            if file_metadata["plugin"] != plugin or Path(path).suffix.lower() not in {
                ".png",
                ".jpg",
                ".jpeg",
                ".webp",
            }:
                continue
            try:
                with resolve_contained_file(
                    root,
                    path,
                    resolved_root=resolved_root(),
                ) as (_source, file_stat):
                    if S_ISREG(file_stat.st_mode) and file_stat.st_size:
                        image = path
                        break
            except (OSError, ValueError):
                continue
        if image:
            break
    return {"social": {"title": title, "description": description, "image_path": image}}


def snapshot_thumbnail(context):
    """Read a producer's saved document. Only the advertised cover can use the network."""
    import socket
    from ipaddress import ip_address
    from urllib.parse import urlsplit
    from urllib.request import getproxies_environment

    import urllib3.util

    social = template_context("snapshot_thumbnail", context)["social"]
    url = social["image"]
    title = social["title"]
    if not url or getproxies_environment().keys() & {"http", "https", "all"}:
        return title, b""
    # Metadata is untrusted. Pin every redirect hop to the address checked
    # below, verify its certificate against the original host, send no cookies.
    try:
        for _ in range(4):
            target = urlsplit(url)
            host = target.hostname
            if (
                not host
                or target.scheme != "https"
                or target.username is not None
                or target.port not in (None, 443)
            ):
                break
            address = socket.gethostbyname(host)
            if not ip_address(address).is_global or ip_address(address).is_multicast:
                break
            with urllib3.HTTPSConnectionPool(
                address,
                server_hostname=host,
                timeout=2,
            ) as pool:
                uri = urllib3.util.parse_url(url).request_uri
                with pool.urlopen(
                    "GET",
                    uri,
                    headers={"Host": host},
                    retries=False,
                    redirect=False,
                    preload_content=False,
                ) as response:
                    if location := response.get_redirect_location():
                        url = urljoin(url, str(location))
                        continue
                    if response.status == 200 and response.headers.get(
                        "Content-Type",
                        "",
                    ).startswith("image/"):
                        return title, response.read(2_000_000, decode_content=False)
                    break
    except (OSError, ValueError, urllib3.exceptions.HTTPError):
        # An unavailable cover still leaves a usable page title.
        return title, b""
    return title, b""

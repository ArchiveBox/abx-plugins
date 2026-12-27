"""Small, optional saved-artifact summaries for server-rendered link previews."""

import json
import os
from datetime import date
from functools import cache
from html.parser import HTMLParser
from pathlib import Path
from stat import S_ISREG
from urllib.parse import unquote, urljoin, urlsplit

from abx_plugins.plugins.base.filesystem import resolve_contained_file


class _Text(HTMLParser):
    def __init__(self):
        super().__init__()
        self.parts = []

    def handle_data(self, data):
        self.parts.append(data)


class Page(HTMLParser):
    title = cover = tag = ""

    def handle_starttag(self, tag, attrs):
        self.tag = tag
        fields = dict(attrs)
        key = (fields.get("property") or fields.get("name") or "").lower()
        if tag == "meta" and key in {
            "og:image",
            "og:image:url",
            "og:image:secure_url",
            "twitter:image",
            "twitter:image:src",
        }:
            self.cover = self.cover or fields.get("content") or ""
        if tag == "script" and fields.get("type") == "application/ld+json":
            self.tag = "jsonld"

    def handle_endtag(self, tag):
        self.tag = ""

    def handle_data(self, data):
        if self.tag == "title" and not self.title:
            self.title = " ".join(data.split())
        elif self.tag == "jsonld" and not self.cover:
            # The first image may be a URL, a list, or a schema.org ImageObject.
            def read_image(item):
                value = (
                    item.get("image")
                    or item.get("thumbnailUrl")
                    or item.get("primaryImageOfPage")
                )
                if not value and item.get("@type") == "ImageObject" and not self.cover:
                    value = item
                if isinstance(value, list) and value:
                    value = value[0]
                if isinstance(value, dict):
                    value = value.get("url") or value.get("contentUrl")
                if isinstance(value, str):
                    self.cover = value
                return item

            try:
                json.loads(data, object_hook=read_image)
            except (ValueError, RecursionError):
                # Invalid structured data does not invalidate later meta tags.
                return


def template_context(slot, context):
    outputs = []
    if slot == "snapshot_header":
        # Only the two article readers need this fragment. Most snapshots
        # have no SEO capture or no reader, so skip even the metadata read.
        outputs = [
            item["path"]
            for item in context["archiveresults"]
            if (item.get("path") or "").startswith(("readability/", "defuddle/"))
            and item["path"].endswith((".html", ".md", ".txt"))
        ]
        if not outputs or "seo/seo.json" not in context["output_files"]:
            return {}
        # The same article may also be opened in its saved Markdown or text format.
        for output in outputs.copy():
            stem = output.rsplit(".", 1)[0]
            for suffix in (".html", ".md", ".txt"):
                if stem + suffix in context["output_files"] and stem + suffix != output:
                    outputs.append(stem + suffix)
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
            if path.endswith(".json") and len(data) > limit:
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

    @cache
    def article():
        # Most pages already have both social fields; only read the saved
        # article when SEO did not supply a usable value.
        return metadata("readability/article.json")

    seo = metadata("seo/seo.json")
    title = first_plain(
        seo.get("og:title"),
        seo.get("twitter:title"),
        seo.get("title"),
    )
    if outputs:
        if not seo:
            return {}
        # The reader should never present a capture timestamp, snapshot title,
        # or screenshot as the publisher's own article metadata.
        author = first_plain(
            seo.get("author"),
            seo.get("article:author"),
            seo.get("citation_author"),
        )
        if author.startswith(("http://", "https://")):
            author = ""
        published = ""
        for key in (
            "article:published_time",
            "datePublished",
            "pubdate",
            "citation_publication_date",
        ):
            if not (value := first_plain(seo.get(key))):
                continue
            try:
                # Citation metadata also uses YYYY/MM/DD. Keep the publisher's
                # calendar day without applying a timezone conversion.
                published = date.fromisoformat(value[:10].replace("/", "-")).isoformat()
                break
            except ValueError:
                continue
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
                "twitter:image",
                "twitter:image:src",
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
        fields = {
            "title": title,
            "author": author,
            "published": published,
            "image": image,
        }
        if image:
            fields["alt"] = first_plain(
                seo.get("og:image:alt"),
                seo.get("twitter:image:alt"),
            )
        return {
            "article": {key: value for key, value in fields.items() if value},
            "article_outputs": json.dumps(outputs),
        }
    title = title or first_plain(
        article().get("title"),
        context["title"],
        context["url"],
    )
    description = first_plain(
        seo.get("og:description"),
        seo.get("twitter:description"),
        seo.get("description"),
    )
    if not description:
        saved_article = article()
        description = first_plain(
            saved_article.get("excerpt"),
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

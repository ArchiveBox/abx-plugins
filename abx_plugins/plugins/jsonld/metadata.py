"""Offline, bounded HTML metadata extraction for in-progress thumbnails."""

import json
from html.parser import HTMLParser


class Page(HTMLParser):
    title = cover = tag = ""

    def handle_starttag(self, tag, attrs):
        self.tag = tag
        fields = dict(attrs)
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

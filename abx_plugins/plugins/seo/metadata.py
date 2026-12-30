"""Offline, bounded HTML metadata extraction for in-progress thumbnails."""

import json
from html.parser import HTMLParser
from urllib.parse import urldefrag, urljoin


def graph_nodes(nodes):
    for item in nodes if isinstance(nodes, list) else [nodes]:
        if not isinstance(item, dict):
            continue
        graph = item.get("@graph", item)
        for node in graph if isinstance(graph, list) else [graph]:
            if not isinstance(node, dict):
                continue
            yield node


def node_types(node):
    types = node.get("@type")
    return {
        kind.rsplit("/", 1)[-1]
        for kind in (types if isinstance(types, list) else [types])
        if isinstance(kind, str)
    }


def page_metadata(nodes, url=""):
    unkeyed = {}
    image = {}
    # A page can embed structured data for many unrelated things. An
    # organization logo or a recommended product is not the article cover.
    for node in graph_nodes(nodes):
        types = node_types(node)
        # A bare image block can supply a cover if no page identifies itself.
        if (
            not types
            and (node.get("image") or node.get("thumbnailUrl"))
            and not any(key in node for key in ("url", "@id", "mainEntityOfPage"))
        ):
            image = image or node
            continue
        if types.isdisjoint(
            {"Article", "NewsArticle", "BlogPosting", "TechArticle", "WebPage"},
        ):
            continue
        main = node.get("mainEntityOfPage")
        target = (
            node.get("url")
            or (
                (main.get("@id") or main.get("url")) if isinstance(main, dict) else main
            )
            or node.get("@id")
        )
        if not url:
            return node
        if not target:
            unkeyed = unkeyed or node
            continue
        if isinstance(target, str):
            try:
                if urldefrag(urljoin(url, target)).url == urldefrag(url).url:
                    return node
            except ValueError:
                continue
    return unkeyed or image


class Page(HTMLParser):
    title = document_title = cover = ""
    structured = in_title = False

    def __init__(self, url=""):
        super().__init__()
        self.url = url
        self.nodes = []

    def handle_starttag(self, tag, attrs):
        fields = dict(attrs)
        self.in_title = tag == "title" and not self.document_title
        self.structured = (
            tag == "script" and fields.get("type") == "application/ld+json"
        )
        if tag != "meta":
            return
        key = (fields.get("property") or fields.get("name") or "").lower()
        if key == "og:title":
            self.title = fields.get("content") or self.title
        if key.endswith(":image") or key in {"og:image:url", "og:image:secure_url"}:
            self.cover = self.cover or fields.get("content") or ""

    def handle_endtag(self, tag):
        self.in_title = False
        self.structured = False

    def handle_data(self, data):
        # The HTML title often precedes higher-priority metadata in the head.
        if self.in_title:
            self.document_title = " ".join(data.split())
        if not self.structured:
            return
        try:
            nodes = json.loads(data)
        except (ValueError, RecursionError):
            return
        self.nodes.extend(nodes if isinstance(nodes, list) else [nodes])

    def close(self):
        super().close()
        # A later script may identify the permalink after a list of recommendations.
        page = page_metadata(self.nodes, self.url)
        title = page.get("headline") or page.get("name")
        if not self.title and isinstance(title, str):
            self.title = title
        image = (
            page.get("image")
            or page.get("primaryImageOfPage")
            or page.get("thumbnailUrl")
        )
        if isinstance(image, list) and image:
            image = image[0]
        if isinstance(image, dict):
            ref = image.get("@id")
            image = image.get("url") or image.get("contentUrl")
            # Publishers may put the cover in another script alongside logos
            # and recommendations. Keep the fragment that identifies the image.
            if not image and isinstance(ref, str) and ref:
                for node in graph_nodes(self.nodes):
                    key = node.get("@id")
                    if (
                        not isinstance(key, str)
                        or not key
                        or "ImageObject" not in node_types(node)
                    ):
                        continue
                    try:
                        if urljoin(self.url, key) == urljoin(self.url, ref):
                            image = node.get("url") or node.get("contentUrl")
                            break
                    except ValueError:
                        continue
        if not self.cover and isinstance(image, str):
            self.cover = image

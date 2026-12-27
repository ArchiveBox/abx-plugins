#!/usr/bin/env -S abxpkg run --script python3
# /// script
# requires-python = ">=3.12"
# ///
"""Read saved X (Twitter) posts, reply chains and engagement."""

import re
from urllib.parse import urlsplit, urljoin
from abx_plugins.plugins.jsonld.social import capture, _Discussion, _post


class Twitter(_Discussion):
    tags = ("article",)

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "article":
            self.current = _post("", reply=attrs.get("data-in-reply-to-status-id"))
            self.posts.append(self.current)
        if self.current is None:
            return
        if tag == "a" and re.match(r"^/[^/]+/status/\d+", attrs.get("href") or ""):
            url = urljoin(self.url, attrs["href"])
            if not self.current.get("url"):
                path = urlsplit(url).path.split("/")
                self.current.update(url=url, author="@" + path[1])
                self.current["@id"] = path[3]
        # The public X thread connects adjacent avatars with two halves
        # of a line. Require both halves, never infer a reply from order.
        if tag == "span" and attrs.get("aria-hidden") == "true":
            classes = (attrs.get("class") or "").split()
            if "-mb-vertical" in classes and "rounded-t-full" in classes:
                self.current["continues"] = True
            if (
                "-top-vertical" in classes
                and "rounded-b-full" in classes
                and len(self.posts) > 1
            ):
                previous = self.posts[-2]
                if previous.get("continues") and previous.get("@id"):
                    self.current.setdefault("parentItem", {"@id": previous["@id"]})
                    self.current["@type"] = "Comment"
        # The compact count on the page is rounded. The accessible label
        # retains the integer and names each engagement metric.
        for count, kind in re.findall(
            r"([0-9,]+) (likes?|repl(?:y|ies)|views?)\b",
            attrs.get("aria-label") or "",
            re.I,
        ):
            field = (
                "like_count"
                if kind.lower().startswith("like")
                else "view_count"
                if kind.lower().startswith("view")
                else "commentCount"
            )
            if count.replace(",", "").isdigit():
                self.current[field] = int(count.replace(",", ""))
        if tag == "time" and attrs.get("datetime"):
            self.current["datePublished"] = attrs["datetime"]
        if attrs.get("data-testid") == "tweetText" or (
            tag == "div" and attrs.get("lang")
        ):
            self.text_tag = tag


capture(
    __file__,
    r"/(?:i/web|[^/]+)/status/\d+",
    discussion=Twitter,
)

#!/usr/bin/env -S abxpkg run --script python3
# /// script
# requires-python = ">=3.12"
# ///
"""Read saved Reddit submissions, nested comments and scores."""

import re
from urllib.parse import urlsplit
from abx_plugins.plugins.jsonld.social import (
    capture,
    _Discussion,
    _post,
    _Markup,
    _extract,
)


class Reddit(_Discussion):
    tags = ("shreddit-post", "shreddit-comment")

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag in ("shreddit-post", "shreddit-comment"):
            if tag == "shreddit-comment" and attrs.get("parentid") is None:
                attrs["parentid"] = attrs.get("parent-id") or attrs.get("postid")
            self.current = _post(
                "",
                attrs.get("author"),
                date=attrs.get("created-timestamp"),
                identifier=attrs.get("thingid") or attrs.get("id"),
                reply=attrs.get("parentid"),
                url=attrs.get("permalink"),
                comments=attrs.get("comment-count"),
            )
            self.current.update(
                headline=attrs.get("post-title"),
                score=attrs.get("score"),
            )
            self.posts.append(self.current)
        if self.current is None:
            return
        if tag == "time" and attrs.get("datetime"):
            self.current["datePublished"] = attrs["datetime"]
        if attrs.get("slot") in ("text-body", "comment") or (
            tag == "div" and attrs.get("lang")
        ):
            self.text_tag = tag


class Embed(_Markup):
    def match(self, tag, attr, tokens, field):
        if tag == "embed-event-handler":
            self.main["post_id"] = attr.get("id") or ""
        if tag == "a" and (
            match := re.match(
                r"https://www\.reddit\.com/user/([\w-]+)",
                attr.get("href") or "",
            )
        ):
            self.main.setdefault("author", [match[1]])
        if tag == "faceplate-timeago":
            self.main.setdefault("date", attr.get("ts"))
        if tag == "faceplate-number":
            self.main.setdefault("score", attr.get("number"))
        if (attr.get("id") or "") == self.main.get(
            "post_id",
            "",
        ) + "-post-rtjson-content":
            field = "body"
        return field

    def extract(self, data, url):
        main = super().extract(data, url)
        # Embedded posts have no shreddit-post wrapper. Require Reddit's
        # own matching post ID so error and recommendation pages cannot match.
        post_id = self.main.get("post_id", "")
        if not post_id.startswith("t3_") or f"/comments/{post_id[3:]}/" not in url:
            return {}
        main.update(
            datePublished=self.main.get("date"),
            score=self.main.get("score"),
        )
        return main


def extract(root, url, **kwargs):
    parsed = urlsplit(url)
    host = parsed.hostname
    if host != "embed.reddit.com":
        return _extract(root, url, discussion=Reddit, **kwargs)
    # The browser and wget archive independently. Only inspect this
    # permalink's own files, never a linked page or a directory scan.
    paths = [root / "dom/output.html"]
    if re.fullmatch(r"/r/[\w-]+/comments/[a-z0-9]+/[\w-]+/", parsed.path):
        paths.append(root / "wget" / host / parsed.path.strip("/") / "index.html")
    for path in paths:
        try:
            if not path.is_file() or path.stat().st_size > 8 * 1024 * 1024:
                continue
            post = Embed({"headline": "h1"}).extract(
                path.read_text(errors="replace"),
                url,
            )
        except (OSError, ValueError, RecursionError):
            continue
        if post.get("headline") and post.get("author"):
            return [post]
    return []


capture(
    __file__,
    r"/(?:r/[^/]+/)?comments/[a-zA-Z0-9]+",
    extract=extract,
)

#!/usr/bin/env -S abxpkg run --script python3
# /// script
# requires-python = ">=3.12"
# ///
"""Read saved X (Twitter) posts, reply chains and engagement."""

import json
import re
from pathlib import Path
from urllib.parse import urlsplit, urljoin
from abx_plugins.plugins.base.filesystem import resolve_contained_file
from abx_plugins.plugins.jsonld.social import (
    capture,
    _Discussion,
    _extract,
    _objects,
    _post,
)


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


def extract(root, url, **kwargs):
    posts = _extract(root, url, discussion=Twitter, **kwargs)
    if not posts:
        return posts

    # X draws a line to the preceding ancestor, but sibling replies have
    # no line. Match reply_to_results.rest_id from the saved TweetDetail
    # response instead of guessing from the order of posts in the DOM.
    by_id = {post["@id"]: post for post in posts if isinstance(post.get("@id"), str)}
    try:
        with (
            resolve_contained_file(root, "responses/index.jsonl") as (index, _),
            index.open("rb") as lines,
        ):
            for line in lines:
                if b"/TweetDetail" not in line:
                    continue
                try:
                    record = json.loads(line)
                    if not isinstance(record, dict) or record.get("status") != 200:
                        continue
                    if not re.match(
                        r"^https://api\.x\.com/graphql/[^/]+/TweetDetail(?:\?|$)",
                        str(record.get("url")),
                    ):
                        continue
                    path = Path(str(record.get("path")))
                    if path.parent != Path("all"):
                        continue
                    with resolve_contained_file(root, Path("responses") / path) as (
                        source,
                        info,
                    ):
                        if info.st_size > 8 * 1024 * 1024:
                            continue
                        data = json.loads(source.read_bytes())
                    for item in _objects(data):
                        if item.get("__typename") != "Tweet":
                            continue
                        rest_id = item.get("rest_id")
                        reply_to_results = item.get("reply_to_results")
                        if not isinstance(rest_id, str) or rest_id not in by_id:
                            continue
                        if not isinstance(reply_to_results, dict):
                            continue
                        if (
                            re.fullmatch(
                                r"[0-9]+",
                                str(reply_to_results.get("rest_id")),
                            )
                            and reply_to_results["rest_id"] != rest_id
                        ):
                            by_id[rest_id]["parentItem"] = {
                                "@id": reply_to_results["rest_id"],
                            }
                except (OSError, ValueError, RecursionError):
                    continue
    except (OSError, ValueError):
        pass
    return posts


capture(
    __file__,
    r"/(?:i/web|[^/]+)/status/\d+",
    extract=extract,
)

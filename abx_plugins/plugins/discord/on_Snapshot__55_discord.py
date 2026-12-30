#!/usr/bin/env -S abxpkg run --script python3
# /// script
# requires-python = ">=3.12"
# ///
"""Read saved Discord message permalinks and community discussion threads."""

import re
from urllib.parse import urlsplit
from abx_plugins.plugins.jsonld.social import capture, _Markup, _get


class Discord(_Markup):
    def match(self, tag, attr, tokens, field):
        # Public Discord exports and the chat client both preserve message
        # IDs. Only connect replies when an explicit message link exists.
        if match := re.fullmatch(
            r"(?:chat-messages-\d+|message)-(\d+)",
            (attr.get("id") or ""),
        ):
            field = "comment"
            attr["data-comment-id"] = match[1]
        elif self.current is not self.main:
            if (attr.get("id") or "").startswith(
                "message-content-",
            ) or "break-words" in tokens:
                field = "text"
            elif (attr.get("id") or "").startswith("message-username-") or (
                attr.get("href") or ""
            ).startswith("/u/"):
                field = "user"
            elif target := re.search(
                r"/channels/\d+/\d+/(\d+)$",
                attr.get("href") or "",
            ):
                if self.field != "text":
                    self.current["parent"] = target[1]
        elif (
            tag == "a"
            and (attr.get("href") or "").startswith("/u/")
            and not self.main.get("author")
        ):
            # Answer Overflow renders the question before the message list.
            field = "author"
        return field

    def extract(self, data, url):
        main = super().extract(data, url)
        comments = main.get("comment", [])
        if "/channels/" in url:
            # A virtualized chat window also includes unrelated neighbours.
            # Follow references from the requested message only.
            target = urlsplit(url).path.rsplit("/", 1)[-1]
            messages = {str(c.get("@id")): c for c in comments}
            if target not in messages:
                return {}
            root = messages[target]
            root.pop("parentItem", None)
            root.update({"@type": "SocialMediaPosting", "url": url})
            for key, reply in messages.items():
                ref = str(_get(reply, "parentItem", "@id"))
                if ref in messages and key != target:
                    messages[ref].setdefault("comment", []).append(reply)
            return root
        return main


def supplement(post, meta):
    if post.get("author") and post.get("comment") and not post.get("articleBody"):
        post["articleBody"] = meta("description")


capture(
    __file__,
    r"/(?:m/\d+|channels/\d+/\d+/\d+|hc/[\w-]+/community/posts/\d+)",
    markup=Discord,
    supplement=supplement,
    comment="comment",
    text="comment-body",
    user="comment-author",
    votes="vote-sum",
    body="post-body",
    headline="post-title",
    author="post-author",
)

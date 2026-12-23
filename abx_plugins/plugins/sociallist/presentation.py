"""Project only archived post fields into the library's JSON previews."""

import json
import re
from html.parser import HTMLParser
from typing import Any
from urllib.parse import urljoin, urlsplit


def _objects(value):
    if isinstance(value, dict):
        yield value
        for child in value.values():
            yield from _objects(child)
    elif isinstance(value, list):
        for child in value:
            yield from _objects(child)


def _get(obj: Any, *keys: str) -> Any:
    for key in keys:
        if not isinstance(obj, dict):
            return None
        obj = obj.get(key)
    return obj


def _post(
    body,
    author=None,
    *,
    date=None,
    url=None,
    likes=None,
    comments=None,
    reply=None,
    identifier=None,
):
    item: dict[str, Any] = {
        "@type": "Comment" if reply else "SocialMediaPosting",
        "articleBody": body if isinstance(body, str) else "",
    }
    if isinstance(author, str) and author:
        item["author"] = {"@type": "Person", "name": author}
    if isinstance(likes, (int, str)):
        item["interactionStatistic"] = {
            "@type": "InteractionCounter",
            "interactionType": "https://schema.org/LikeAction",
            "userInteractionCount": likes,
        }
    for field, value in (
        ("datePublished", date),
        ("url", url),
        ("commentCount", comments),
        ("@id", identifier),
    ):
        if isinstance(value, (str, int)):
            item[field] = value
    if isinstance(reply, (str, int)) and reply:
        item["parentItem"] = {"@id": str(reply)}
    return item


def _facebook(records):
    # A story is split across the message, actor, and feedback sections.
    # Join by captured IDs, not by order or the actor's display name.
    stories, feedback, comments = {}, {}, {}
    for node in records:
        key = node.get("id")
        if not isinstance(key, str):
            continue
        if node.get("__typename") == "Comment" and _get(node, "body", "text"):
            comments[key] = node
        if node.get("reaction_count") or node.get("comment_rendering_instance"):
            feedback.setdefault(key, {}).update(node)
        if (
            node.get("post_id")
            or _get(node, "message", "text")
            or node.get("permalink_url")
        ):
            story = stories.setdefault(key, {})
            for field in ("post_id", "creation_time", "permalink_url", "url"):
                if node.get(field):
                    story[field] = node[field]
            for actor in (
                (node.get("actors") or [])
                if isinstance(node.get("actors"), list)
                else []
            ):
                if _get(actor, "name"):
                    story["author"] = actor["name"]
            if _get(node, "message", "text"):
                story["body"] = node["message"]["text"]
            if isinstance(_get(node, "feedback", "id"), str):
                story["feedback"] = node["feedback"]["id"]
    for key, story in stories.items():
        if not story.get("body") or not story.get("post_id"):
            continue
        info = feedback.get(story.get("feedback"), {})
        post = _post(
            story["body"],
            story.get("author"),
            date=story.get("creation_time"),
            identifier=key,
            url=story.get("permalink_url") or story.get("url"),
            likes=_get(info, "reaction_count", "count"),
            comments=_get(
                info,
                "comment_rendering_instance",
                "comments",
                "total_count",
            ),
        )
        # A group can have many posts. Never attach a comment from a different
        # story just because both appeared in the same page's hydration data.
        post["comment"] = [
            _post(
                c["body"]["text"],
                _get(c, "author", "name"),
                identifier=c["id"],
                date=c.get("created_time"),
                url=c.get("url"),
                reply=_get(c, "comment_parent", "id") or key,
            )
            for c in comments.values()
            if (
                story.get("feedback")
                and _get(c, "parent_feedback", "id") == story["feedback"]
            )
            or str(story["post_id"]) in re.split(r"[/?&=]", str(c.get("url") or ""))
        ]
        yield post


def _comments(obj, parent):
    # Instagram uses connection edges for posts and reels. TikTok can return
    # replies in a child list or as siblings that reference the parent ID.
    for key in (
        "comments_connection",
        "edge_media_to_parent_comment",
        "edge_threaded_comments",
        "preview_comments",
        "comments",
        "reply_comment",
    ):
        entries = obj.get(key)
        if isinstance(entries, dict):
            entries = entries.get("edges")
        if not isinstance(entries, list):
            continue
        for edge in entries:
            if not isinstance(edge, dict):
                continue
            comment = edge.get("node", edge)
            if not isinstance(_get(comment, "text"), str):
                continue
            key_id = comment.get("pk") or comment.get("cid") or comment.get("id")
            target = comment.get("parent_comment_id") or comment.get(
                "reply_to_reply_id",
            )
            if not target or target == "0":
                target = comment.get("reply_id")
            yield _post(
                comment["text"],
                _get(comment, "user", "username")
                or _get(comment, "owner", "username")
                or _get(comment, "user", "uniqueId"),
                identifier=key_id,
                date=comment.get("created_at") or comment.get("createTime"),
                likes=comment.get("comment_like_count", comment.get("digg_count")),
                reply=target if target and target != "0" else parent,
            )
            yield from _comments(comment, key_id or parent)


class _Discussion(HTMLParser):
    """Read inert saved HTML. Never send scripts or entire page state to a card."""

    def __init__(self, url):
        super().__init__()
        self.url = url
        self.host = (urlsplit(url).hostname or "").removeprefix("www.")
        self.twitter = self.host in ("x.com", "twitter.com")
        self.posts = []
        self.scripts = []
        self.script = False
        self.current = None
        self.text_tag = None

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "script":
            self.script = attrs.get("type") == "application/json"
        if tag in ("shreddit-post", "shreddit-comment"):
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
        if tag == "article" and self.twitter:
            self.current = _post("", reply=attrs.get("data-in-reply-to-status-id"))
            self.posts.append(self.current)
        if self.current is None:
            return
        if (
            self.twitter
            and tag == "a"
            and re.match(r"^/[^/]+/status/\d+", attrs.get("href") or "")
        ):
            url = urljoin(self.url, attrs["href"])
            if not self.current.get("url"):
                path = urlsplit(url).path.split("/")
                self.current.update(url=url, author="@" + path[1])
                self.current["@id"] = path[3]
        if self.twitter:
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
        if (
            attrs.get("slot") in ("text-body", "comment")
            or attrs.get("data-testid") == "tweetText"
            or (tag == "div" and attrs.get("lang"))
        ):
            self.text_tag = tag

    def handle_endtag(self, tag):
        if tag == "script":
            self.script = False
        if tag == self.text_tag:
            self.text_tag = None
        if tag in ("article", "shreddit-post", "shreddit-comment"):
            self.current = None
            self.text_tag = None

    def handle_data(self, data):
        if self.script:
            try:
                self.scripts.append(json.loads(data))
            except (ValueError, RecursionError):
                pass
        elif self.current is not None and self.text_tag:
            self.current["articleBody"] += data

    def items(self):
        records = _objects(self.scripts)
        if self.host == "facebook.com" or self.host.endswith(".facebook.com"):
            yield from _facebook(records)
        elif self.host == "instagram.com":
            # The caption, counters and comment connection can be separate
            # fragments with the same shortcode. Ignore suggested posts.
            path = urlsplit(self.url).path.split("/")
            media = {}
            for obj in records:
                code = obj.get("code") or obj.get("shortcode")
                if code and code in path:
                    media.update({k: v for k, v in obj.items() if v is not None})
            if media:
                post = _post(
                    _get(media, "caption", "text"),
                    _get(media, "user", "username") or _get(media, "owner", "username"),
                    date=media.get("taken_at"),
                    likes=media.get("like_count"),
                    comments=media.get("comment_count"),
                    url=self.url,
                )
                post["comment"] = list(_comments(media, self.url))
                yield post
        elif self.host == "tiktok.com":
            for obj in records:
                video = _get(obj, "itemInfo", "itemStruct")
                if (
                    isinstance(video, dict)
                    and video.get("desc")
                    and str(video.get("id")) in urlsplit(self.url).path.split("/")
                ):
                    post = _post(
                        video.get("desc"),
                        _get(video, "author", "uniqueId"),
                        date=video.get("createTime"),
                        likes=_get(video, "stats", "diggCount"),
                        comments=_get(video, "stats", "commentCount"),
                        url=self.url,
                    )
                    post["comment"] = list(_comments(video, self.url))
                    yield post
        for item in self.posts:
            item.pop("continues", None)
            if item["articleBody"] or item.get("headline"):
                yield item


def saved_posts(data, url):
    parser = _Discussion(url)
    host = parser.host
    if host not in {
        "x.com",
        "twitter.com",
        "reddit.com",
        "facebook.com",
        "instagram.com",
        "tiktok.com",
    } and not host.endswith((".reddit.com", ".facebook.com")):
        return []
    parser.feed(data.decode("utf-8", errors="replace"))
    parser.close()
    # Hydration scripts often repeat an entity in both the feed and detail state.
    return list(
        {
            (item.get("url"), item.get("@id"), item.get("articleBody")): item
            for item in parser.items()
        }.values(),
    )


def forum_records(data, url):
    # Interrupted JSONL captures may end halfway through the final record.
    rows = []
    for line in data.splitlines():
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if isinstance(record, dict) and record.get("type") in ("thread", "post"):
            rows.append(record)
    return rows


def saved_json(data, url):
    return json.loads(data)


snapshot_preview_metadata = {
    "forumdl/forum.jsonl": forum_records,
    "telegram/telegram.json": saved_json,
    "whatsapp/whatsapp.json": saved_json,
    "pinterest/pinterest.json": saved_json,
    "gallerydl/*.json": saved_json,
    "dom/output.html": saved_posts,
}

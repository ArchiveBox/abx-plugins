"""Shared Schema.org post extraction from existing DOM and SEO captures."""

import argparse
import json
from datetime import UTC, datetime
from pathlib import Path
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
                likes=_get(c, "feedback", "reaction_count", "count")
                if _get(c, "feedback", "reaction_count", "count") is not None
                else _get(
                    feedback,
                    _get(c, "feedback", "id"),
                    "reaction_count",
                    "count",
                ),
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
        elif self.host in ("threads.com", "threads.net"):
            # Only descend from the requested shortcode. Other threads in the
            # payload are recommendations, even when the same author wrote them.
            posts = {}
            root = None
            for obj in records:
                info = obj.get("text_post_app_info")
                code = obj.get("code")
                author = _get(obj, "user", "username")
                if not (isinstance(info, dict) and code and author and obj.get("pk")):
                    continue
                key = str(obj.get("pk"))
                posts[key] = _post(
                    _get(obj, "caption", "text"),
                    author,
                    url=f"https://www.threads.com/@{author}/post/{code}",
                    identifier=key,
                    reply=info.get("reply_to_post_id"),
                    likes=obj.get("like_count"),
                    comments=info.get("direct_reply_count"),
                    date=obj.get("taken_at"),
                )
                if code == urlsplit(self.url).path.rstrip("/").split("/")[-1]:
                    root = key
            if root:
                for key, post in posts.items():
                    parent = str(_get(post, "parentItem", "@id"))
                    if key != root and parent in posts:
                        posts[parent].setdefault("comment", []).append(post)
                yield posts[root]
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
        "threads.net",
        "threads.com",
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


def _counter(action, value):
    if isinstance(value, str):
        value = value.strip().replace(",", "")
    if not re.fullmatch(r"-?\d{1,16}", str(value)):
        return None
    return {
        "@type": "InteractionCounter",
        "interactionType": f"https://schema.org/{action}",
        "userInteractionCount": int(value),
    }


def _many(x):
    return x if isinstance(x, list) else [x] if isinstance(x, dict) else []


def _thread(items, url, parent=None, depth=0):
    """Resolve flat IDs before writing nested JSON-LD, even for out-of-order replies."""
    if depth > 60:
        return []
    nodes = {}
    edges = {}
    for entry in items:
        if not isinstance(entry, dict):
            continue
        raw_id = entry.get("@id") or entry.get("url")
        target = entry.get("parentItem")
        if isinstance(target, dict):
            target = target.get("@id") or target.get("url")
        key = str(raw_id or f"item-{len(nodes)}")
        body = entry.get("articleBody") or entry.get("text")
        link = entry.get("url")
        link = urljoin(url, link) if isinstance(link, str) and link else None
        reference = link or (url.split("#")[0] + "#" + key if raw_id else url)
        comment = bool(parent or target or entry.get("@type") == "Comment")
        node: dict[str, Any] = {"@type": "Comment" if comment else "SocialMediaPosting"}
        if raw_id or not comment:
            node["@id"] = reference
        if link or not comment:
            node["url"] = link or url
        if isinstance(body, str) and body.strip():
            node["text" if comment else "articleBody"] = body.strip()
        author = entry.get("author")
        if isinstance(author, list):
            author = author[0] if author else None
        if isinstance(author, dict):
            author = author.get("name")
        if isinstance(author, str) and author.strip():
            node["author"] = {"@type": "Person", "name": author.strip()}
        date = entry.get("datePublished")
        if isinstance(date, (int, str)) and date:
            if str(date).isdigit() and len(str(date)) in (10, 13):
                date = datetime.fromtimestamp(int(str(date)[:10]), UTC).isoformat()
            node["datePublished"] = str(date)
        for k in ("headline", "image", "video", "sharedContent"):
            if entry.get(k):
                node[k] = entry[k]
        for k in ("commentCount", "upvoteCount", "downvoteCount"):
            if re.fullmatch(r"\d{1,15}", str(entry.get(k))):
                node[k] = int(entry[k])
        stats = {}
        for counter in _many(entry.get("interactionStatistic")):
            if not isinstance(counter, dict):
                continue
            action = counter.get("interactionType")
            if isinstance(action, dict):
                action = action.get("@type")
            if isinstance(action, str):
                stats[action.split("/")[-1]] = counter
        for field, action in (
            ("like_count", "LikeAction"),
            ("view_count", "ViewAction"),
            ("score", "VoteAction"),
        ):
            # VideoObject may already report this view count as WatchAction.
            if field == "view_count" and "WatchAction" in stats:
                continue
            if counter := _counter(action, entry.get(field)):
                stats[action] = counter
        if stats:
            node["interactionStatistic"] = list(stats.values())
        if replies := _thread(_many(entry.get("comment")), url, reference, depth + 1):
            node["comment"] = replies
        nodes[key] = node
        edges[key] = str(target) if target else ""
    roots = []
    for key, node in nodes.items():
        target = edges[key]
        # IDs can be circular in damaged or incomplete exports. Keep the
        # readable text while refusing an edge that would create a cycle.
        ancestor = target
        for _ in range(60):
            if ancestor not in nodes or ancestor == key:
                break
            ancestor = edges[ancestor]
        else:
            ancestor = key
        if target in nodes and ancestor != key and "@id" in nodes[target]:
            node["parentItem"] = {"@id": nodes[target]["@id"]}
            nodes[target].setdefault("comment", []).append(node)
        else:
            if parent:
                node["parentItem"] = {"@id": parent}
            roots.append(node)
    return roots


class _Markup(HTMLParser):
    """Read just the provider's visible post fields, without executing page code."""

    def __init__(self, fields):
        super().__init__()
        self.fields = {
            token: key for key, value in fields.items() for token in value.split()
        }
        self.stack = []
        self.main = {}
        self.comments = []
        self.current: dict[str, Any] = self.main
        self.field = None

    def handle_starttag(self, tag, attrs):
        if tag in (
            "br",
            "img",
            "meta",
            "hr",
            "input",
            "source",
            "wbr",
            "area",
            "base",
            "col",
            "embed",
            "link",
            "param",
            "track",
        ):
            if tag == "br":
                self.handle_data("\n")
            return
        attr = dict(attrs)
        self.stack.append((tag, self.current, self.field))
        if tag in ("script", "style", "template", "svg"):
            self.field = None
            return
        tokens = [
            tag,
            attr.get("id"),
            attr.get("data-e2e"),
            attr.get("data-testid"),
            attr.get("node-type"),
        ] + (attr.get("class") or "").split()
        field = next((self.fields[t] for t in tokens if t in self.fields), None)
        element_id = attr.get("id") or ""
        if self.reddit_embed:
            if tag == "embed-event-handler":
                self.main["post_id"] = element_id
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
            if element_id == self.main.get("post_id", "") + "-post-rtjson-content":
                field = "body"
        if self.rednote:
            # Rednote repeats the author in its mobile header and puts replies
            # in a sibling container inside the same parent-comment block.
            if field == "author" and self.main.get("author"):
                field = None
            if "parent-comment" in tokens:
                self.rednote_parent = None
            if field == "comment":
                if "comment-item-sub" in tokens:
                    attr["data-parent-id"] = (
                        attr.get("data-parent-id") or self.rednote_parent
                    )
                else:
                    self.rednote_parent = element_id
        if self.discord:
            # Public Discord exports and the chat client both preserve message
            # IDs. Only connect replies when an explicit message link exists.
            if match := re.fullmatch(
                r"(?:chat-messages-\d+|message)-(\d+)",
                element_id,
            ):
                field = "comment"
                attr["data-comment-id"] = match[1]
            elif self.current is not self.main:
                if element_id.startswith("message-content-") or "break-words" in tokens:
                    field = "text"
                elif element_id.startswith("message-username-") or (
                    attr.get("href") or ""
                ).startswith("/u/"):
                    field = "user"
                elif target := re.search(
                    r"/channels/\d+/\d+/(\d+)$",
                    attr.get("href") or "",
                ):
                    if self.field != "text":
                        self.current["parent"] = target[1]
        if self.youtube:
            # A YouTube reply is rendered in its parent's thread but outside
            # the opening comment element. The permalink carries the comment ID.
            if tag == "ytd-comment-thread-renderer":
                self.youtube_parent = None
            if tag == "a" and self.current is not self.main:
                if match := re.search(r"[?&]lc=([\w.-]+)", attr.get("href") or ""):
                    key = match[1]
                    self.current["id"] = key
                    if self.youtube_parent and key != self.youtube_parent:
                        self.current["parent"] = self.youtube_parent
                    self.youtube_parent = self.youtube_parent or key
        if field == "comment":
            self.current = {
                "id": attr.get("data-comment-id") or attr.get("id"),
                "parent": attr.get("data-parent-id"),
            }
            self.comments.append(self.current)
            self.field = None
        elif field and (field in ("user", "text", "likes", "votes")) == (
            self.current is not self.main
        ):
            self.field = field
        if self.field and tag in ("p", "div"):
            self.handle_data("\n")

    def handle_endtag(self, tag):
        if self.stack and self.stack[-1][0] == tag:
            _, self.current, self.field = self.stack.pop()

    def handle_data(self, data):
        if self.field:
            self.current.setdefault(self.field, []).append(data)

    def extract(self, data, url):
        self.reddit_embed = urlsplit(url).hostname == "embed.reddit.com"
        self.rednote = "detail-desc" in self.fields
        self.rednote_parent = None
        self.youtube = "ytd-comment-view-model" in self.fields
        self.youtube_parent = None
        self.discord = (urlsplit(url).hostname or "").removeprefix("www.") in (
            "answeroverflow.com",
            "discord.com",
            "discordapp.com",
        )
        self.feed(data)

        def text(obj, key):
            return "".join(obj.get(key, [])).strip()

        main = _post(text(self.main, "body"), text(self.main, "author"), url=url)
        main["headline"] = text(self.main, "headline")
        if self.reddit_embed:
            # Embedded posts have no shreddit-post wrapper. Require Reddit's
            # own matching post ID so error and recommendation pages cannot match.
            post_id = self.main.get("post_id", "")
            if not post_id.startswith("t3_") or f"/comments/{post_id[3:]}/" not in url:
                return {}
            main.update(
                datePublished=self.main.get("date"),
                score=self.main.get("score"),
            )
        if reactions := text(self.main, "reactions"):
            main["like_count"] = reactions
        comments = []
        for row in self.comments:
            if body := text(row, "text"):
                reply = _post(
                    body,
                    text(row, "user"),
                    reply=row.get("parent") or url,
                    identifier=row.get("id"),
                )
                reply.update(like_count=text(row, "likes"), score=text(row, "votes"))
                comments.append(reply)
        if comments:
            main["comment"] = comments
        if self.discord and "/channels/" in url:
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


def _video(html, url):
    # Read only the JSON literal. Do not execute the adjacent player script
    # or include its playback URLs and user-specific state in the archive.
    for match in re.finditer(
        r"(?:var |window\.)?(?:ytInitialPlayerResponse|__INITIAL_STATE__)\s*=\s*(?=\{)",
        html,
    ):
        try:
            state = json.JSONDecoder().raw_decode(html, match.end())[0]
        except ValueError:
            continue
        video = state.get("videoDetails") or state.get("videoData")
        if not isinstance(video, dict) or not video.get("title"):
            continue
        identifier = video.get("videoId") or video.get("bvid")
        if identifier and str(identifier) not in url:
            continue
        info = _get(state, "microformat", "playerMicroformatRenderer")
        if not isinstance(info, dict):
            info = {}
        item = _post(
            video.get("shortDescription") or video.get("desc"),
            video.get("author") or _get(video, "owner", "name"),
            url=url,
            date=info.get("publishDate") or video.get("pubdate"),
        )
        item.update(
            headline=video["title"],
            like_count=info.get("likeCount", _get(video, "stat", "like")),
            view_count=video.get("viewCount", _get(video, "stat", "view")),
        )
        return item
    return {}


def _read(path):
    try:
        if path.stat().st_size <= 8 * 1024 * 1024:
            return json.loads(path.read_bytes())
    except (OSError, ValueError, RecursionError):
        pass
    return None


def _extract(name, root, url, fields):
    path = root / "dom/output.html"
    data = b""
    if path.is_file() and path.stat().st_size <= 8 * 1024 * 1024:
        data = path.read_bytes()
    items = saved_posts(data, url) if data else []
    if items and (len(items) > 1 or items[0].get("comment")):
        return items
    seo = _read(root / "seo/seo.json")
    if not isinstance(seo, dict) or seo.get("url") != url:
        seo = {}
    graph = _many(_read(root / "seo/jsonld.json")) if seo else []
    entries = [
        item
        for obj in graph
        if isinstance(obj, dict)
        for item in [obj, *_many(obj.get("@graph"))]
        if isinstance(item, dict)
    ]
    html = data.decode("utf-8", errors="replace")
    post = _Markup(fields).extract(html, url) if fields and html else {}
    if name == "vk" and post.get("articleBody", "").startswith(
        "Post only available from",
    ):
        return []
    if items:
        post.update({k: v for k, v in items[0].items() if v not in ("", None, [])})
    if name == "max" and (author := _get(post, "author", "name")):
        post["author"]["name"] = author.splitlines()[0].strip()
    if name in ("youtube", "bilibili"):
        post.update(_video(html, url))
    for entry in entries:
        if entry.get("@type") in (
            "SocialMediaPosting",
            "DiscussionForumPosting",
            "NewsArticle",
            "ImageObject",
            "VideoObject",
        ):
            if items or entry.get("@type") == "VideoObject" and post.get("articleBody"):
                if entry.get("interactionStatistic"):
                    post.setdefault(
                        "interactionStatistic",
                        entry["interactionStatistic"],
                    )
                if entry.get("comment") and not post.get("comment"):
                    post["comment"] = entry["comment"]
                continue
            if not entry.get("author") and not entry.get("comment"):
                continue
            for key in (
                "author",
                "headline",
                "commentCount",
                "comment",
                "datePublished",
                "interactionStatistic",
                "image",
            ):
                if entry.get(key) or entry.get(key) == 0:
                    post[key] = entry[key]
            post["articleBody"] = (
                entry.get("articleBody")
                or entry.get("text")
                or post.get("articleBody")
                or entry.get("name")
                or entry.get("description")
            )
            post["datePublished"] = post.get("datePublished") or entry.get("uploadDate")

    def meta(key):
        val = seo.get(key)
        return (
            val[0]
            if isinstance(val, list) and val
            else val
            if isinstance(val, str)
            else ""
        )

    title = meta("og:title")
    description = meta("og:description")
    if (
        name == "bilibili"
        and "视频播放量" in description
        and "undefined" not in description
    ):
        for label, field in (("视频播放量", "view_count"), ("点赞数", "like_count")):
            if match := re.search(label + r"\s*(\d+)", description):
                post[field] = match[1]
        post.setdefault("author", meta("author"))
        post["articleBody"] = post.get("articleBody") or description.split(
            "视频播放量",
        )[0].strip(" ,")
    # Only accept previews with post-specific evidence. A site-wide slogan,
    # profile or sign-in screen does not identify a discussion.
    if (
        not post.get("articleBody")
        and title
        and description
        and (
            meta("og:type") in ("article", "video.other", "video")
            or name == "max"
            and post.get("author")
        )
    ):
        post["articleBody"] = description
    if post.get("comment") and not post.get("articleBody") and not post.get("headline"):
        post["headline"] = meta("title")
    if not (
        post.get("articleBody")
        or post.get("comment")
        or (post.get("headline") and post.get("author"))
    ):
        return []
    if not post.get("author"):
        post["author"] = meta("author")
    if not post.get("headline") and title and title != post.get("author"):
        post["headline"] = title
    if not post.get("datePublished"):
        post["datePublished"] = meta("article:published_time")
    post["url"] = url
    return [post]


def capture(script, pattern, **fields):
    """Capture only the settled permalink served by this provider."""
    from abx_plugins.plugins.base.utils import (
        emit_archive_result_record,
        load_config,
        read_source_navigation,
        write_text_atomic,
    )

    parser = argparse.ArgumentParser()
    parser.add_argument("--url", required=True)
    args, _ = parser.parse_known_args()
    plugin = Path(script).parent
    name = plugin.name
    config = plugin / "config.json"
    gate = json.loads(config.read_text())["input_url_patterns"][Path(script).stem]
    flag = f"{name.upper()}_ENABLED"
    options = load_config(config, hydrate_binaries=False, hydrate_user_agent=False)
    if not getattr(options, flag):
        return emit_archive_result_record("skipped", flag + "=False")
    root = Path(options.SNAP_DIR or ".")
    navigation = read_source_navigation(args.url, root)
    url = navigation.get("finalUrl") or args.url
    parsed = urlsplit(url)
    host = parsed.hostname or ""
    if parsed.scheme != gate["scheme"] or not any(
        host == d or host.endswith("." + d) for d in gate["domain"]
    ):
        return emit_archive_result_record("skipped", gate["noresults"])
    # The configured domain can match even when the page isn't a post.
    if not re.match(pattern, parsed.path + "?" + parsed.query):
        return emit_archive_result_record("noresults", gate["noresults"])
    items = []
    if name == "reddit" and host == "embed.reddit.com":
        # The browser and wget archive independently. Only inspect this
        # permalink's own files, never a linked page or a directory scan.
        paths = [root / "dom/output.html"]
        if re.fullmatch(r"/r/[\w-]+/comments/[a-z0-9]+/[\w-]+/", parsed.path):
            paths.append(root / "wget" / host / parsed.path.strip("/") / "index.html")
        for path in paths:
            try:
                if not path.is_file() or path.stat().st_size > 8 * 1024 * 1024:
                    continue
                post = _Markup({"headline": "h1"}).extract(
                    path.read_text(errors="replace"),
                    url,
                )
            except (OSError, ValueError, RecursionError):
                continue
            if post.get("headline") and post.get("author"):
                items = _thread([post], url)
                break
    elif not navigation.get("error") and (navigation.get("status") or 200) < 400:
        try:
            items = _thread(_extract(name, root, url, fields), url)
        except (OSError, ValueError, RecursionError):
            items = []
    if not items:
        return emit_archive_result_record("noresults", f"No saved {name} content")
    result = (
        items[0]
        if len(items) == 1
        else {"@type": "ItemList", "url": url, "itemListElement": items}
    )
    output = root / name / f"{name}.json"
    output.parent.mkdir(exist_ok=True)
    write_text_atomic(
        output,
        json.dumps(
            {"@context": "https://schema.org", **result},
            ensure_ascii=False,
            indent=2,
        ),
    )
    emit_archive_result_record("succeeded", f"{name}/{output.name}")

"""Schema.org post extraction from optional saved DOM, Open Graph and page data."""

import argparse
import json
from datetime import UTC, datetime
from pathlib import Path
import re
from html.parser import HTMLParser
from typing import Any
from urllib.parse import urldefrag, urljoin, urlsplit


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


class _Discussion(HTMLParser):
    """Read inert saved HTML. Never send scripts or entire page state to a card."""

    def __init__(self, url):
        super().__init__()
        self.url = url
        self.posts = []
        self.scripts = []
        self.script = False
        self.current = None
        self.text_tag = None

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "script":
            self.script = attrs.get("type") == "application/json"

    def handle_endtag(self, tag):
        if tag == "script":
            self.script = False
        if tag == self.text_tag:
            self.text_tag = None
        if tag in self.tags:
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

    tags = ()

    def items(self, records):
        if records:
            yield from records(_objects(self.scripts), self.url)
        for item in self.posts:
            if item["articleBody"] or item.get("headline"):
                yield item


def saved_posts(html, url, discussion, records):
    parser = discussion(url)
    parser.feed(html)
    parser.close()
    # Hydration scripts often repeat an entity in both the feed and detail state.
    return list(
        {
            (item.get("url"), item.get("@id"), item.get("articleBody")): item
            for item in parser.items(records)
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
            # A partial thread may contain only the selected reply.
            if target and target not in nodes and not parent:
                node["parentItem"] = {"@id": target}
            elif parent:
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
        field = self.match(tag, attr, tokens, field)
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

    def match(self, tag, attr, tokens, field):
        return field

    def extract(self, data, url):
        self.feed(data)

        def text(obj, key):
            return "".join(obj.get(key, [])).strip()

        main = _post(text(self.main, "body"), text(self.main, "author"), url=url)
        main["headline"] = text(self.main, "headline")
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
        return main


def _states(html, variable):
    # Read only the JSON literal. Do not execute the adjacent player script
    # or include its playback URLs and user-specific state in the archive.
    for match in re.finditer(
        r"(?:var |window\.)?" + re.escape(variable) + r"\s*=\s*(?=\{)",
        html,
    ):
        try:
            state = json.JSONDecoder().raw_decode(html, match.end())[0]
        except ValueError:
            continue
        if isinstance(state, dict):
            yield state


def _read(path):
    try:
        if not path.is_symlink() and path.stat().st_size <= 8 * 1024 * 1024:
            return json.loads(path.read_bytes())
    except (OSError, ValueError, RecursionError):
        pass
    return None


def _extract(
    root,
    url,
    *,
    navigation,
    discussion=None,
    records=None,
    markup=_Markup,
    supplement=None,
    **fields,
):
    if navigation.get("error") or (navigation.get("status") or 200) >= 400:
        return []
    path = root / "dom/output.html"
    data = b""
    if path.is_file() and path.stat().st_size <= 8 * 1024 * 1024:
        data = path.read_bytes()
    html = data.decode("utf-8", errors="replace")
    items = (
        saved_posts(html, url, discussion or _Discussion, records)
        if html and (discussion or records)
        else []
    )
    if items and (len(items) > 1 or items[0].get("comment")):
        return items
    seo = _read(root / "seo/Article.jsonld") or _read(root / "seo/WebPage.jsonld")
    if not isinstance(seo, dict) or seo.get("url") != url:
        seo = {}
    graph = _many(_read(root / "jsonld/graph.jsonld"))
    entries = [
        item
        for obj in graph
        if isinstance(obj, dict)
        for item in [obj, *_many(obj.get("@graph"))]
        if isinstance(item, dict)
    ]
    post = markup(fields).extract(html, url) if fields and html else {}
    if items:
        post.update({k: v for k, v in items[0].items() if v not in ("", None, [])})
    # Prefer the permalink to unrelated recommendations of the same type.
    matched, unkeyed = [], []
    for entry in entries:
        if entry.get("@type") not in (
            "SocialMediaPosting",
            "DiscussionForumPosting",
            "NewsArticle",
            "ImageObject",
            "VideoObject",
        ):
            continue
        main = entry.get("mainEntityOfPage")
        if isinstance(main, dict):
            main = main.get("@id") or main.get("url")
        target = entry.get("url") or main or entry.get("@id")
        if not target:
            unkeyed.append(entry)
        elif isinstance(target, str):
            try:
                if urldefrag(urljoin(url, target)).url in (
                    urldefrag(url).url,
                    seo.get("@id"),
                ):
                    matched.append(entry)
            except ValueError:
                continue
    for entry in matched or unkeyed:
        if items or entry.get("@type") == "VideoObject" and post.get("articleBody"):
            if entry.get("interactionStatistic"):
                post.setdefault(
                    "interactionStatistic",
                    entry["interactionStatistic"],
                )
            if entry.get("comment") and not post.get("comment"):
                post["comment"] = entry["comment"]
            continue
        if (
            not entry.get("author")
            and not entry.get("creator")
            and not entry.get("comment")
        ):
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
        if entry.get("creator") and not post.get("author"):
            post["author"] = entry["creator"]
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
        if key == "author" and isinstance(val, dict):
            val = val.get("name")
        if isinstance(val, list) and val:
            val = val[0]
        return val if isinstance(val, str) else ""

    if supplement:
        supplement(post, meta)
    title = meta("name")
    description = meta("description")
    # Only accept previews with post-specific evidence. A site-wide slogan,
    # profile or sign-in screen does not identify a discussion.
    if (
        not post.get("articleBody")
        and title
        and description
        and meta("@type") in ("Article", "VideoObject")
    ):
        post["articleBody"] = description
    if post.get("comment") and not post.get("articleBody") and not post.get("headline"):
        post["headline"] = meta("name")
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
        post["datePublished"] = meta("datePublished")
    post["url"] = url
    return [post]


def capture(script, pattern, *, extract=_extract, **fields):
    """Capture only the settled permalink served by this provider."""
    from abx_plugins.plugins.base.utils import (
        emit_archive_result_record,
        load_config,
        matches_url,
        read_source_navigation,
        write_text_atomic,
    )

    parser = argparse.ArgumentParser()
    parser.add_argument("--url", required=True)
    args, _ = parser.parse_known_args()
    plugin = Path(script).parent
    name = plugin.name
    config = plugin / "config.json"
    manifest = json.loads(config.read_text())
    urls = manifest["urls"]
    filename = manifest["default_output_path"]
    flag = f"{name.upper()}_ENABLED"
    options = load_config(config, hydrate_binaries=False, hydrate_user_agent=False)
    if not getattr(options, flag):
        return emit_archive_result_record("skipped", flag + "=False")
    root = Path(options.SNAP_DIR or ".")
    navigation = read_source_navigation(args.url, root)
    url = navigation.get("finalUrl") or args.url
    parsed = urlsplit(url)
    if not matches_url(parsed, urls):
        return emit_archive_result_record("skipped", f"No matching {name} URL")
    # The configured domain can match even when the page isn't a post.
    if not re.match(pattern, parsed.path + "?" + parsed.query):
        return emit_archive_result_record("noresults", f"No matching {name} URL")
    try:
        items = _thread(extract(root, url, navigation=navigation, **fields), url)
    except (OSError, ValueError, RecursionError):
        items = []
    if not items:
        return emit_archive_result_record("noresults", f"No saved {name} content")
    # The viewer selects posts by type before opening the file, regardless of count.
    result = items[0] if len(items) == 1 else {"url": url, "@graph": items}
    output = root / name / filename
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

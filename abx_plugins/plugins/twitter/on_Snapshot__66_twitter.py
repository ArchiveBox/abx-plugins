#!/usr/bin/env -S abxpkg run --script python3
# /// script
# requires-python = ">=3.12"
# ///
"""Read saved X (Twitter) posts, reply chains and engagement."""

from html import unescape
import json
import re
import shutil
from tempfile import TemporaryDirectory
from pathlib import Path
from urllib.parse import urlsplit, urljoin
from abx_plugins.plugins.base.filesystem import resolve_contained_file
from abx_plugins.plugins.jsonld.social import (
    capture,
    _Discussion,
    _extract,
    _get,
    _many,
    _thread,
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
    # X can show a reply made entirely of a quote, with no tweetText in
    # the DOM. Only TweetDetail distinguishes it from the quoted post.
    tweets = {}
    images = {}
    try:
        with (
            resolve_contained_file(root, "responses/index.jsonl") as (index, _),
            index.open("rb") as lines,
        ):
            for line in lines:
                if b"/TweetDetail" not in line and b"pbs.twimg.com/" not in line:
                    continue
                try:
                    record = json.loads(line)
                    if not isinstance(record, dict) or record.get("status") != 200:
                        continue
                    path = Path(str(record.get("path")))
                    if path.parent != Path("all"):
                        continue
                    src = str(record.get("url"))
                    if src.startswith("https://pbs.twimg.com/"):
                        images[Path(urlsplit(src).path).with_suffix("")] = path
                        continue
                    if not re.match(
                        r"^https://api\.x\.com/graphql/[^/]+/TweetDetail(?:\?|$)",
                        src,
                    ):
                        continue
                    with resolve_contained_file(root, Path("responses") / path) as (
                        source,
                        info,
                    ):
                        if info.st_size > 8 * 1024 * 1024:
                            continue
                        data = json.loads(source.read_bytes())
                    for item in _objects(data):
                        # Only timeline entries belong in the conversation.
                        # quoted_tweet_results may repeat the same IDs inside them.
                        result = _get(item, "tweet_results", "result")
                        rest_id = _get(result, "rest_id")
                        if (
                            isinstance(rest_id, str)
                            and rest_id.isdigit()
                            and _get(result, "details", "full_text")
                        ):
                            tweets[rest_id] = result
                except (OSError, ValueError, RecursionError):
                    continue
    except (OSError, ValueError):
        pass

    def image(media):
        # Match the original and resized pbs.twimg.com URLs by the full
        # path without the extension. Publish only this post's saved images.
        src = media.get("media_url_https")
        if not isinstance(src, str) or not src.startswith("https://pbs.twimg.com/"):
            return None
        path = images.get(Path(urlsplit(src).path).with_suffix(""))
        if not path or path.suffix not in (".jpg", ".jpeg", ".png", ".webp", ".gif"):
            return None
        try:
            with resolve_contained_file(root, Path("responses") / path) as (
                source,
                info,
            ):
                if not 0 < info.st_size <= 32 * 1024 * 1024:
                    return None
                name = f"image-{Path(urlsplit(src).path).stem}{path.suffix}"
                if not re.fullmatch(r"image-[\w-]+\.(?:jpe?g|png|webp|gif)", name):
                    return None
                (root / "twitter").mkdir(exist_ok=True)
                with TemporaryDirectory(dir=root / "twitter") as directory:
                    target = Path(directory) / name
                    shutil.copyfile(source, target)
                    target.replace(root / "twitter" / name)
        except (ValueError, OSError):
            return None
        return {
            "@type": "ImageObject",
            "contentUrl": name,
            "url": src,
            "caption": media.get("ext_alt_text", ""),
        }

    def tweet(item, depth=0):
        rest_id = _get(item, "rest_id")
        screen_name = _get(
            item,
            "core",
            "user_results",
            "result",
            "core",
            "screen_name",
        )
        if (
            not isinstance(rest_id, str)
            or not rest_id.isdigit()
            or not isinstance(screen_name, str)
            or not re.fullmatch(r"\w+", screen_name)
        ):
            return None
        details = item.get("details") or {}
        if not isinstance(details, dict):
            return None
        link = f"https://x.com/{screen_name}/status/{rest_id}"
        note = _get(item, "note_tweet", "note_tweet_results", "result")
        text = _get(note, "text") or details.get("full_text")
        if not isinstance(text, str):
            return None
        # display_text_range excludes mentions inserted by X and the
        # trailing t.co URL for attached media. Notes carry their full text.
        span = details.get("display_text_range")
        if (
            not note
            and isinstance(span, list)
            and len(span) == 2
            and all(isinstance(i, int) for i in span)
        ):
            text = text[span[0] : span[1]] if span[1] <= len(text) else text[span[0] :]
        result = _post(
            text,
            "@" + screen_name,
            url=link,
            identifier=rest_id,
            comments=_get(item, "counts", "reply_count"),
        )
        result["like_count"] = _get(item, "counts", "favorite_count")
        result["view_count"] = _get(item, "views", "count")
        stamp = details.get("created_at_ms")
        if isinstance(stamp, int) and 0 < stamp < 10**13:
            result["datePublished"] = stamp
        if not depth:
            reply_to_results = item.get("reply_to_results")
            if (
                isinstance(reply_to_results, dict)
                and isinstance(reply_to_results.get("rest_id"), str)
                and reply_to_results["rest_id"].isdigit()
                and reply_to_results["rest_id"] != rest_id
            ):
                result["parentItem"] = {"@id": reply_to_results["rest_id"]}
        shared = []
        # In a nested quote the first result can be a partial reference.
        # Prefer the complete nested_quoted_tweet_results when X includes it.
        quote = _get(item, "nested_quoted_tweet_results", "result") or _get(
            item,
            "quoted_tweet_results",
            "result",
        )
        if depth < 6 and quote and (quoted := tweet(quote, depth + 1)):
            shared.extend(_thread([quoted], quoted["url"]))
        card = _get(item, "card", "legacy")
        values = {
            v["key"]: _get(v, "value", "string_value")
            for v in _many(_get(card, "binding_values"))
            if isinstance(v, dict) and isinstance(v.get("key"), str)
        }
        if re.match(r"poll[2-4]choice", str(_get(card, "name"))):
            answers = []
            for n in range(1, 5):
                label = values.get(f"choice{n}_label")
                if not isinstance(label, str) or not label:
                    continue
                answer: dict[str, str | int] = {
                    "@type": "Answer",
                    "text": unescape(label),
                }
                count = values.get(f"choice{n}_count")
                if isinstance(count, str) and re.fullmatch(r"[0-9]{1,15}", count):
                    answer["upvoteCount"] = int(count)
                answers.append(answer)
            if answers:
                shared.append({"@type": "Question", "suggestedAnswer": answers})
        for entity in _many(
            _get(note, "entity_set", "urls") or item.get("url_entities"),
        ):
            expanded_url = _get(entity, "expanded_url")
            if not isinstance(expanded_url, str) or not expanded_url.startswith(
                ("https://", "http://"),
            ):
                continue
            token = _get(entity, "url")
            if isinstance(token, str) and token:
                text = text.replace(token, "" if text.endswith(token) else expanded_url)
            if any(part.get("url") == expanded_url for part in shared):
                continue
            shared.append(
                {
                    "@type": "WebPage",
                    "url": expanded_url,
                    "headline": values.get("title") or expanded_url,
                },
            )
        result["articleBody"] = unescape(text.strip())
        if shared:
            result["sharedContent"] = shared[0] if len(shared) == 1 else shared
        for media in _many(item.get("media_entities2")):
            if not isinstance(media, dict):
                continue
            photo = image(media)
            if media.get("type") in ("video", "animated_gif"):
                video = {
                    "@type": "VideoObject",
                    "url": media.get("expanded_url") or link,
                }
                if photo:
                    video["thumbnailUrl"] = photo["contentUrl"]
                result.setdefault("video", []).append(video)
            elif photo:
                result.setdefault("image", []).append(photo)
        return result

    focus = urlsplit(url).path.split("/status/")[-1].split("/")[0]
    if focus in tweets:
        posts = [post for item in tweets.values() if (post := tweet(item))]
        if any(post["@id"] == focus for post in posts):
            return posts
    return _extract(root, url, discussion=Twitter, **kwargs)


capture(
    __file__,
    r"/(?:i/web|[^/]+)/status/\d+",
    extract=extract,
)

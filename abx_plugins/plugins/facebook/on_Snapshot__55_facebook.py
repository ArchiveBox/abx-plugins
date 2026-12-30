#!/usr/bin/env -S abxpkg run --script python3
# /// script
# requires-python = ">=3.12"
# ///
"""Read saved Facebook group posts, permalinks and reactions."""

import re
from abx_plugins.plugins.jsonld.social import capture, _post, _get


def posts(records, url):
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


capture(
    __file__,
    r"/(?:groups/[^/]+(?:/(?:posts|permalink)/\d+)?/?|(?:[^/]+/)?(?:posts|videos|reel)/[^/]+/?|(?:permalink|story)\.php\?[^#]*story_fbid=\d+)",
    records=posts,
)

#!/usr/bin/env -S abxpkg run --script python3
# /// script
# requires-python = ">=3.12"
# ///
"""Read saved Bilibili videos, articles and reply votes."""

import re
from abx_plugins.plugins.jsonld.social import capture, _Markup, _states, _post, _get


class Bilibili(_Markup):
    def extract(self, data, url):
        post = super().extract(data, url)
        for state in _states(data, "__INITIAL_STATE__"):
            video = state.get("videoData")
            if (
                not isinstance(video, dict)
                or not video.get("title")
                or video.get("bvid")
                and str(video["bvid"]) not in url
            ):
                continue
            post.update(
                _post(
                    video.get("desc"),
                    _get(video, "owner", "name"),
                    url=url,
                    date=video.get("pubdate"),
                ),
            )
            post.update(
                headline=video["title"],
                like_count=_get(video, "stat", "like"),
                view_count=_get(video, "stat", "view"),
            )
            break
        return post


def supplement(post, meta):
    description = meta("og:description")
    if "视频播放量" in description and "undefined" not in description:
        for label, field in (("视频播放量", "view_count"), ("点赞数", "like_count")):
            if match := re.search(label + r"\s*(\d+)", description):
                post[field] = match[1]
        post.setdefault("author", meta("author"))
        post["articleBody"] = post.get("articleBody") or description.split(
            "视频播放量",
        )[0].strip(" ,")


capture(
    __file__,
    r"/(?:en/)?(?:video/(?:BV[\w]+|av\d+)|opus/\d+|read/cv\d+)",
    markup=Bilibili,
    supplement=supplement,
    body="basic-desc-info",
    author="up-name",
    comment="reply-item sub-reply-item",
    text="reply-content",
    user="user-name sub-user-name",
    likes="reply-like",
)

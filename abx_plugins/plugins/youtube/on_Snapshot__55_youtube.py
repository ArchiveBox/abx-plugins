#!/usr/bin/env -S abxpkg run --script python3
# /// script
# requires-python = ">=3.12"
# ///
"""Read saved YouTube videos, Shorts and comment threads."""

import re
from abx_plugins.plugins.jsonld.social import capture, _Markup, _states, _post, _get


class YouTube(_Markup):
    youtube_parent = None

    def match(self, tag, attr, tokens, field):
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
        return field

    def extract(self, data, url):
        post = super().extract(data, url)
        for state in _states(data, "ytInitialPlayerResponse"):
            video = state.get("videoDetails")
            if (
                not isinstance(video, dict)
                or not video.get("title")
                or video.get("videoId")
                and str(video["videoId"]) not in url
            ):
                continue
            info = _get(state, "microformat", "playerMicroformatRenderer")
            post.update(
                _post(
                    video.get("shortDescription"),
                    video.get("author"),
                    url=url,
                    date=_get(info, "publishDate"),
                ),
            )
            post.update(
                headline=video["title"],
                like_count=_get(info, "likeCount"),
                view_count=video.get("viewCount"),
            )
            break
        return post


capture(
    __file__,
    r"/(?:watch\?(?:[^#]*&)?v=[\w-]{11}|(?:shorts/|live/|embed/)?[\w-]{11})",
    markup=YouTube,
    comment="ytd-comment-view-model ytd-comment-renderer",
    text="content-text",
    user="author-text",
    likes="vote-count-middle",
)

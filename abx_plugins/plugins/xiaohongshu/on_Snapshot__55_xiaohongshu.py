#!/usr/bin/env -S abxpkg run --script python3
# /// script
# requires-python = ">=3.12"
# ///
"""Read saved Xiaohongshu notes, photos and comment threads."""

from abx_plugins.plugins.jsonld.social import capture, _Markup


class Rednote(_Markup):
    rednote_parent = None

    def match(self, tag, attr, tokens, field):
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
                self.rednote_parent = attr.get("id") or ""
        return field


capture(
    __file__,
    r"/(?:explore|discovery/item)/[a-f0-9]{24}",
    markup=Rednote,
    body="detail-desc",
    headline="detail-title",
    author="username",
    comment="comment-item",
    text="note-text",
    user="author",
    likes="like-wrapper",
)

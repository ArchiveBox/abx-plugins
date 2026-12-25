#!/usr/bin/env -S abxpkg run --script --deps-from=./config.json:required_binaries python3
# /// script
# requires-python = ">=3.12"
# ///
"""Capture public issues, work items and merge request discussions."""

import re
from urllib.parse import quote, unquote

from abx_plugins.plugins.base.public_api import capture
from abx_plugins.plugins.base.social import _post


def extract(url, api):
    match = re.fullmatch(
        r"/([\w.-]+(?:/[\w.-]+)+?)/(?:-/)?(issues|work_items|merge_requests)/(\d+)(?:/diffs)?/?",
        unquote(url.path),
    )
    if not match:
        return None
    project, kind, iid = match.groups()
    if kind == "work_items":
        kind = "issues"
    site = "https://" + url.hostname
    issue = api.fetch(f"{site}/api/v4/projects/{quote(project, safe='')}/{kind}/{iid}")
    api.save("issue.json", issue)

    def message(data, parent=None):
        user = data.get("author") or {}
        item = _post(
            data.get("note") or data.get("description"),
            user.get("username"),
            date=data["created_at"],
            url=data.get("noteable_note_url") or data.get("web_url"),
            reply=parent,
        )
        if user.get("username"):
            item["author"]["url"] = user.get("web_url") or site + "/" + user["username"]
        return item

    result = message(issue)
    result.update(
        {
            "@type": "DiscussionForumPosting",
            "headline": issue["title"],
            "isPartOf": project,
            "creativeWorkStatus": issue["state"],
            "upvoteCount": issue["upvotes"],
            "downvoteCount": issue["downvotes"],
            "commentCount": issue["user_notes_count"],
            "comment": [],
        },
    )
    # GitLab renders this public feed even when its REST notes endpoint
    # requires a token. Individual notes may be bundled into a single group.
    endpoint = f"{site}/{project}/-/{kind}/{iid}/discussions.json"
    groups = []
    cursor = ""
    for _ in range(5):
        headers = {}
        page = endpoint + ("?cursor=" + quote(cursor, safe="") if cursor else "")
        batch = api.fetch(page, optional=True, response_headers=headers)
        if not isinstance(batch, list) or not batch:
            break
        groups.extend(batch)
        next_page = headers.get("x-next-page-cursor")
        if not next_page or next_page == cursor:
            break
        cursor = next_page
    if groups:
        api.save("discussions.json", groups)
        for group in groups:
            parent = result
            for note in group["notes"]:
                if note.get("system") or not note.get("note"):
                    continue
                item = message(note, parent["url"])
                parent.setdefault("comment", []).append(item)
                if parent is result and not group["individual_note"]:
                    parent = item
    return result


if __name__ == "__main__":
    capture(__file__, extract)

#!/usr/bin/env -S abxpkg run --script --deps-from=./config.json:required_binaries python3
# /// script
# requires-python = ">=3.12"
# ///
"""Save public Gitea and Forgejo issue and pull request conversations."""

import re
from abx_plugins.plugins.base.public_api import capture
from abx_plugins.plugins.base.social import _post


def extract(url, api):
    match = re.fullmatch(
        r"/([\w.-]+/[\w.-]+)/(issues|pulls)/(\d+)(?:/files)?/?",
        url.path,
    )
    if not match:
        return None
    repo, kind, number = match.groups()
    base = f"https://{url.hostname}/api/v1/repos/{repo}"
    path = f"{base}/issues/{number}"
    issue = api.fetch(path)
    api.save("issue.json", issue)

    def message(data, parent=None):
        user = data.get("user") or {}
        item = _post(
            data.get("body"),
            data.get("original_author") or user.get("login"),
            date=data.get("created_at") or data.get("submitted_at"),
            url=data.get("html_url"),
            reply=parent,
        )
        if (
            "author" in item
            and user.get("html_url")
            and not data.get("original_author")
        ):
            item["author"]["url"] = user["html_url"]
        return item

    result = message(issue)
    result.update(
        {
            "@type": "DiscussionForumPosting",
            "headline": issue["title"],
            "isPartOf": repo,
            "creativeWorkStatus": issue["state"],
            "commentCount": issue["comments"],
            "comment": [],
        },
    )
    # The server can cap the page size below the requested limit.
    rows = {}
    for page in range(1, 6):
        if len(rows) >= issue["comments"]:
            break
        batch = api.fetch(f"{path}/comments?limit=100&page={page}", optional=True)
        if not isinstance(batch, list) or not batch:
            break
        for comment in batch:
            rows[comment["id"]] = message(comment, result["url"])
    result["comment"].extend(rows.values())
    if kind == "pulls" or issue.get("pull_request"):
        reviews = f"{base}/pulls/{number}/reviews"
        for review in api.fetch(reviews, optional=True) or []:
            if not review.get("body") and not review.get("comments_count"):
                continue
            summary = message(review, result["url"])
            summary["articleBody"] = summary["articleBody"] or review["state"]
            result["comment"].append(summary)
            if review.get("comments_count"):
                inline = api.fetch(f"{reviews}/{review['id']}/comments", optional=True)
                summary["comment"] = [message(c, summary["url"]) for c in inline or []]
        result["comment"].sort(key=lambda c: c.get("datePublished", ""))
    return result


if __name__ == "__main__":
    capture(__file__, extract)

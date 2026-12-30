#!/usr/bin/env -S abxpkg run --script python3
# /// script
# requires-python = ">=3.12"
# ///
"""Capture public GitHub conversations separately from repository files."""

import re
from html.parser import HTMLParser
from urllib.parse import quote, unquote

from abx_plugins.plugins.base.public_api import capture
from abx_plugins.plugins.jsonld.social import _counter, _post


def reaction(emoji, count):
    if counter := _counter("ReactAction", count):
        return {**counter, "name": emoji}


class Discussion(HTMLParser):
    """Public Discussions render a comment table with a second level of replies."""

    def __init__(self, url):
        super().__init__()
        self.url = url
        self.root = {}
        self.parent = None
        self.current = {}
        self.body = False
        self.title = False
        self.headline = ""
        self.reaction = None

    def handle_starttag(self, tag, attrs):
        fields = dict(attrs)
        classes = (fields.get("class") or "").split()
        identifier = fields.get("id") or ""
        if tag == "span" and "js-issue-title" in classes:
            self.title = True
        if re.fullmatch(r"discussion(?:-|comment-)\d+", identifier):
            if not self.root:
                self.root = self.current = _post("", url=self.url)
            else:
                # Child comments have their own scroll marker inside the
                # preceding top-level comment's timeline.
                nested = "js-targetable-element" not in classes
                parent = self.parent if nested and self.parent else self.root
                self.current = _post(
                    "",
                    url=self.url + "#" + identifier,
                    reply=parent["url"],
                )
                parent.setdefault("comment", []).append(self.current)
                if not nested:
                    self.parent = self.current
        if not self.current:
            return
        if (
            fields.get("data-hovercard-type") == "user"
            and "author" not in self.current
            and (href := fields.get("href"))
        ):
            self.current["author"] = {
                "@type": "Person",
                "name": href.strip("/"),
                "url": "https://github.com" + href,
            }
        if tag == "relative-time" and fields.get("datetime"):
            self.current.setdefault("datePublished", fields["datetime"])
        if "js-comment-body" in classes:
            self.body = True
        if self.body and tag in ("p", "li", "br", "pre"):
            self.handle_data("\n")
        # Only summary buttons contain counts. The picker repeats every
        # emoji at the end of the page, outside the conversation.
        if "js-reaction-group-button" in classes:
            self.reaction = ""
        if match := re.fullmatch(r"Upvote: (\d+)", fields.get("aria-label") or ""):
            self.current.setdefault("interactionStatistic", []).append(
                _counter("VoteAction", match[1]),
            )

    def handle_endtag(self, tag):
        if tag == "button" and self.reaction is not None:
            if match := re.fullmatch(r"(\S+?)\s*([0-9,]+)", self.reaction.strip()):
                if counter := reaction(match[1], match[2]):
                    self.current.setdefault("interactionStatistic", []).append(counter)
            self.reaction = None
        if tag == "span":
            self.title = False
        if tag == "td" and self.body:
            self.current["articleBody"] = self.current["articleBody"].strip()
            self.body = False

    def handle_data(self, data):
        if self.reaction is not None:
            self.reaction += data
        if self.title:
            self.headline += data
        if self.body:
            self.current["articleBody"] += data


def message(raw, parent=None):
    body = raw.get("body") or ""
    # The original Markdown stays in the API response. The social preview
    # displays plain text, so do not print HTML image tags as prose.
    body = re.sub(r"<img\b[^>]*>", "", body, flags=re.I).strip()
    user = raw.get("user") or raw.get("author") or {}
    item = _post(
        body,
        user.get("login"),
        date=raw.get("created_at") or raw.get("submitted_at"),
        url=raw["html_url"],
        reply=parent,
    )
    if "author" in item and user.get("html_url"):
        item["author"]["url"] = user["html_url"]
    reactions = raw.get("reactions") or {}
    if reactions.get("total_count"):
        emojis = {
            "+1": "👍",
            "-1": "👎",
            "laugh": "😄",
            "hooray": "🎉",
            "confused": "😕",
            "heart": "❤️",
            "rocket": "🚀",
            "eyes": "👀",
        }
        item["interactionStatistic"] = [
            counter
            for key, emoji in emojis.items()
            if reactions.get(key) and (counter := reaction(emoji, reactions[key]))
        ]
        if not item["interactionStatistic"]:
            if total := _counter("ReactAction", reactions["total_count"]):
                item["interactionStatistic"].append(total)
    if raw.get("path"):
        item["about"] = raw["path"]
        item["articleBody"] = raw["path"] + "\n" + body
    return item


def extract(url, api):
    if url.hostname not in ("github.com", "www.github.com"):
        return None
    match = re.fullmatch(
        r"/([\w.-]+/[\w.-]+)/(?:(issues|pull|discussions)/(\d+)(?:/(?:files|commits))?|releases/(?:tag/(.+)|latest))/?",
        url.path,
    )
    if not match:
        return None
    repo, kind, num, tag = match.groups()
    base = "https://api.github.com/repos/" + repo
    if kind == "discussions":
        # GitHub's GraphQL endpoint requires credentials. The public
        # discussion page carries the visible conversation and vote counts.
        link = f"https://github.com/{repo}/discussions/{num}"
        parser = Discussion(link)
        parser.feed(api.fetch(link, accept="text/html").decode(errors="replace"))
        if not parser.root.get("articleBody"):
            return None
        return {
            **parser.root,
            "@type": "DiscussionForumPosting",
            "headline": parser.headline.strip(),
            "isPartOf": repo,
        }
    if not kind:
        endpoint = (
            "tags/" + quote(unquote(tag.rstrip("/")), safe="") if tag else "latest"
        )
        release = api.fetch(base + "/releases/" + endpoint)
        api.save("release.json", release)
        return {
            **message(release),
            "@type": "TechArticle",
            "headline": release["name"] or release["tag_name"],
            "isPartOf": repo,
            "version": release["tag_name"],
            "hasPart": [
                {
                    "@type": "MediaObject",
                    "name": a["name"],
                    "url": a["browser_download_url"],
                }
                for a in release["assets"]
            ],
        }
    issue = api.fetch(f"{base}/issues/{num}")
    api.save("issue.json", issue)
    result = {
        **message(issue),
        "@type": "DiscussionForumPosting",
        "headline": issue["title"],
        "isPartOf": repo,
        "creativeWorkStatus": issue["state"],
        "identifier": "#" + num,
        "keywords": [label["name"] for label in issue["labels"]],
        "comment": [],
    }

    def page(path, filename):
        records = []
        for number in range(1, 6):
            batch = api.fetch(
                f"{base}/{path}?per_page=100&page={number}",
                optional=True,
            )
            if not isinstance(batch, list):
                break
            records.extend(batch)
            if len(batch) < 100:
                break
        if records:
            api.save(filename, records)
        return records

    if issue["comments"]:
        result["comment"].extend(
            message(c, issue["html_url"])
            for c in page(f"issues/{num}/comments", "comments.json")
        )
    if "pull_request" in issue:
        if issue["pull_request"].get("merged_at"):
            result["creativeWorkStatus"] = "merged"
        reviews = page(f"pulls/{num}/reviews", "reviews.json")
        # A review can be a summary with several independent inline threads,
        # or just an empty wrapper around a single code comment.
        summaries = {
            r["id"]: message(r, issue["html_url"]) for r in reviews if r.get("body")
        }
        result["comment"].extend(summaries.values())
        comments = page(f"pulls/{num}/comments", "review-comments.json")
        # GitHub review replies use the first comment ID, not their
        # position in the timeline or the associated review ID.
        rows = {c["id"]: message(c, issue["html_url"]) for c in comments}
        for c in comments:
            entry = rows[c["id"]]
            parent = rows.get(c.get("in_reply_to_id")) or summaries.get(
                c.get("pull_request_review_id"),
                result,
            )
            entry["parentItem"] = {"@id": parent["url"]}
            parent.setdefault("comment", []).append(entry)
        if diff := api.fetch(
            f"{base}/pulls/{num}",
            accept="application/vnd.github.diff",
            optional=True,
        ):
            if diff.startswith(b"diff --git"):
                api.save("changes.diff", diff)
                result["encoding"] = {
                    "@type": "MediaObject",
                    "contentUrl": "changes.diff",
                }
    result["comment"].sort(key=lambda c: c.get("datePublished", ""))
    return result


if __name__ == "__main__":
    capture(__file__, extract, filenames={"TechArticle": "TechArticle.jsonld"})

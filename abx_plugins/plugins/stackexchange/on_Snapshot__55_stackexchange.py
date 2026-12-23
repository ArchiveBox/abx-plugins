#!/usr/bin/env -S abxpkg run --script --deps-from=./config.json:required_binaries python3
# /// script
# requires-python = ">=3.12"
# ///
"""Capture a Stack Exchange question, answers, inline comments and revisions."""

from datetime import UTC, datetime
from html import unescape
import re
from urllib.parse import urlencode

from abx_plugins.plugins.base.public_api import capture
from abx_plugins.plugins.base.social import _counter

# Default Stack Exchange filter plus body, body_markdown, answers and
# comments at both levels. One response keeps comments with their answers.
FILTER = "!.JVKLOvYtON4yuITFfzIPCI-472Z1"


def extract(url, api):
    match = re.match(r"/(q|questions|a|answers)/(\d+)(?:/|$)", url.path)
    if not match:
        return None
    host = url.hostname.removeprefix("www.")
    site = (
        host.removesuffix(".stackexchange.com")
        .removesuffix(".com")
        .removesuffix(".net")
    )
    if site == "stackexchange":
        return None
    kind, num = match.groups()

    def get(path, filter_name, optional=False):
        return api.fetch(
            "https://api.stackexchange.com/2.3/"
            + path
            + "?"
            + urlencode({"site": site, "filter": filter_name}, safe="!"),
            optional=optional,
        )

    if kind in ("a", "answers"):
        answers = get(f"answers/{num}", "default")["items"]
        if not answers:
            return None
        num = answers[0]["question_id"]
    data = get(f"questions/{num}", FILTER)
    if not data["items"]:
        return None
    q = data["items"][0]
    api.save("question.json", data)
    revisions = None
    if not data.get("backoff"):
        ids = [q["question_id"]] + [a["answer_id"] for a in q.get("answers", [])]
        if revisions := get(
            "posts/" + ";".join(map(str, ids[:100])) + "/revisions",
            "withbody",
            True,
        ):
            api.save("revisions.json", revisions)

    def entry(item, kind):
        author = item.get("owner", {}).get("display_name") or "Anonymous"
        link = q["link"]
        if kind == "Answer":
            link = f"https://{host}/a/{item['answer_id']}"
        if kind == "Comment":
            link += f"#comment{item['comment_id']}_{item['post_id']}"
        return {
            "@type": kind,
            "url": link,
            "author": {"@type": "Person", "name": unescape(author)},
            "datePublished": datetime.fromtimestamp(
                item["creation_date"],
                UTC,
            ).isoformat(),
            "text": unescape(re.sub("<[^>]+>", "", item["body"])).strip(),
            "interactionStatistic": [_counter("VoteAction", item["score"])],
            "comment": [entry(c, "Comment") for c in item.get("comments", [])],
        }

    result = entry(q, "Question")
    if revisions and revisions.get("items"):
        result["encoding"] = {"@type": "MediaObject", "contentUrl": "revisions.json"}
    result.update(
        headline=unescape(q["title"]),
        keywords=q["tags"],
        answerCount=q["answer_count"],
        suggestedAnswer=[],
    )
    result["interactionStatistic"].append(_counter("ViewAction", q["view_count"]))
    for a in sorted(q.get("answers", []), key=lambda a: -a["score"]):
        if a["is_accepted"]:
            result["acceptedAnswer"] = entry(a, "Answer")
        else:
            result["suggestedAnswer"].append(entry(a, "Answer"))
    return result


if __name__ == "__main__":
    capture(__file__, extract)

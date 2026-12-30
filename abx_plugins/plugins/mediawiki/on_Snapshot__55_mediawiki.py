#!/usr/bin/env -S abxpkg run --script python3
# /// script
# requires-python = ">=3.12"
# ///
"""Archive the selected MediaWiki revision and its editing context."""

from html import escape
from html.parser import HTMLParser
import re
from urllib.parse import parse_qs, unquote, urlencode, urlsplit
from abx_plugins.plugins.base.public_api import capture


class RevisionText(HTMLParser):
    """Preserve the rendered revision's paragraphs without inline styles."""

    def __init__(self):
        super().__init__()
        self.parts = []
        self.hidden = False

    def handle_starttag(self, tag, attrs):
        if tag in ("style", "script"):
            self.hidden = True
        elif tag == "br":
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in ("style", "script"):
            self.hidden = False
        elif tag in ("p", "li", "td", "th", "h2", "h3", "h4", "h5", "h6"):
            self.parts.append("\n")

    def handle_data(self, data):
        if not self.hidden:
            self.parts.append(data)


def extract(url, api):
    query = parse_qs(url.query)
    host = url.hostname
    if not re.fullmatch(r"[a-z0-9.-]+", host):
        return None
    fandom = host.endswith(".fandom.com")
    if url.path.startswith("/wiki/"):
        title = unquote(url.path[6:])
    elif url.path in ("/w/index.php", "/index.php"):
        title = query.get("title", [""])[0]
    else:
        return None
    old = query.get("oldid", [""])[0]
    if (not title and not old) or "|" in title or (old and not old.isdecimal()):
        return None
    endpoint = f"https://{host}" + ("/api.php?" if fandom else "/w/api.php?")

    def pages(optional=False, /, **params):
        data = api.fetch(
            endpoint
            + urlencode(dict(action="query", format="json", formatversion=2, **params)),
            optional=optional,
        )
        if data and data.get("error") and not optional:
            raise ValueError(data["error"]["info"])
        return (data or {}).get("query", {}).get("pages", [])

    # Extracts and page images always refer to the current revision. Do
    # not silently substitute those when archiving a historical permalink.
    target = (
        {"revids": old, "prop": "revisions"}
        if old
        else dict(
            titles=title,
            redirects=1,
            prop="revisions|extracts|extlinks|pageimages",
            explaintext=1,
            ellimit=100,
            piprop="thumbnail",
            pithumbsize=600,
        )
    )
    items = pages(**target, rvprop="ids|timestamp|user|comment|content", rvslots="main")
    if not items or not items[0].get("revisions"):
        return None
    page = items[0]
    rev = page["revisions"][0]
    source = rev["slots"]["main"]["content"]
    title = page["title"]
    api.save("source.wiki", source)
    text = page.get("extract")
    if not text:
        # The extracts API only serves today's article. Render the exact
        # saved revision so templates and links agree with source.wiki.
        rendered = api.fetch(
            endpoint
            + urlencode(
                dict(
                    action="parse",
                    oldid=rev["revid"],
                    format="json",
                    formatversion=2,
                    prop="text",
                    disableeditsection=1,
                ),
            ),
        )
        reader = RevisionText()
        reader.feed(rendered["parse"]["text"])
        reader.close()
        text = "\n\n".join(
            line.strip() for line in "".join(reader.parts).splitlines() if line.strip()
        )
    api.save("content.txt", text)
    result = {
        "@type": "Article",
        "headline": title,
        "articleBody": text,
        "version": rev["revid"],
        "url": f"https://{host}/wiki/Special:PermanentLink/{rev['revid']}",
        "dateModified": rev["timestamp"],
        "citation": [
            link["url"] for link in page.get("extlinks", []) if link.get("url")
        ],
    }
    thumb = page.get("thumbnail", {}).get("source")
    if (
        thumb
        and urlsplit(thumb).scheme == "https"
        and urlsplit(thumb).hostname
        in {"upload.wikimedia.org", "thumb.wikimedia.org", "static.wikia.nocookie.net"}
    ):
        if image := api.image(thumb, "thumbnail"):
            result["image"] = image
    # Bound large histories to the most recent 50 edits as of this version.
    history = pages(
        True,
        titles=title,
        prop="revisions",
        rvprop="ids|timestamp|user|comment|size",
        rvstartid=rev["revid"],
        rvlimit=50,
    )
    if history and history[0].get("revisions"):
        result["hasPart"] = [
            {
                "@type": "Article",
                "version": r["revid"],
                "dateModified": r["timestamp"],
                "author": r.get("user"),
                "description": r.get("comment"),
            }
            for r in history[0]["revisions"]
        ]
        api.save("history.json", history[0]["revisions"])
    if page["ns"] == 0:
        talk = pages(
            True,
            titles="Talk:" + title,
            prop="revisions",
            rvprop="content",
            rvslots="main",
            **({"rvstart": rev["timestamp"]} if old else {}),
        )
        if talk and talk[0].get("revisions"):
            result["discussionUrl"] = "talk.wiki"
            api.save("talk.wiki", talk[0]["revisions"][0]["slots"]["main"]["content"])
    # Use the same pair of reader files as other Articles providers. Build
    # the portable HTML from plain text so the saved page needs no scripts.
    article = "<!doctype html><meta charset=utf-8><meta name=viewport content='width=device-width,initial-scale=1'>"
    article += "<style>body{max-width:44em;margin:auto;padding:1em;font:18px/1.6 Georgia,serif}img{max-width:100%}p{white-space:pre-wrap}</style>"
    article += f"<title>{escape(title)}</title><h1>{escape(title)}</h1>"
    if result.get("image"):
        article += f'<img src="{result["image"]}" alt="">'
    api.save("content.html", article + "<p>" + escape(text) + "</p>")
    return result


if __name__ == "__main__":
    capture(__file__, extract)

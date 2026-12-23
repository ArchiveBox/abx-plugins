#!/usr/bin/env -S abxpkg run --script --deps-from=./config.json:required_binaries python3
# /// script
# requires-python = ">=3.12"
# ///
"""Save the public Hub repository at the revision described by the API."""

import re
from urllib.parse import quote, unquote
from abx_plugins.plugins.base.public_api import capture


def extract(url, api):
    match = re.fullmatch(
        r"/(?:(datasets|spaces)/)?([\w.-]+(?:/[\w.-]+)?)(?:/(?:tree|blob|resolve)/([^/]+)(?:/.*)?)?/?",
        url.path,
    )
    if not match:
        return None
    kind, repo, rev = match.groups()
    kind = kind or "models"
    if any(
        p
        in {
            ".",
            "..",
            "models",
            "datasets",
            "spaces",
            "organizations",
            "settings",
            "docs",
            "blog",
            "papers",
            "collections",
            "tasks",
            "pricing",
            "join",
            "login",
            "api",
            "learn",
            "posts",
            "search",
            "users",
        }
        for p in repo.split("/")
    ):
        return None
    base = "https://huggingface.co"
    suffix = "/revision/" + quote(unquote(rev), safe="") if rev else ""
    info = api.fetch(f"{base}/api/{kind}/{repo}{suffix}")
    sha = info["sha"]
    name = info["id"]
    prefix = "" if kind == "models" else kind + "/"
    page = f"{base}/{prefix}{name}"
    api.save("metadata.json", info)
    files = [
        {"@type": "MediaObject", "name": file["rfilename"]}
        for file in info.get("siblings", [])
    ]
    # Pin the card to the same commit as the manifest. Never fetch weights,
    # data shards or application code when archiving a Hub landing page.
    text = ""
    if any(f["name"] == "README.md" for f in files):
        card = api.fetch(
            f"{page}/raw/{sha}/README.md",
            accept="text/plain",
            optional=True,
        )
        if card:
            api.save("README.md", card)
            text = re.sub(
                r"\A---\s*\n.*?\n---\s*\n",
                "",
                card.decode(errors="replace"),
                flags=re.S,
            )
    meta = info.get("cardData") or {}
    return {
        "@type": "Dataset" if kind == "datasets" else "SoftwareSourceCode",
        "name": name,
        "url": page,
        "version": sha,
        "dateModified": info.get("lastModified"),
        "license": meta.get("license"),
        "keywords": info.get("tags", []),
        "hasPart": files,
        "text": text,
        "interactionStatistic": [
            {
                "@type": "InteractionCounter",
                "interactionType": "https://schema.org/" + action,
                "userInteractionCount": info[key],
            }
            for key, action in [
                ("likes", "LikeAction"),
                ("downloads", "DownloadAction"),
            ]
            if key in info
        ],
    }


if __name__ == "__main__":
    capture(__file__, extract)

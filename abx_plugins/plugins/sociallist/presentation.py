"""Only expose the post metadata and saved media used by the library."""

import json
from itertools import islice

from abx_plugins.plugins.base.social import saved_posts


def forum_records(data, url):
    # Interrupted JSONL captures may end halfway through the final record.
    rows = []
    for line in data.splitlines():
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if isinstance(record, dict) and record.get("type") in ("thread", "post"):
            rows.append(record)
    return rows


def saved_json(data, url):
    return json.loads(data)


snapshot_preview_metadata = {
    "forumdl/forum.jsonl": forum_records,
    **{
        f"{name}/{name}.json": saved_json
        for name in (
            "github",
            "comments",
            "gitlab",
            "gitea",
            "mastodon",
            "bluesky",
            "stackexchange",
            "facebook",
            "instagram",
            "youtube",
            "tiktok",
            "wechat",
            "linkedin",
            "snapchat",
            "weibo",
            "qq",
            "reddit",
            "threads",
            "twitter",
            "xiaohongshu",
            "bilibili",
            "discord",
            "line",
            "sharechat",
            "max",
            "vk",
            "kuaishou",
            "whatsapp",
            "telegram",
            "pinterest",
        )
    },
    "gallerydl/*.json": saved_json,
    "dom/output.html": saved_posts,
}


def template_context(slot, context):
    if slot != "snapshot_footer":
        return {}
    # Use the same successful manifests as the output cards. Avoid reading
    # any files or adding a query while opening the snapshot.
    viewers = {
        "readability",
        "defuddle",
        "mercury",
        "htmltotext",
        "trafilatura",
        "mediawiki",
        "gallerydl",
        "ytdlp",
        "podcast_archiver",
        "papersdl",
        "pdf",
        "liteparse",
    }
    outputs = [
        item["path"] for item in context["archiveresults"] if item["name"] in viewers
    ]
    if not outputs:
        return {}
    files = context["output_files"]
    sources = [
        path
        for path in snapshot_preview_metadata
        if path in files and path != "dom/output.html"
    ]
    # A collection of independent downloads is not one discussion. Only
    # attach a standalone sidecar when its owner is unambiguous.
    for plugin, suffix in (("ytdlp/", ".info.json"), ("gallerydl/", ".json")):
        if not any(path.startswith(plugin) for path in outputs):
            continue
        sidecars = (
            path for path in files if path.startswith(plugin) and path.endswith(suffix)
        )
        candidates = list(islice(sidecars, 2))
        if len(candidates) == 1:
            sources.extend(candidates)
    if "seo/jsonld.json" in files:
        sources.append("seo/jsonld.json")
    if not sources:
        return {}
    return {
        "discussion_sources": json.dumps(sources),
        "discussion_outputs": json.dumps(outputs),
    }

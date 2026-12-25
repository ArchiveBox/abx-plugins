"""Only expose the post metadata and saved media used by the library."""

import json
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

# ci-environment: provider-public
"""Check the actual JSON-LD files saved for the gallery's public permalinks."""

import json
from pathlib import Path

import pytest

from abx_plugins.plugins.base.testing import (
    get_hook_script,
    load_plugin_config,
    parse_jsonl_output,
    run_hook,
)
from abx_plugins.plugins.chrome.tests.chrome_test_helpers import chrome_session
from abx_plugins.plugins.sociallist.presentation import snapshot_preview_metadata

PLUGINS = Path(__file__).resolve().parents[2]


@pytest.mark.parametrize(
    ("name", "author", "body"),
    [
        ("threads", "nasa", "spacewalk"),
        ("linkedin", "Alan Faz", "NASA: Artemis I"),
        ("instagram", "world_record_egg", "world record"),
        ("twitter", "@penberg", "latency"),
        ("max", "Роскосмос", "инженерно-космической олимпиаде"),
        ("discord", "mikaelis", "@discordjs/core/http-only"),
    ],
)
def test_post_and_reply_counts(
    tmp_path,
    ensure_chrome_test_prereqs,
    name,
    author,
    body,
):
    plugin = PLUGINS / name
    config = load_plugin_config(plugin)
    recipe = json.loads((plugin / config["screenshot"]).read_text())
    url = recipe["url"]
    with chrome_session(
        tmp_path,
        test_url=url,
        timeout=60,
        env_overrides=recipe.get("config_overrides"),
    ) as (_, _, chrome, env):
        for producer in ("seo", "dom", name):
            hook = get_hook_script(PLUGINS / producer, f"on_Snapshot__*_{producer}.*")
            assert hook
            target = chrome.parent / producer
            target.mkdir(exist_ok=True)
            code, out, err = run_hook(hook, url, None, cwd=target, env=env)
            assert code == 0, err
            record = parse_jsonl_output(out)
            assert record and record["status"] == "succeeded", out
        path = f"{name}/{name}.json"
        assert record["output_str"] == path
        data = (chrome.parent / path).read_bytes()
        post = snapshot_preview_metadata[path](data, url)
        assert post["@context"] == "https://schema.org"
        assert post["@type"] == "SocialMediaPosting"
        assert post["author"]["name"] == author
        assert body in post["articleBody"]
        if name == "linkedin":
            # The same page embeds a reshare by a different account.
            assert post["articleBody"] == body
            return
        if name == "max":
            assert post["url"] == url
            return
        assert post["comment"]
        if name == "discord":
            assert all(
                c["text"] and c["parentItem"]["@id"] == post["@id"]
                for c in post["comment"]
            )
            return
        replies = [(post, c) for c in post["comment"]]
        nested = False
        while replies:
            parent, reply = replies.pop()
            assert reply["@type"] == "Comment"
            assert reply["parentItem"]["@id"] == parent["@id"]
            assert any(
                stat["interactionType"].endswith("/LikeAction")
                and isinstance(stat["userInteractionCount"], int)
                for stat in reply["interactionStatistic"]
            )
            if reply.get("comment"):
                nested = True
                replies.extend((reply, c) for c in reply["comment"])
        if name == "threads":
            assert nested
        if name == "twitter":
            assert post["comment"][0]["author"]["name"] == "@ArchiveBoxApp"

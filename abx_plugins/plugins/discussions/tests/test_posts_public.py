# ci-environment: provider-public
"""Check the actual JSON-LD files saved for the gallery's public permalinks."""

import json
from pathlib import Path

import pytest

from abx_plugins.plugins.base.testing import (
    get_hook_script,
    parse_jsonl_output,
    run_hook,
)
from abx_plugins.plugins.chrome.tests.chrome_test_helpers import chrome_session
from abx_plugins.plugins.jsonld.cards import read_document

PLUGINS = Path(__file__).resolve().parents[2]


def capture_post(name, tmp_path):
    plugin = PLUGINS / name
    recipe = json.loads((plugin / "screenshot.json").read_text())
    url = recipe["url"]
    with chrome_session(
        tmp_path,
        test_url=url,
        timeout=60,
        env_overrides=recipe.get("config_overrides"),
    ) as (_, _, chrome, env):
        script = recipe.get("config_overrides", {}).get("PUPPETEER_SCRIPT")
        for producer in ("puppeteer", "seo", "jsonld", "dom", name):
            # Only galleries with a script need page setup before saving the DOM.
            if producer == "puppeteer" and not script:
                continue
            hook = get_hook_script(PLUGINS / producer, f"on_Snapshot__*_{producer}.*")
            assert hook
            target = chrome.parent / producer
            target.mkdir(exist_ok=True)
            code, out, err = run_hook(hook, url, None, cwd=target, env=env)
            assert code == 0, err
            record = parse_jsonl_output(out)
            if producer == "jsonld":
                assert record and record["status"] in ("succeeded", "noresults"), out
            else:
                assert record and record["status"] == "succeeded", out
        path = f"{name}/SocialMediaPosting.jsonld"
        assert record["output_str"] == path
        data = (chrome.parent / path).read_bytes()
        post = read_document(data, url)
        assert post["@context"] == "https://schema.org"
        return (
            post,
            recipe,
            json.loads((chrome / "navigation.json").read_text())["finalUrl"],
        )


@pytest.mark.parametrize(
    "name",
    [
        "bilibili",
        "facebook",
        "line",
        "qq",
        "sharechat",
        "snapchat",
        "tiktok",
        "weibo",
        "xiaohongshu",
        "youtube",
    ],
)
def test_saved_post(name, tmp_path, ensure_chrome_test_prereqs):
    post, recipe, final_url = capture_post(name, tmp_path)
    assert post["@type"] == "SocialMediaPosting"
    assert post["articleBody"]
    assert post["author"]["name"]
    assert post["url"] == final_url
    assert recipe["wait_for_text"] in post["articleBody"] + post.get("headline", "")


def test_kuaishou_replies(tmp_path, ensure_chrome_test_prereqs):
    # The comments load separately from the video, so check their actual
    # authors, parent links and votes even on a comments-only page.
    post, recipe, final_url = capture_post("kuaishou", tmp_path)
    assert post["@type"] == "SocialMediaPosting"
    assert post["url"] == final_url
    reply = next(c for c in post["comment"] if c["text"] == "你不搞美国，美国搞你")
    assert recipe["wait_for_text"] == reply["text"]
    assert reply["author"]["name"] == "有缘人"
    assert reply["parentItem"]["@id"] == final_url
    assert reply["interactionStatistic"][0]["interactionType"].endswith("/LikeAction")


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
    post, recipe, _ = capture_post(name, tmp_path)
    assert post["@type"] == "SocialMediaPosting"
    assert post["author"]["name"] == author
    assert body in post["articleBody"]
    if name == "linkedin":
        # The same page embeds a reshare by a different account.
        assert post["articleBody"] == body
        return
    if name == "max":
        assert post["url"] == recipe["url"]
        return
    assert post["comment"]
    if name == "discord":
        assert all(
            c["text"] and c["parentItem"]["@id"] == post["@id"] for c in post["comment"]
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

# ci-environment: provider-public
"""Read a real Reddit embed from the independently saved wget document."""

import json
import os
from pathlib import Path

from abx_plugins.plugins.base.testing import (
    get_hook_script,
    install_required_binary_from_config,
    parse_jsonl_output,
    run_hook,
)


def test_reddit_embed(tmp_path):
    plugin = Path(__file__).resolve().parents[1]
    recipe = json.loads((plugin / "screenshot.json").read_text())
    url = recipe["url"]
    wget = plugin.parent / "wget"
    binary = install_required_binary_from_config(wget, "wget")
    assert binary and binary.abspath
    env = {**os.environ, "SNAP_DIR": str(tmp_path), "WGET_BINARY": str(binary.abspath)}
    # The gallery opts into Wget because the embed must be saved before extraction.
    env.update({key: str(value) for key, value in recipe["config_overrides"].items()})
    for folder in (wget, plugin):
        hook = get_hook_script(folder, f"on_Snapshot__*_{folder.name}*.py")
        assert hook
        code, out, error = run_hook(hook, url, None, cwd=tmp_path, env=env)
        assert code == 0, error
        record = parse_jsonl_output(out)
        assert record and record["status"] == "succeeded", out
        assert (tmp_path / record["output_str"]).is_file()
    post = json.loads((tmp_path / "reddit/SocialMediaPosting.jsonld").read_bytes())
    assert post["@type"] == "SocialMediaPosting"
    assert post["author"]["name"] == "PresidentObama"
    assert (
        post["headline"] == "I am Barack Obama, President of the United States -- AMA"
    )
    assert "Ask me anything" in post["articleBody"]
    assert post["datePublished"].startswith("2012-08-29")
    assert any(
        counter["interactionType"].endswith("/VoteAction")
        and counter["userInteractionCount"] > 0
        for counter in post["interactionStatistic"]
    )

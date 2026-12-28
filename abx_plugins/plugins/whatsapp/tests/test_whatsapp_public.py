# ci-environment: provider-public
"""Check the gallery source and reject non-post or listing URLs."""

import json
import subprocess
from pathlib import Path

from abx_plugins.plugins.base.testing import get_hook_script, parse_jsonl_output
from abx_plugins.plugins.chrome.tests.chrome_test_helpers import chrome_session

PLUGIN = Path(__file__).resolve().parents[1]


def test_whatsapp_capture(tmp_path, ensure_chrome_test_prereqs):
    url = json.loads((PLUGIN / "screenshot.json").read_text())["url"]
    with chrome_session(tmp_path, test_url=url, timeout=60) as (_, _, chrome, env):
        for plugin in ("seo", "whatsapp"):
            hook = get_hook_script(
                PLUGIN.parent / plugin,
                f"on_Snapshot__*_{plugin}.js",
            )
            assert hook is not None
            output = chrome.parent / plugin
            output.mkdir(exist_ok=True)
            result = subprocess.run(
                [str(hook), "--url=" + url],
                cwd=output,
                env=env,
                capture_output=True,
                text=True,
                timeout=60,
            )
            assert result.returncode == 0, result.stderr
            record = parse_jsonl_output(result.stdout)
            assert record and record["status"] == "succeeded", result.stdout
        assert record["output_str"] == "whatsapp/social-media-posting.item-list.jsonld"
        data = json.loads((chrome.parent / record["output_str"]).read_text())
        assert data["@type"] == "ItemList"
        assert data["url"] == url
        posts = data["itemListElement"]
        assert posts
        for item in posts:
            assert item["@type"] == "SocialMediaPosting"
            assert item["articleBody"].strip()
            assert item["datePublished"].strip()
            if counter := item.get("interactionStatistic"):
                assert counter["interactionType"] == "https://schema.org/ReactAction"
                assert counter["description"].strip()

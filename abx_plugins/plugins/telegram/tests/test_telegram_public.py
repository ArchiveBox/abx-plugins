# ci-environment: provider-public
"""Check the gallery source and reject non-post or listing URLs."""

import json
import subprocess
from pathlib import Path

from abx_plugins.plugins.base.testing import get_hook_script, parse_jsonl_output
from abx_plugins.plugins.chrome.tests.chrome_test_helpers import chrome_session

PLUGIN = Path(__file__).resolve().parents[1]


def test_telegram_capture(tmp_path, ensure_chrome_test_prereqs):
    url = json.loads((PLUGIN / "screenshot.json").read_text())["url"]
    with chrome_session(tmp_path, test_url=url, timeout=60) as (_, _, chrome, env):
        for plugin in ("seo", "telegram"):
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
        assert record["output_str"] == "telegram/social-media-posting.jsonld"
        data = json.loads((chrome.parent / record["output_str"]).read_text())
        assert data["@type"] == "SocialMediaPosting"
        assert data["url"] == "https://t.me/telegram/83"
        assert "Bonus track" in data["articleBody"]
        assert any(
            item["url"].endswith("/telegram/81") for item in data["sharedContent"]
        )

# ci-environment: provider-public
"""Check the gallery source and reject non-post or listing URLs."""

import json
import subprocess
from pathlib import Path

import pytest

from abx_plugins.plugins.base.testing import get_hook_script, parse_jsonl_output
from abx_plugins.plugins.chrome.tests.chrome_test_helpers import chrome_session

PLUGIN = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize("redirect", [False, True])
def test_pinterest_capture(tmp_path, ensure_chrome_test_prereqs, redirect):
    canonical = json.loads((PLUGIN / "screenshot.json").read_text())["url"]
    # Pinterest redirects the bare domain to www. References must resolve
    # against the final page even when the submitted URL differs.
    url = canonical.replace("://www.", "://") if redirect else canonical
    with chrome_session(tmp_path, test_url=url, timeout=60) as (_, _, chrome, env):
        for plugin in ("seo", "jsonld", "pinterest"):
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
        assert record["output_str"] == "pinterest/social-media-posting.jsonld"
        data = json.loads((chrome.parent / record["output_str"]).read_text())
        assert (
            json.loads((chrome.parent / "seo/seo.json").read_text())["url"] == canonical
        )
        assert data["@type"] == "SocialMediaPosting"
        assert data["isBasedOn"].startswith("../jsonld/graph.jsonld#/")
        source = json.loads((chrome.parent / "jsonld/graph.jsonld").read_text())
        for key in data["isBasedOn"].split("#/")[1].split("/"):
            source = source[int(key)] if key.isdigit() else source[key]
        assert source["headline"].startswith("Next stop: Pinterest!")
        assert "articleBody" not in data

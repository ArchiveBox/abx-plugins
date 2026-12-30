# ci-environment: provider-public
"""Verify the saved graph follows the current document during recapture."""

import json
from pathlib import Path

from abx_plugins.plugins.base.testing import (
    get_hook_script,
    parse_jsonl_output,
    run_hook,
)
from abx_plugins.plugins.chrome.tests.chrome_test_helpers import (
    CHROME_NAVIGATE_HOOK,
    chrome_session,
)


def test_non_html_recapture_retires_graph(tmp_path, ensure_chrome_test_prereqs):
    plugin = Path(__file__).resolve().parents[1]
    hook = get_hook_script(plugin, "on_Snapshot__*_jsonld.js")
    assert hook
    url = json.loads((plugin / "screenshot.json").read_bytes())["url"]
    with chrome_session(tmp_path, test_url=url, timeout=60) as (_, _, chrome, env):
        output = chrome.parent / plugin.name
        output.mkdir(exist_ok=True)
        code, stdout, stderr = run_hook(hook, url, None, cwd=output, env=env)
        assert code == 0, stderr
        result = parse_jsonl_output(stdout)
        assert result and result["status"] == "succeeded", stdout
        graph = output / "graph.jsonld"
        assert json.loads(graph.read_bytes())

        # A completed non-HTML navigation replaces the previous document
        # even when no other hook has downloaded its contents.
        url = "https://hacker-news.firebaseio.com/v0/item/1.json"
        code, _, stderr = run_hook(CHROME_NAVIGATE_HOOK, url, None, cwd=chrome, env=env)
        assert code == 0, stderr
        code, stdout, stderr = run_hook(hook, url, None, cwd=output, env=env)
        assert code == 0, stderr
        result = parse_jsonl_output(stdout)
        assert result and result["status"] == "noresults", stdout
        assert result["output_str"] == "Not an HTML page"
        assert not graph.exists()

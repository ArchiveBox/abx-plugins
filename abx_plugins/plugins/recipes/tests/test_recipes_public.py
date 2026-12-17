# ci-environment: provider-public
"""Run the hook on the public gallery source archived as a local file."""

import json
import os
import subprocess
from pathlib import Path
from urllib.request import urlopen

from abx_plugins.plugins.base.testing import get_hook_script, parse_jsonl_output


def test_saved_recipes(tmp_path):
    plugin = Path(__file__).parents[1]
    url = json.loads((plugin / "screenshot.json").read_text())["url"]
    source = tmp_path / "dom/output.html"
    source.parent.mkdir()
    with urlopen(url, timeout=30) as response:
        source.write_bytes(response.read())
    hook = get_hook_script(plugin, "on_Snapshot__66_recipes.py")
    assert hook is not None
    result = subprocess.run(
        [str(hook), "--url=" + url],
        cwd=tmp_path,
        env={**os.environ, "SNAP_DIR": str(tmp_path), "RECIPES_ENABLED": "true"},
        text=True,
        capture_output=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    record = parse_jsonl_output(result.stdout)
    assert record is not None, result.stdout
    assert record["status"] == "succeeded", result.stdout
    assert record["output_str"] == "recipes.json"
    data = json.loads((tmp_path / "recipes/recipes.json").read_text())
    assert data["title"] == "Easy pancakes"
    assert any("flour" in ingredient for ingredient in data["ingredients"])
    assert len(data["instructions_list"]) >= 3
    assert data["total_time"] == 30

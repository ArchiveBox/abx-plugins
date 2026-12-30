# ci-environment: provider-public
"""Exercise the saved-page hook with and without matching JSON-LD."""

import json
import os
import re
import subprocess
from pathlib import Path
from urllib.request import urlopen

from abx_plugins.plugins.base.testing import get_hook_script, parse_jsonl_output


def recipe_page(url):
    with urlopen(url, timeout=30) as response:
        html = response.read().decode()
    # Use the actual publisher's schema for expectations and references. The
    # recipe plugin must also work independently of the JSON-LD hook.
    blocks = []
    for text in re.findall(
        r"""<script[^>]*type=["']application/ld\+json["'][^>]*>(.*?)</script>""",
        html,
        re.S | re.I,
    ):
        try:
            value = json.loads(text)
        except json.JSONDecodeError:
            continue
        # Match JSON-LD's top-level array expansion so graph indexes stay aligned.
        items = value if isinstance(value, list) else [value]
        blocks.extend(item for item in items if isinstance(item, dict))
    return html, blocks


def test_saved_recipes(tmp_path):
    plugin = Path(__file__).parents[1]
    url = json.loads((plugin / "screenshot.json").read_text())["url"]
    source = tmp_path / "dom/output.html"
    source.parent.mkdir()
    html, blocks = recipe_page(url)
    source.write_text(html)
    recipe = next(node for node in blocks if node.get("@type") == "Recipe")
    hook = get_hook_script(plugin, "on_Snapshot__66_recipes.py")
    assert hook is not None

    def capture():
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
        assert record["output_str"] == "recipes/recipes.json"
        return json.loads((tmp_path / record["output_str"]).read_text())

    original = capture()
    assert original["title"] == recipe["name"]
    assert original["ingredients"] == recipe["recipeIngredient"]
    assert original["instructions_list"] == [
        step["text"] for step in recipe["recipeInstructions"]
    ]
    assert original["ingredients"] and original["instructions_list"]
    duration = re.fullmatch(r"PT(?:(\d+)H)?(?:(\d+)M)?", recipe["totalTime"])
    assert duration is not None
    assert original["total_time"] == int(duration[1] or 0) * 60 + int(duration[2] or 0)

    graph = tmp_path / "jsonld/graph.jsonld"
    graph.parent.mkdir()
    graph.write_text(json.dumps(blocks))
    compact = capture()
    assert compact["isBasedOn"] == f"../jsonld/graph.jsonld#/{blocks.index(recipe)}"
    assert not {"title", "ingredients", "instructions_list"}.intersection(compact)
    assert compact["total_time"] == original["total_time"]

    # An older capture can contain a different recipe at the same position.
    _, other = recipe_page("https://www.bbcgoodfood.com/recipes/american-pancakes")
    assert any(
        node.get("@type") == "Recipe" and node["name"] != recipe["name"]
        for node in other
    )
    graph.write_text(json.dumps(other))
    assert capture() == original

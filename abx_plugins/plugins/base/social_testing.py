"""Shared real-hook checks for the saved post extractors."""

import json
import os
from urllib.parse import urlsplit

from abx_plugins.plugins.base.utils import matches_url
from abx_plugins.plugins.base.testing import (
    get_hook_script,
    load_plugin_config,
    parse_jsonl_output,
    run_hook,
)


def check_url_hook(
    plugin,
    tmp_path,
    *,
    saved=False,
    filename="SocialMediaPosting.jsonld",
):
    config = load_plugin_config(plugin)
    name = plugin.name
    hook = get_hook_script(plugin, f"on_Snapshot__*_{name}.py")
    assert hook and hook.is_file()
    url = json.loads((plugin / "screenshot.json").read_text())["url"]

    assert matches_url(urlsplit(url), config["urls"])
    assert config["default_output_path"] == filename
    cases = [
        (
            "https://news.ycombinator.com/item?id=1",
            "true",
            "skipped",
            f"No matching {name} URL",
        ),
        (url, "false", "skipped", f"{name.upper()}_ENABLED=False"),
    ]
    if saved:
        cases.append((url, "true", "noresults", f"No saved {name} content"))
    for target, enabled, status, message in cases:
        code, stdout, stderr = run_hook(
            hook,
            target,
            None,
            cwd=tmp_path,
            env={
                **os.environ,
                "SNAP_DIR": str(tmp_path),
                f"{name.upper()}_ENABLED": enabled,
            },
            timeout=10,
        )
        assert code == 0, stderr
        record = parse_jsonl_output(stdout)
        assert record and record["status"] == status, stdout
        assert record["output_str"] == message
        assert not (tmp_path / name).exists()


def check_social_hook(plugin, tmp_path):
    check_url_hook(plugin, tmp_path, saved=True)


def capture_public(plugin, tmp_path, url=None, *, filename=None):
    """Exercise the same public URL used by the screenshot gallery."""
    config = load_plugin_config(plugin)
    recipe = json.loads((plugin / "screenshot.json").read_text())
    hook = get_hook_script(plugin, f"on_Snapshot__*_{plugin.name}.py")
    assert hook
    code, stdout, stderr = run_hook(
        hook,
        url or recipe["url"],
        None,
        cwd=tmp_path,
        env={**os.environ, "SNAP_DIR": str(tmp_path)},
        timeout=40,
    )
    assert code == 0, stderr
    record = parse_jsonl_output(stdout)
    assert record and record["status"] == "succeeded", stdout
    assert (
        record["output_str"]
        == f"{plugin.name}/{filename or config['default_output_path']}"
    )
    result = json.loads((tmp_path / record["output_str"]).read_bytes())
    assert result["@context"] == "https://schema.org"
    assert record["output_str"] == f"{plugin.name}/{result['@type']}.jsonld"
    if not url:
        assert recipe["wait_for_text"] in json.dumps(result)
    return result

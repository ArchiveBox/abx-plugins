"""Shared real-hook checks for the saved post extractors."""

import json
import os

from abx_plugins.plugins.base.testing import (
    get_hook_script,
    load_plugin_config,
    parse_jsonl_output,
    run_hook,
)


def check_social_hook(plugin, tmp_path):
    config = load_plugin_config(plugin)
    name = plugin.name
    hook = get_hook_script(plugin, f"on_Snapshot__*_{name}.py")
    assert hook and hook.is_file()
    url = json.loads((plugin / config["screenshot"]).read_text())["url"]
    pattern = config["input_url_patterns"][hook.stem]
    assert pattern["navigation_file"] == "chrome/navigation.json"
    assert config["default_output_path"] == f"{name}.json"
    for target, enabled, status, message in [
        (
            "https://news.ycombinator.com/item?id=1",
            "true",
            "noresults",
            pattern["noresults"],
        ),
        (url, "false", "skipped", f"{name.upper()}_ENABLED=False"),
        (url, "true", "noresults", f"No saved {name} content"),
    ]:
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

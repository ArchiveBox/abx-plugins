"""Check installed declarations, including providers outside the Social Media list."""

import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def test_jsonld_outputs():
    from abx_plugins.plugins.sociallist.cards import snapshot_preview_metadata

    for name in ("facebook", "instagram", "whatsapp", "github", "comments"):
        config = json.loads((ROOT / name / "config.json").read_text())
        assert config["default_output_path"] == "thread.jsonld"
        assert f"{name}/thread.jsonld" in snapshot_preview_metadata
    assert "citationgraph/papers.jsonld" in snapshot_preview_metadata
    assert "citationgraph/works.json" not in snapshot_preview_metadata
    assert "seo/jsonld.json" not in snapshot_preview_metadata


def test_independent_capture():
    config = json.loads((ROOT / "jsonld/config.json").read_text())
    assert config["required_plugins"] == ["chrome"]
    assert config["previewers"]["jsonld"] == [".jsonld", "application/ld+json"]
    assert (
        "jsonld"
        not in json.loads((ROOT / "seo/config.json").read_text())["required_plugins"]
    )


# The shebang resolves Chrome dependencies before JS can read JSONLD_ENABLED.
# Keep package installation outside the hook timeout.
def test_jsonld_disabled(tmp_path, ensure_chrome_test_prereqs):
    import os
    import subprocess

    from abx_plugins.plugins.base.testing import get_hook_script, parse_jsonl_output

    plugin = ROOT / "jsonld"
    url = json.loads((plugin / "screenshot.json").read_bytes())["url"]
    hook = get_hook_script(plugin, "on_Snapshot__*_jsonld.js")
    assert hook
    result = subprocess.run(
        [str(hook), "--url=" + url],
        env={**os.environ, "SNAP_DIR": str(tmp_path), "JSONLD_ENABLED": "false"},
        cwd=tmp_path,
        text=True,
        capture_output=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
    record = parse_jsonl_output(result.stdout)
    assert record and record["status"] == "skipped"
    assert record["output_str"] == "JSONLD_ENABLED=False"
    assert not (tmp_path / "jsonld").exists()

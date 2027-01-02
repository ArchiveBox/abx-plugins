"""Exercise IIIF discovery and the hook's no-download paths."""

import os

from abx_plugins.plugins.base.testing import parse_jsonl_output, run_hook


def test_unrelated_url(iiif_hook, tmp_path):
    code, stdout, stderr = run_hook(
        iiif_hook,
        "https://news.ycombinator.com/",
        None,
        tmp_path,
        {**os.environ, "SNAP_DIR": str(tmp_path)},
    )
    assert code == 0, stderr
    result = parse_jsonl_output(stdout)
    assert result and result["status"] == "noresults"
    assert not list(tmp_path.rglob("*.json"))


def test_disabled(iiif_hook, manifest_url, tmp_path):
    env = {
        **os.environ,
        "SNAP_DIR": str(tmp_path),
        "IIIF_ENABLED": "False",
        "ABXPKG_LIB_DIR": str(tmp_path.parent / "unused-lib"),
    }
    code, stdout, stderr = run_hook(iiif_hook, manifest_url, None, tmp_path, env)
    assert code == 0, stderr
    result = parse_jsonl_output(stdout)
    assert result and result["status"] == "skipped"
    assert not list(tmp_path.iterdir())

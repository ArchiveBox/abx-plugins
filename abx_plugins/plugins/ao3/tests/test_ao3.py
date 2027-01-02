"""Reject unrelated URLs and honor disabled capture before connecting to Chrome."""

import os

from abx_plugins.plugins.base.testing import run_hook_and_parse


def test_unrelated_url(tmp_path, ao3_hook):
    code, result, stderr = run_hook_and_parse(
        ao3_hook,
        "https://news.ycombinator.com/",
        None,
        cwd=tmp_path,
        env={**os.environ, "SNAP_DIR": str(tmp_path)},
    )
    assert code == 0, stderr
    assert result and result["status"] == "noresults"
    assert not (tmp_path / "ao3").exists()


def test_disabled(tmp_path, ao3_hook, ao3_url):
    code, result, stderr = run_hook_and_parse(
        ao3_hook,
        ao3_url,
        None,
        cwd=tmp_path,
        env={**os.environ, "SNAP_DIR": str(tmp_path), "AO3_ENABLED": "False"},
    )
    assert code == 0, stderr
    assert result and result["status"] == "skipped"
    assert not (tmp_path / "ao3").exists()

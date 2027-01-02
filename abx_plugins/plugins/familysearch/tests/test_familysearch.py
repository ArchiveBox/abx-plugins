import os

from abx_plugins.plugins.base.testing import run_hook_and_parse


def test_familysearch_disabled(tmp_path, familysearch_hook, familysearch_url):
    env = os.environ | {"SNAP_DIR": str(tmp_path), "FAMILYSEARCH_ENABLED": "False"}
    code, record, err = run_hook_and_parse(
        familysearch_hook,
        familysearch_url,
        None,
        cwd=tmp_path,
        env=env,
    )
    assert code == 0, err
    assert record and record["status"] == "skipped"
    assert record["output_str"] == "FAMILYSEARCH_ENABLED=False"
    assert not (tmp_path / "familysearch").exists()


def test_familysearch_unrelated_url(tmp_path, familysearch_hook):
    code, record, err = run_hook_and_parse(
        familysearch_hook,
        "https://news.ycombinator.com/",
        None,
        cwd=tmp_path,
        env=os.environ | {"SNAP_DIR": str(tmp_path)},
    )
    assert code == 0, err
    assert record and record["status"] == "noresults"
    assert not (tmp_path / "familysearch").exists()

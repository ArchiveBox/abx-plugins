import os

from abx_plugins.plugins.base.testing import run_hook_and_parse


def test_printables_disabled(tmp_path, printables_hook, printables_url):
    env = os.environ | {"SNAP_DIR": str(tmp_path), "PRINTABLES_ENABLED": "False"}
    code, record, err = run_hook_and_parse(
        printables_hook,
        printables_url,
        None,
        cwd=tmp_path,
        env=env,
    )
    assert code == 0, err
    assert record and record["status"] == "skipped"
    assert record["output_str"] == "PRINTABLES_ENABLED=False"
    assert not (tmp_path / "printables").exists()


def test_printables_unrelated_url(tmp_path, printables_hook):
    code, record, err = run_hook_and_parse(
        printables_hook,
        "https://news.ycombinator.com/",
        None,
        cwd=tmp_path,
        env=os.environ | {"SNAP_DIR": str(tmp_path)},
    )
    assert code == 0, err
    assert record and record["status"] == "noresults"
    assert not (tmp_path / "printables").exists()

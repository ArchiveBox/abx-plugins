import os
from pathlib import Path

import pytest

from abx_plugins.plugins.base.testing import (
    get_hook_script,
    parse_jsonl_records,
    run_hook,
)


@pytest.fixture
def capture(tmp_path):
    hook = get_hook_script(Path(__file__).parents[1], "on_Snapshot__*_ebooks.js")
    assert hook
    output = tmp_path / "ebooks"
    output.mkdir()

    def run(url, **settings):
        code, stdout, stderr = run_hook(
            hook,
            url,
            None,
            cwd=output,
            env=os.environ | {"SNAP_DIR": str(tmp_path)} | settings,
        )
        assert code == 0, stderr
        return parse_jsonl_records(stdout)[-1], output

    return run

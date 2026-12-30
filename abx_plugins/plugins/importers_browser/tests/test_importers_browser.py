"""Check the standalone command before it starts a browser or learns a script."""

import json
import os
import subprocess
import sys

from abx_plugins.plugins.base.importers import read_records


def test_browser_import_requires_source_state(tmp_path):
    request = {
        "version": 1,
        "action": "preview",
        "feed": "x_bookmarks",
        "settings": {},
        "checkpoint": {},
        "limit": 1,
    }
    # An importer must use the caller's source-specific workspace. A
    # missing state directory must leave the run and checkpoint untouched.
    env = os.environ.copy()
    env.pop("IMPORTERS_STATE_DIR", None)
    result = subprocess.run(
        [sys.executable, "-m", "abx_plugins.plugins.importers_browser.commands.import"],
        cwd=tmp_path,
        env=env,
        input=json.dumps(request),
        capture_output=True,
        text=True,
        check=True,
    )
    [final] = read_records(result.stdout.splitlines(), request)
    assert final["status"] == "failed"
    assert "checkpoint" not in final
    assert "IMPORTERS_STATE_DIR" in (tmp_path / "failure.log").read_text()
    assert not (tmp_path / "current").exists()

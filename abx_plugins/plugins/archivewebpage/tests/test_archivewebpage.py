"""Independent disabled Snapshot invocation for archivewebpage."""

import json
import os
import subprocess
from pathlib import Path

import pytest

PLUGIN_DIR = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize("hook", sorted(PLUGIN_DIR.glob("on_Snapshot__*")))
def test_disabled_hook(hook, tmp_path):
    output = tmp_path / "archivewebpage"
    output.mkdir()
    result = subprocess.run(
        [str(hook), "--url=https://archivebox.io/"],
        cwd=output,
        env={
            **os.environ,
            "ARCHIVEWEBPAGE_ENABLED": "false",
            "SNAP_DIR": str(tmp_path),
        },
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    record = json.loads(result.stdout)
    assert record["type"] == "ArchiveResult"
    assert record["status"] == "skipped"
    assert record["output_str"] == "ARCHIVEWEBPAGE_ENABLED=False"
    assert list(output.iterdir()) == []

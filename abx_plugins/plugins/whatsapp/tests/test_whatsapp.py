"""Exercise the executable with no previous output and with capture disabled."""

import os
import subprocess
from pathlib import Path

import pytest

from abx_plugins.plugins.base.testing import get_hook_script, parse_jsonl_output


@pytest.mark.parametrize(
    ("enabled", "status"),
    [("true", "noresults"), ("false", "skipped")],
)
def test_no_whatsapp_output(tmp_path, enabled, status):
    hook = get_hook_script(Path(__file__).parents[1], "on_Snapshot__53_whatsapp.js")
    assert hook is not None
    result = subprocess.run(
        [str(hook), "--url=https://www.whatsapp.com/channel/0029Va4K0PZ5a245NkngBA2M"],
        cwd=tmp_path,
        env={**os.environ, "SNAP_DIR": str(tmp_path), "WHATSAPP_ENABLED": enabled},
        text=True,
        capture_output=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    record = parse_jsonl_output(result.stdout)
    assert record is not None, result.stdout
    assert record["status"] == status
    assert not (tmp_path / "whatsapp/social-media-posting.jsonld").exists()

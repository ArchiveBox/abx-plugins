"""Reject unrelated pages without creating provider output."""

import subprocess
from pathlib import Path

from abx_plugins.plugins.base.testing import parse_jsonl_output
from abx_plugins.plugins.chrome.tests.chrome_test_helpers import chrome_session

HOOK = Path(__file__).resolve().parents[1] / "hooks/on_Snapshot__53_box.js"


def test_unrelated_page(tmp_path, ensure_chrome_test_prereqs):
    url = "https://archivebox.io/tests/"
    with chrome_session(tmp_path, test_url=url, timeout=60) as (_, _, chrome, env):
        result = subprocess.run(
            [str(HOOK), f"--url={url}"],
            cwd=chrome.parent,
            env=env,
            capture_output=True,
            text=True,
            timeout=10,
        )
        assert result.returncode == 0, result.stderr
        record = parse_jsonl_output(result.stdout)
        assert record and record["status"] == "noresults", result.stdout
        assert not (chrome.parent / "box/downloads.json").exists()
